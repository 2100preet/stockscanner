"""Modeled outcome record for desks the Journal does not track.

This module only reads boards and writes ``outputs/strategy_record.json``.
It does not place, modify, or cancel orders, and it does not write the
signal journal, the challenge book, or any Webull ledger. Figures are
hypothetical marks. They are not fills.

Already tracked, and intentionally not copied here:

* 0DTE, Weekly, Lottery, ML6 paper fills that the signal journal already took
* Challenge, RIP, 0DTE $1K
* Webull paper desks (Gold Setup, Diamond, Sniper, Afternoon Puts, Lunch-Break Credit)
* Kotegawa and Million
* Scorecard / shadow studies that already settle their own books

ML6 paper-journal fills stay where the journal put them (the journal row has
no desk field, so they still roll up with weekly). This book is a separate
modeled record so ML6 has its own trade count.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from odte_scanner.json_util import atomic_write_text, finite_float, load_json_state

CT = ZoneInfo("America/Chicago")
ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parents[2]

UNDERLYING_NOTIONAL = 1000.0
SWING_FORWARD_SESSIONS = 42  # win_rates.HORIZON_FORWARD["swing"]
PATTERN_FALLBACK_SESSIONS = 20
LEVEL_FALLBACK_SESSIONS = 20
BEAUTY_TARGET_MULT = 3.0  # BeautyAction.target_premium_mult
ML6_TAKE_PROFIT_PCT = 80.0  # decide_ml6_exit default
ML6_STOP_LOSS_PCT = 40.0
ML6_DUMP_5M = -1.0
ML6_SESSION_DUMP = -3.0
FLATTEN_ET = time(15, 45)
LEVEL_SUPPORT_FAIL = 0.98  # spot < support * 0.98 is LEVEL_COOL

# Intraday desks whose saved signals cannot be settled once the session is over
# unless a print was stored with them. The same three are day-scoped: one modeled
# trade per session date and contract, even if a later snapshot that day omits the card.
INTRADAY = frozenset({"power_hour", "lottery_v2", "chase"})
DAY_SCOPED = INTRADAY

# Snapshot keys for each strategy. A missing key or an error field is not a
# healthy board, so it must not look like every signal left.
_BOARD_KEY = {
    "patterns": "chart_patterns",
    "beauty": "beauty_monthly",
    "levels": "level_watch",
    "power_hour": "power_hour",
    "chase": "chase_radar",
    "lottery_v2": "lottery_v2",
    "ml6": "ml6",
}

_LOCK = threading.Lock()


RULES: dict[str, dict[str, str]] = {
    "patterns": {
        "label": "Patterns",
        "basis": "underlying",
        "rule": (
            "The pattern's own target and stop on the underlying. "
            "A long exits at the target once spot trades through it, or at the stop once spot trades through it. "
            "A short is the mirror. "
            "If the card has no target and no stop, settle at the close 20 weekday sessions later. "
            f"P&L is the directional move on a ${UNDERLYING_NOTIONAL:,.0f} notional. Modeled, not a fill."
        ),
    },
    "beauty": {
        "label": "Beauty 1mo",
        "basis": "premium",
        "rule": (
            "Beauty states a 3× premium target (the card's target_premium_mult) and no stop. "
            "One contract exits at the first bid at or above 3× the entry ask. "
            "If the expiry date passes first, settle at the last bid seen. "
            "If expiry passes and no bid was ever seen, the row closes unpriced and is not a win or a loss. "
            "Modeled, not a Webull or journal fill."
        ),
    },
    "swing": {
        "label": "Swing 1–3M",
        "basis": "underlying",
        "rule": (
            "Swing 1–3M cards (the swing_quality board) carry an ATR entry, stop, and target "
            "(2× ATR stop, 4.5× ATR target). Exit at the target or the stop, whichever prints first. "
            f"If neither prints within {SWING_FORWARD_SESSIONS} weekday sessions, "
            "settle at that session's close — the same 42-session window the swing win-rate table uses. "
            f"Long. ${UNDERLYING_NOTIONAL:,.0f} notional. Modeled, not an option fill."
        ),
    },
    "ml6": {
        "label": "ML6 Neocloud",
        "basis": "premium",
        "rule": (
            "ML6's own exit: take profit at +80% premium, stop at −40%, "
            "a 5-minute dump of −1% or worse, or a session dump of −3% or worse. "
            "One contract, exit at the bid when a rule hits. "
            "A tape exit with no bid stays open rather than inventing a premium. "
            "Modeled. Paper-journal fills the auto journal already took stay in that book and are not moved."
        ),
    },
    "power_hour": {
        "label": "Power Hour",
        "basis": "underlying",
        "rule": (
            "Only LONG/SHORT fired during the 15:00–16:00 ET power-hour phase are recorded. "
            "Prep and after-close plans are not entries. "
            "Exit at the signal's own stop, or at the 15:45 ET flatten the desk already uses when the stop has not printed. "
            f"${UNDERLYING_NOTIONAL:,.0f} notional on the underlying. Modeled, not an order."
        ),
    },
    "lottery_v2": {
        "label": "Lottery v2",
        "basis": "premium",
        "rule": (
            "Lottery v2's own ladder, log only: sell half at 5×, the rest at 10× or a 50% giveback "
            "from the peak close after 5×, otherwise the 15:45 ET time exit. The stop is the premium. "
            "P&L uses the ticket's contract count on the blended exit. "
            "Modeled from observed bids. Not sent to the journal or to Webull."
        ),
    },
    "levels": {
        "label": "Levels",
        "basis": "underlying",
        "rule": (
            "BUY_LEVEL's own ladder: exit at the next listed target still above the entry. "
            "Stop when spot loses support the way the lane already marks LEVEL_COOL "
            "(spot under support × 0.98); the exit price is that support. "
            "If every target is already through at entry, or the card has no target and no support, "
            f"settle at the close {LEVEL_FALLBACK_SESSIONS} weekday sessions later. "
            f"${UNDERLYING_NOTIONAL:,.0f} notional. Modeled."
        ),
    },
    "chase": {
        "label": "Chase",
        "basis": "premium",
        "rule": (
            "Chase (BUY_RISKY) states no exit. "
            "Modeled rule, the same 15:45 ET flatten the other 0DTE desks use: "
            "one contract, exit at the first bid at or after 15:45 ET on the signal day. "
            "If that bid never arrives, the row closes unpriced and is not a win or a loss. "
            "Not a journal fill and not an order."
        ),
    },
}


def default_path() -> Path:
    override = str(os.environ.get("STRATEGY_RECORD_PATH") or "").strip()
    if override:
        return Path(override)
    return ROOT / "outputs" / "strategy_record.json"


def _now(now: datetime | None = None) -> datetime:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def _as_et(moment: datetime) -> datetime:
    return _now(moment).astimezone(ET)


def _ct_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(CT).date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    if len(text) >= 10 and text[4:5] == "-" and "T" not in text[:11]:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(CT).date()


def sessions_held(entry_at: Any, now: datetime) -> int:
    """Weekday sessions after the entry date, through ``now`` (Chicago dates)."""
    start = _ct_date(entry_at)
    end = _ct_date(now)
    if start is None or end is None or end <= start:
        return 0
    counted = 0
    cursor = start
    while cursor < end:
        cursor += timedelta(days=1)
        if cursor.weekday() < 5:
            counted += 1
    return counted


def _f(value: Any) -> float | None:
    number = finite_float(value)
    if number is None or number <= 0:
        return None
    return float(number)


def _signed(value: Any) -> float | None:
    return finite_float(value)


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if hasattr(value, "to_dict"):
        try:
            out = value.to_dict()
        except Exception:  # noqa: BLE001
            return {}
        return out if isinstance(out, dict) else {}
    return {}


def _first_price(sources: list[dict[str, Any]], keys: tuple[str, ...]) -> float | None:
    for source in sources:
        for key in keys:
            price = _f(source.get(key))
            if price is not None:
                return price
    return None


def _quote_map(quotes: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(quotes, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, value in quotes.items():
        symbol = str(key or "").upper()
        if symbol:
            out[symbol] = _as_dict(value)
    return out


def _rows(board: Any, *keys: str) -> list[dict[str, Any]]:
    if not isinstance(board, dict):
        return []
    found: list[dict[str, Any]] = []
    seen: set[int] = set()
    for key in keys:
        for row in board.get(key) or []:
            if not isinstance(row, dict):
                continue
            marker = id(row)
            if marker in seen:
                continue
            seen.add(marker)
            found.append(row)
    return found


def _underlying_pnl(entry: float, exit_px: float, direction: str) -> float:
    raw = (exit_px - entry) / entry
    if direction == "short":
        raw = -raw
    return round(UNDERLYING_NOTIONAL * raw, 2)


def _premium_pnl(entry: float, exit_px: float, contracts: int) -> float:
    return round((exit_px - entry) * 100.0 * max(1, contracts), 2)


def _return_pct(entry: float, exit_px: float, direction: str) -> float:
    raw = (exit_px - entry) / entry * 100.0
    if direction == "short":
        raw = -raw
    return round(raw, 2)


def _blank_row(
    *,
    strategy: str,
    symbol: str,
    direction: str,
    anchor: str,
    entry: float,
    entry_at: str,
    source: str,
    basis: str,
    contracts: int = 1,
    target: float | None = None,
    stop: float | None = None,
    expiry: str | None = None,
    contract: str | None = None,
    detail: str = "",
) -> dict[str, Any]:
    spec = RULES[strategy]
    return {
        "id": f"{strategy}|{symbol}|{anchor}|{direction}|{entry_at}",
        "strategy": strategy,
        "strategy_label": spec["label"],
        "symbol": symbol,
        "direction": direction,
        "anchor": anchor,
        "status": "open",
        "outcome_kind": "modeled",
        "basis": basis,
        "entry": round(entry, 4),
        "exit": None,
        "entry_at": entry_at,
        "exit_at": None,
        "pnl_usd": None,
        "return_pct": None,
        "win": None,
        "contracts": contracts if basis == "premium" else 1,
        "notional_usd": UNDERLYING_NOTIONAL if basis == "underlying" else None,
        "outcome_rule": spec["rule"],
        "exit_reason": None,
        "source": source,
        "mark": round(entry, 4),
        "unrealized_pnl_usd": 0.0,
        "unrealized_pct": 0.0,
        "target": target,
        "stop": stop,
        "expiry": expiry,
        "contract": contract,
        "detail": detail[:280],
        "ladder": None,
        # Underlying entry is itself a price. Premium marks start only when a bid is seen.
        "saw_mark": basis == "underlying",
        # True while this appearance was on the board at the end of the last snapshot.
        "on_board": False,
    }


def _mark_open(row: dict[str, Any], mark: float | None) -> None:
    if row.get("status") != "open" or mark is None:
        return
    entry = _f(row.get("entry"))
    if entry is None:
        return
    direction = str(row.get("direction") or "long")
    row["mark"] = round(mark, 4)
    row["saw_mark"] = True
    if row.get("basis") == "premium":
        row["unrealized_pnl_usd"] = _premium_pnl(entry, mark, int(row.get("contracts") or 1))
        row["unrealized_pct"] = _return_pct(entry, mark, "long")
    else:
        row["unrealized_pnl_usd"] = _underlying_pnl(entry, mark, direction)
        row["unrealized_pct"] = _return_pct(entry, mark, direction)


def _close(row: dict[str, Any], exit_px: float, reason: str, when: datetime) -> None:
    if row.get("status") != "open":
        return
    entry = _f(row.get("entry"))
    if entry is None or exit_px <= 0:
        return
    direction = str(row.get("direction") or "long")
    if row.get("basis") == "premium":
        pnl = _premium_pnl(entry, exit_px, int(row.get("contracts") or 1))
        ret = _return_pct(entry, exit_px, "long")
    else:
        pnl = _underlying_pnl(entry, exit_px, direction)
        ret = _return_pct(entry, exit_px, direction)
    row["status"] = "closed"
    row["exit"] = round(exit_px, 4)
    row["exit_at"] = _now(when).astimezone(timezone.utc).isoformat()
    row["exit_reason"] = reason
    row["pnl_usd"] = pnl
    row["return_pct"] = ret
    row["win"] = True if pnl > 0 else False if pnl < 0 else None
    row["mark"] = round(exit_px, 4)
    row["unrealized_pnl_usd"] = None
    row["unrealized_pct"] = None


def _close_unpriced(row: dict[str, Any], reason: str, when: datetime) -> None:
    if row.get("status") != "open":
        return
    row["status"] = "closed"
    row["exit"] = None
    row["exit_at"] = _now(when).astimezone(timezone.utc).isoformat()
    row["exit_reason"] = reason
    row["pnl_usd"] = None
    row["return_pct"] = None
    row["win"] = None
    row["unrealized_pnl_usd"] = None
    row["unrealized_pct"] = None


def _stopped(direction: str, mark: float, stop: float | None) -> bool:
    if stop is None:
        return False
    if direction == "short":
        return mark >= stop
    return mark <= stop


def _target_hit(direction: str, mark: float, target: float | None) -> bool:
    if target is None:
        return False
    if direction == "short":
        return mark <= target
    return mark >= target


def _et_day(value: Any) -> date | None:
    """Session date in America/New_York. A bare YYYY-MM-DD is already that date."""
    if isinstance(value, datetime):
        return _as_et(value).date()
    text = str(value or "").strip()
    if len(text) >= 10 and text[4:5] == "-" and "T" not in text[:11]:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ET)
    return moment.astimezone(ET).date()


def _parse_moment(value: Any, fallback: datetime) -> datetime:
    text = str(value or "").strip()
    if not text:
        return fallback
    try:
        if "T" in text:
            return _now(datetime.fromisoformat(text.replace("Z", "+00:00")))
        return datetime.fromisoformat(text[:10]).replace(tzinfo=ET)
    except ValueError:
        return fallback


def _past_flatten(row: dict[str, Any], now: datetime) -> bool:
    moment = _as_et(now)
    entry_day = _et_day(row.get("entry_at"))
    if entry_day is None:
        return False
    if moment.date() > entry_day:
        return True
    return moment.date() == entry_day and moment.time() >= FLATTEN_ET


# Beauty, Levels, and ML6 persist the first signaled_at. Power Hour calls
# signal_timestamps() on every classify and does not store it, so that stamp
# changes every snapshot and must not identify a trade. Lottery v2 and Chase
# do not carry a stable stamp on the live card.
_STICKY_STAMP_STRATEGIES = frozenset({"beauty", "levels", "ml6"})


def _sticky_stamp(row: dict[str, Any], strategy: str) -> str | None:
    """Persisted first-signal time, or None when the board has no stable stamp."""
    if strategy not in _STICKY_STAMP_STRATEGIES:
        return None
    for key in ("signaled_at", "logged_at"):
        text = str(row.get(key) or "").strip()
        if text and _ct_date(text) is not None:
            return text
    return None


def _stamp_eq(left: Any, right: Any) -> bool:
    a = _parse_moment(left, _now()) if str(left or "").strip() else None
    b = _parse_moment(right, _now()) if str(right or "").strip() else None
    if a is None or b is None:
        return False
    return abs((a - b).total_seconds()) < 1.0


def _same_identity(row: dict[str, Any], strategy: str, symbol: str, anchor: str, direction: str) -> bool:
    return (
        row.get("strategy") == strategy
        and row.get("symbol") == symbol
        and row.get("anchor") == anchor
        and str(row.get("direction") or "long") == direction
    )


def _entry_stamp(row: dict[str, Any], now: datetime, source: str) -> str:
    if source == "backfill":
        for key in ("signaled_at", "logged_at", "generated_at", "session_date"):
            text = str(row.get(key) or "").strip()
            if text:
                parsed = _ct_date(text)
                if parsed is not None:
                    if "T" in text:
                        return text
                    return datetime(parsed.year, parsed.month, parsed.day, 15, 0, tzinfo=ET).astimezone(timezone.utc).isoformat()
    for key in ("signaled_at", "logged_at"):
        text = str(row.get(key) or "").strip()
        if text and _ct_date(text) is not None:
            return text
    return _now(now).astimezone(timezone.utc).isoformat()


def _remember(
    rows: list[dict[str, Any]],
    *,
    strategy: str,
    symbol: str,
    direction: str,
    anchor: str,
    entry: float,
    entry_at: str,
    source: str,
    basis: str,
    contracts: int = 1,
    target: float | None = None,
    stop: float | None = None,
    expiry: str | None = None,
    contract: str | None = None,
    detail: str = "",
    sticky_at: str | None = None,
    seen: set[str] | None = None,
) -> None:
    """Record one appearance of a signal.

    ``seen`` is the forward snapshot. A row left on the board from the previous
    snapshot is the same trade, including after it has closed. A sticky
    signaled_at (Beauty, Levels, ML6) is the same trade for as long as that
    stamp is unchanged, even when the card drops off for a snapshot. Day-scoped
    desks keep one trade per session date and contract (the date is in
    ``anchor``) even when a healthy snapshot that day omits the card. A new
    session date is a new anchor, so it is a new trade. Backfill (``seen is
    None``) keeps one row per identity.
    """

    def _matches(row: dict[str, Any]) -> bool:
        return _same_identity(row, strategy, symbol, anchor, direction)

    if strategy in DAY_SCOPED:
        held = [row for row in rows if _matches(row) and row.get("entry") is not None]
        if held:
            if seen is not None:
                seen.add(str(held[-1].get("id")))
            return
    elif sticky_at:
        adopted = _adopt_unpriced_archive(
            rows,
            strategy=strategy,
            symbol=symbol,
            sticky_at=sticky_at,
            anchor=anchor,
            entry=entry,
            target=target,
            stop=stop,
            expiry=expiry,
            contract=contract,
            detail=detail,
            basis=basis,
            contracts=contracts,
        )
        if adopted is not None:
            if seen is not None:
                seen.add(str(adopted.get("id")))
            return
        for row in rows:
            if _matches(row) and row.get("entry") is not None and _stamp_eq(row.get("entry_at"), sticky_at):
                if seen is not None:
                    seen.add(str(row.get("id")))
                return
    elif seen is not None:
        held = [row for row in rows if _matches(row) and row.get("on_board") and row.get("entry") is not None]
        if held:
            seen.add(str(held[-1].get("id")))
            return
    elif any(_matches(row) and row.get("entry") is not None for row in rows):
        return

    stamped = sticky_at or entry_at
    created = _blank_row(
        strategy=strategy,
        symbol=symbol,
        direction=direction,
        anchor=anchor,
        entry=entry,
        entry_at=stamped,
        source=source,
        basis=basis,
        contracts=contracts,
        target=target,
        stop=stop,
        expiry=expiry,
        contract=contract,
        detail=detail,
    )
    created["on_board"] = seen is not None
    rows.append(created)
    if seen is not None:
        seen.add(str(created["id"]))


def _ingest_patterns(rows: list[dict[str, Any]], board: Any, now: datetime, source: str, seen: set[str] | None = None) -> None:
    for row in _rows(board, "buy_pattern", "short_pattern"):
        action = str(row.get("action") or "")
        if action not in {"BUY_PATTERN", "SHORT_PATTERN"}:
            continue
        symbol = str(row.get("symbol") or "").upper()
        spot = _f(row.get("spot") or row.get("last"))
        if not symbol or spot is None:
            continue
        direction = "short" if action == "SHORT_PATTERN" else "long"
        pattern = str(row.get("pattern") or "PATTERN")
        _remember(
            rows,
            strategy="patterns",
            symbol=symbol,
            direction=direction,
            anchor=pattern,
            entry=spot,
            entry_at=_entry_stamp(row, now, source),
            source=source,
            basis="underlying",
            target=_f(row.get("target")),
            stop=_f(row.get("stop")),
            detail=str(row.get("detail") or row.get("headline") or ""),
            seen=seen,
        )


def _ingest_beauty(rows: list[dict[str, Any]], board: Any, now: datetime, source: str, seen: set[str] | None = None) -> None:
    for row in _rows(board, "buy_beauty", "buy_now"):
        if str(row.get("action") or "") != "BUY_BEAUTY":
            continue
        symbol = str(row.get("symbol") or "").upper()
        ask = _f(row.get("ask"))
        if not symbol or ask is None:
            continue
        contract = str(row.get("contract") or "").strip()
        anchor = contract or f"{row.get('expiry')}|{row.get('strike')}"
        mult = _f(row.get("target_premium_mult")) or BEAUTY_TARGET_MULT
        _remember(
            rows,
            strategy="beauty",
            symbol=symbol,
            direction="long",
            anchor=anchor,
            entry=ask,
            entry_at=_entry_stamp(row, now, source),
            source=source,
            basis="premium",
            target=round(ask * mult, 4),
            expiry=str(row.get("expiry") or "")[:10] or None,
            contract=contract or None,
            detail=str(row.get("detail") or row.get("headline") or ""),
            sticky_at=_sticky_stamp(row, "beauty"),
            seen=seen,
        )


def _board_failed(board: Any) -> bool:
    return isinstance(board, dict) and bool(str(board.get("error") or "").strip())


def _swing_readable(snapshot: dict[str, Any]) -> bool:
    """True when this snapshot has a real swing list, not a missing or failed scan."""
    if "horizons" in snapshot and isinstance(snapshot.get("horizons"), dict):
        horizons = snapshot["horizons"]
        if _board_failed(horizons):
            return False
        if "swing" in horizons:
            return True
    cards = snapshot.get("action_cards") if isinstance(snapshot.get("action_cards"), dict) else None
    if isinstance(cards, dict) and "swing_quality" in cards and not _board_failed(cards):
        return True
    return False


def _readable_strategies(snapshot: dict[str, Any]) -> set[str]:
    """Strategies whose board is present and did not fail.

    An error field, or a missing board key, is not the signal leaving. Lottery v2
    keeps the previous dict and adds ``error`` on failure; that is still a failure.
    """
    ready: set[str] = set()
    for strategy, key in _BOARD_KEY.items():
        if key not in snapshot:
            continue
        board = snapshot.get(key)
        if board is None or _board_failed(board):
            continue
        ready.add(strategy)
    if _swing_readable(snapshot):
        ready.add("swing")
    return ready


def _swing_rows(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Uncapped quality swing rows. The 12-card swing_quality list is only a fallback."""
    horizons = snapshot.get("horizons") if isinstance(snapshot.get("horizons"), dict) else None
    if isinstance(horizons, dict) and "swing" in horizons and not _board_failed(horizons):
        return [row for row in (horizons.get("swing") or []) if isinstance(row, dict) and row.get("quality")]
    cards = snapshot.get("action_cards") if isinstance(snapshot.get("action_cards"), dict) else {}
    if isinstance(cards, dict) and "swing_quality" in cards:
        return [row for row in (cards.get("swing_quality") or []) if isinstance(row, dict)]
    return []


def _ingest_swing(rows: list[dict[str, Any]], snapshot: dict[str, Any], now: datetime, source: str, seen: set[str] | None = None) -> None:
    for row in _swing_rows(snapshot):
        symbol = str(row.get("symbol") or "").upper()
        entry = _f(row.get("entry") if row.get("entry") is not None else row.get("last_price"))
        if not symbol or entry is None:
            continue
        _remember(
            rows,
            strategy="swing",
            symbol=symbol,
            direction="long",
            anchor="quality",
            entry=entry,
            entry_at=_entry_stamp(row, now, source),
            source=source,
            basis="underlying",
            target=_f(row.get("target")),
            stop=_f(row.get("stop")),
            detail="quality swing card",
            seen=seen,
        )


def _ml6_actions(board: Any) -> dict[str, Any]:
    if not isinstance(board, dict):
        return {}
    actions = board.get("actions")
    if isinstance(actions, dict):
        return actions
    return board


def _ingest_ml6(rows: list[dict[str, Any]], board: Any, now: datetime, source: str, seen: set[str] | None = None) -> None:
    actions = _ml6_actions(board)
    for row in _rows(actions, "buy_now"):
        if str(row.get("action") or "") != "BUY_NOW":
            continue
        if str(row.get("desk") or "ml6").lower() not in {"ml6", ""}:
            continue
        symbol = str(row.get("symbol") or "").upper()
        ask = _f(row.get("ask"))
        if not symbol or ask is None:
            continue
        contract = str(row.get("contract") or "").strip()
        anchor = contract or f"{row.get('expiry')}|{row.get('strike')}"
        _remember(
            rows,
            strategy="ml6",
            symbol=symbol,
            direction="long",
            anchor=anchor,
            entry=ask,
            entry_at=_entry_stamp(row, now, source),
            source=source,
            basis="premium",
            target=round(ask * (1.0 + ML6_TAKE_PROFIT_PCT / 100.0), 4),
            stop=round(ask * (1.0 - ML6_STOP_LOSS_PCT / 100.0), 4),
            expiry=str(row.get("expiry") or "")[:10] or None,
            contract=contract or None,
            detail=str(row.get("detail") or row.get("headline") or ""),
            sticky_at=_sticky_stamp(row, "ml6"),
            seen=seen,
        )


def _ingest_power_hour(rows: list[dict[str, Any]], board: Any, now: datetime, source: str, seen: set[str] | None = None) -> None:
    if not isinstance(board, dict):
        return
    phase = str(board.get("session_phase") or "")
    if phase != "power_hour":
        return
    day = _as_et(now).date().isoformat()
    for row in _rows(board, "long", "short"):
        action = str(row.get("action") or "").upper()
        if action not in {"LONG", "SHORT"}:
            continue
        if str(row.get("session_phase") or phase) != "power_hour":
            continue
        symbol = str(row.get("symbol") or "").upper()
        last = _f(row.get("last"))
        if not symbol or last is None:
            continue
        direction = "short" if action == "SHORT" else "long"
        _remember(
            rows,
            strategy="power_hour",
            symbol=symbol,
            direction=direction,
            anchor=day,
            entry=last,
            entry_at=_entry_stamp(row, now, source),
            source=source,
            basis="underlying",
            stop=_f(row.get("stop")),
            detail=str(row.get("risk_line") or row.get("detail") or ""),
            # signaled_at is regenerated on every classify. The session day in the anchor is the identity.
            seen=seen,
        )


def _ingest_lottery(rows: list[dict[str, Any]], board: Any, now: datetime, source: str, seen: set[str] | None = None) -> None:
    tickets = board if isinstance(board, list) else _rows(board, "tickets")
    for row in tickets:
        if str(row.get("action") or "") != "LOG":
            continue
        symbol = str(row.get("symbol") or "").upper()
        ask = _f(row.get("ask"))
        if not symbol or ask is None:
            continue
        day = str(row.get("session_date") or "")[:10] or _as_et(now).date().isoformat()
        contract = str(row.get("contract") or "").strip()
        anchor = f"{day}|{contract or symbol}"
        try:
            contracts = int(row.get("contracts") or 1)
        except (TypeError, ValueError):
            contracts = 1
        contracts = max(1, contracts)
        _remember(
            rows,
            strategy="lottery_v2",
            symbol=symbol,
            direction="long",
            anchor=anchor,
            entry=ask,
            entry_at=_entry_stamp(row, now, source),
            source=source,
            basis="premium",
            contracts=contracts,
            expiry=str(row.get("expiry") or "")[:10] or None,
            contract=contract or None,
            detail=str(row.get("exit_plan") or row.get("detail") or ""),
            seen=seen,
        )


def _ingest_levels(rows: list[dict[str, Any]], board: Any, now: datetime, source: str, seen: set[str] | None = None) -> None:
    for row in _rows(board, "buy_level", "buy_now"):
        if str(row.get("action") or "") != "BUY_LEVEL":
            continue
        symbol = str(row.get("symbol") or "").upper()
        spot = _f(row.get("spot"))
        if not symbol or spot is None:
            continue
        targets = []
        for raw in row.get("targets") or []:
            price = _f(raw)
            if price is not None:
                targets.append(price)
        remaining = [price for price in targets if price > spot]
        target = min(remaining) if remaining else None
        _remember(
            rows,
            strategy="levels",
            symbol=symbol,
            direction="long",
            anchor="breakout",
            entry=spot,
            entry_at=_entry_stamp(row, now, source),
            source=source,
            basis="underlying",
            target=target,
            stop=_f(row.get("support")),
            detail=str(row.get("detail") or row.get("headline") or ""),
            sticky_at=_sticky_stamp(row, "levels"),
            seen=seen,
        )


def _ingest_chase(rows: list[dict[str, Any]], board: Any, now: datetime, source: str, seen: set[str] | None = None) -> None:
    for row in _rows(board, "buy_risky"):
        if str(row.get("action") or "") != "BUY_RISKY":
            continue
        symbol = str(row.get("symbol") or "").upper()
        ask = _f(row.get("ask"))
        if not symbol or ask is None:
            continue
        day = _as_et(now).date().isoformat()
        contract = str(row.get("contract") or "").strip()
        anchor = f"{day}|{contract or symbol}"
        _remember(
            rows,
            strategy="chase",
            symbol=symbol,
            direction="long",
            anchor=anchor,
            entry=ask,
            entry_at=_entry_stamp(row, now, source),
            source=source,
            basis="premium",
            expiry=str(row.get("expiry") or "")[:10] or None,
            contract=contract or None,
            detail=str(row.get("detail") or row.get("headline") or ""),
            seen=seen,
        )


def _spot_index(snapshot: dict[str, Any]) -> dict[str, float]:
    quotes = _quote_map(snapshot.get("quotes"))
    spots: dict[str, float] = {}
    for symbol, quote in quotes.items():
        price = _first_price([quote], ("last", "price", "mid", "regular_market_price"))
        if price is not None:
            spots[symbol] = price
    boards = (
        snapshot.get("chart_patterns"),
        snapshot.get("level_watch"),
        snapshot.get("power_hour"),
    )
    for board in boards:
        if not isinstance(board, dict):
            continue
        pool: list[Any] = []
        for key in ("buy_pattern", "short_pattern", "buy_level", "long", "short", "all", "watch"):
            pool.extend(board.get(key) or [])
        for row in pool:
            if not isinstance(row, dict):
                continue
            symbol = str(row.get("symbol") or "").upper()
            price = _first_price([row], ("spot", "last", "last_price"))
            if symbol and price is not None and symbol not in spots:
                spots[symbol] = price
    for row in _swing_rows(snapshot):
        symbol = str(row.get("symbol") or "").upper()
        price = _first_price([row], ("last_price", "entry"))
        if symbol and price is not None and symbol not in spots:
            spots[symbol] = price
    return spots


def _bid_index(snapshot: dict[str, Any]) -> dict[str, float]:
    bids: dict[str, float] = {}

    def take(row: dict[str, Any]) -> None:
        contract = str(row.get("contract") or "").strip()
        bid = _first_price([row], ("bid", "mark"))
        if contract and bid is not None:
            bids[contract] = bid

    beauty = snapshot.get("beauty_monthly")
    for row in _rows(beauty, "buy_beauty", "watch", "all"):
        take(row)
    ml6 = _ml6_actions(snapshot.get("ml6"))
    for row in _rows(ml6, "buy_now", "sell_now", "hold", "all"):
        take(row)
    lottery = snapshot.get("lottery_v2")
    for row in (lottery if isinstance(lottery, list) else _rows(lottery, "tickets")):
        if isinstance(row, dict):
            take(row)
    for row in _rows(snapshot.get("chase_radar"), "buy_risky", "watch"):
        take(row)
    return bids


def _tape_index(snapshot: dict[str, Any]) -> dict[str, dict[str, float | None]]:
    quotes = _quote_map(snapshot.get("quotes"))
    tape: dict[str, dict[str, float | None]] = {}
    for symbol, quote in quotes.items():
        tape[symbol] = {
            "mom5": _signed(quote.get("mom_5m_pct")),
            "session": _signed(quote.get("session_change_pct") if quote.get("session_change_pct") is not None else quote.get("change_pct")),
        }
    ml6 = _ml6_actions(snapshot.get("ml6"))
    for row in _rows(ml6, "buy_now", "sell_now", "hold", "all"):
        symbol = str(row.get("symbol") or "").upper()
        if not symbol:
            continue
        current = tape.setdefault(symbol, {"mom5": None, "session": None})
        if current["mom5"] is None:
            current["mom5"] = _signed(row.get("mom_5m_pct"))
        if current["session"] is None:
            current["session"] = _signed(row.get("live_change_pct"))
    return tape


def _ml6_sell_bid(snapshot: dict[str, Any]) -> dict[str, tuple[float, str]]:
    """SELL_NOW the ML6 desk already computed. Read-only; nothing is sent."""
    out: dict[str, tuple[float, str]] = {}
    for row in _rows(_ml6_actions(snapshot.get("ml6")), "sell_now"):
        if str(row.get("action") or "") != "SELL_NOW":
            continue
        symbol = str(row.get("symbol") or "").upper()
        bid = _first_price([row], ("bid", "mark"))
        if symbol and bid is not None:
            out[symbol] = (bid, str(row.get("detail") or "ML6 SELL NOW"))
    return out


def _settle_underlying_levels(row: dict[str, Any], mark: float, now: datetime, *, fallback_sessions: int | None) -> None:
    direction = str(row.get("direction") or "long")
    target = _f(row.get("target"))
    stop = _f(row.get("stop"))
    entry = _f(row.get("entry"))
    if entry is None:
        return
    # A target already behind the entry is not a fresh objective.
    if target is not None and direction == "long" and target <= entry:
        target = None
    if target is not None and direction == "short" and target >= entry:
        target = None
    if _target_hit(direction, mark, target):
        _close(row, float(target), "target", now)
        return
    if _stopped(direction, mark, stop):
        _close(row, float(stop), "stop", now)
        return
    if target is None and stop is None and fallback_sessions is not None:
        if sessions_held(row.get("entry_at"), now) >= fallback_sessions:
            _close(row, mark, f"{fallback_sessions}-session close (no target or stop on the signal)", now)


def _settle_row(row: dict[str, Any], snapshot: dict[str, Any], now: datetime) -> None:
    if row.get("status") != "open":
        return
    strategy = str(row.get("strategy") or "")
    symbol = str(row.get("symbol") or "")
    spots = snapshot.get("_spots") if isinstance(snapshot.get("_spots"), dict) else {}
    bids = snapshot.get("_bids") if isinstance(snapshot.get("_bids"), dict) else {}
    tape = snapshot.get("_tape") if isinstance(snapshot.get("_tape"), dict) else {}
    contract = str(row.get("contract") or "")
    spot = _f(spots.get(symbol))
    bid = _f(bids.get(contract)) if contract else None

    if strategy == "patterns":
        mark = spot if spot is not None else _stored_bid(row, None)
        if mark is None:
            return
        if spot is not None:
            _mark_open(row, spot)
        _settle_underlying_levels(row, mark, now, fallback_sessions=PATTERN_FALLBACK_SESSIONS)
        return

    if strategy == "swing":
        if spot is None:
            if sessions_held(row.get("entry_at"), now) >= SWING_FORWARD_SESSIONS:
                stored = _stored_bid(row, None)
                if stored is not None:
                    _close(row, stored, f"{SWING_FORWARD_SESSIONS}-session close", now)
            return
        _mark_open(row, spot)
        entry = _f(row.get("entry")) or spot
        target = _f(row.get("target"))
        stop = _f(row.get("stop"))
        if target is not None and target <= entry:
            target = None
        if _target_hit("long", spot, target):
            _close(row, float(target), "target", now)
            return
        if _stopped("long", spot, stop):
            _close(row, float(stop), "stop", now)
            return
        if sessions_held(row.get("entry_at"), now) >= SWING_FORWARD_SESSIONS:
            _close(row, spot, f"{SWING_FORWARD_SESSIONS}-session close", now)
        return

    if strategy == "levels":
        if spot is None:
            return
        _mark_open(row, spot)
        target = _f(row.get("target"))
        support = _f(row.get("stop"))
        if _target_hit("long", spot, target):
            _close(row, float(target), "target", now)
            return
        if support is not None and spot < support * LEVEL_SUPPORT_FAIL:
            _close(row, support, "support lost", now)
            return
        if target is None and support is None and sessions_held(row.get("entry_at"), now) >= LEVEL_FALLBACK_SESSIONS:
            _close(row, spot, f"{LEVEL_FALLBACK_SESSIONS}-session close (no target or support)", now)
        return

    if strategy == "power_hour":
        if spot is not None:
            _mark_open(row, spot)
            direction = str(row.get("direction") or "long")
            stop = _f(row.get("stop"))
            if _stopped(direction, spot, stop):
                _close(row, float(stop), "stop", now)
                return
        if _past_flatten(row, now):
            price = spot if spot is not None else _stored_bid(row, None)
            if price is not None:
                _close(row, price, "15:45 ET flatten", now)
        return

    if strategy == "beauty":
        if bid is not None:
            _mark_open(row, bid)
            target = _f(row.get("target"))
            if target is not None and bid >= target:
                _close(row, bid, "3× premium", now)
                return
        _settle_option_expiry(row, bid, now)
        return

    if strategy == "ml6":
        sell = (snapshot.get("_ml6_sells") or {}).get(symbol) if isinstance(snapshot.get("_ml6_sells"), dict) else None
        if sell is not None:
            _close(row, float(sell[0]), f"ML6 exit · {sell[1]}"[:180], now)
            return
        if bid is not None:
            _mark_open(row, bid)
            entry = _f(row.get("entry")) or 0.0
            move = (bid - entry) / entry * 100.0 if entry else 0.0
            if move >= ML6_TAKE_PROFIT_PCT:
                _close(row, bid, "take profit +80%", now)
                return
            if move <= -ML6_STOP_LOSS_PCT:
                _close(row, bid, "stop −40%", now)
                return
        symbol_tape = tape.get(symbol) if isinstance(tape.get(symbol), dict) else {}
        mom5 = symbol_tape.get("mom5")
        session = symbol_tape.get("session")
        tape_reason = None
        if mom5 is not None and float(mom5) <= ML6_DUMP_5M:
            tape_reason = f"5m dump {float(mom5):+.2f}%"
        elif session is not None and float(session) <= ML6_SESSION_DUMP:
            tape_reason = f"session dump {float(session):+.1f}%"
        if tape_reason and bid is not None:
            _close(row, bid, tape_reason, now)
            return
        # The option's expiry is the end of the contract. A bid is only indexed
        # while the contract is still on the board, so use the last stored bid.
        _settle_option_expiry(row, bid, now)
        return

    if strategy == "lottery_v2":
        _settle_lottery(row, bid, now)
        return

    if strategy == "chase":
        if bid is not None:
            _mark_open(row, bid)
        if _past_flatten(row, now):
            _flatten_premium(row, bid, now, "15:45 ET flatten")
        return


def _settle_lottery(row: dict[str, Any], bid: float | None, now: datetime) -> None:
    """One new print through Lottery v2's ladder. Interim prints do not close the ticket."""
    from odte_scanner.signals.lottery_v2 import LotteryV2Rules

    rules = LotteryV2Rules()
    entry = _f(row.get("entry"))
    if entry is None:
        return
    ladder = row.get("ladder") if isinstance(row.get("ladder"), dict) else {"half_px": None, "peak_close": entry}
    if bid is not None:
        _mark_open(row, bid)
        peak = float(ladder.get("peak_close") or entry)
        prior_peak = peak
        peak = max(peak, bid)
        ladder["peak_close"] = peak
        half = _f(ladder.get("half_px")) if ladder.get("half_px") is not None else None
        # _f rejects <= 0; a half fill is always a positive premium.
        if half is None and bid >= entry * rules.half_multiple:
            half = bid
            ladder["half_px"] = half
        rest = None
        reason = None
        if half is not None:
            if bid >= entry * rules.rest_multiple:
                rest = bid
                reason = "10×"
            elif prior_peak >= entry * rules.half_multiple and bid <= prior_peak * (1.0 - rules.giveback_from_peak):
                rest = bid
                reason = "50% giveback from peak"
        if rest is None and _past_flatten(row, now):
            if half is None:
                half = bid
                ladder["half_px"] = half
            rest = bid
            reason = "15:45 ET time exit"
        row["ladder"] = {"half_px": ladder.get("half_px"), "peak_close": ladder.get("peak_close")}
        if rest is not None and half is not None and reason:
            blended = 0.5 * float(half) + 0.5 * float(rest)
            _close(row, blended, reason, now)
        return
    if _past_flatten(row, now):
        half = _f(ladder.get("half_px")) if ladder.get("half_px") is not None else None
        last = _stored_bid(row, None)
        if last is not None:
            if half is None:
                half = last
            blended = 0.5 * float(half) + 0.5 * float(last)
            _close(row, blended, "15:45 ET time exit", now)
        else:
            _close_unpriced(row, "15:45 ET passed and no bid was seen", now)


def _stored_bid(row: dict[str, Any], bid: float | None) -> float | None:
    """Live bid, otherwise the last bid actually observed after entry."""
    if bid is not None:
        return bid
    if row.get("saw_mark"):
        return _f(row.get("mark"))
    return None


def _flatten_premium(row: dict[str, Any], bid: float | None, now: datetime, reason: str) -> None:
    price = _stored_bid(row, bid)
    if price is not None:
        _close(row, price, reason, now)
        return
    _close_unpriced(row, "15:45 ET passed and no bid was seen", now)


def _settle_option_expiry(row: dict[str, Any], bid: float | None, now: datetime) -> bool:
    """Close an option at expiry using the live bid or the last one stored."""
    expiry = str(row.get("expiry") or "")[:10]
    today = _as_et(now).date().isoformat()
    if not expiry or today <= expiry:
        return False
    price = _stored_bid(row, bid)
    if price is not None:
        _close(row, price, "expiry, last bid", now)
    else:
        _close_unpriced(row, "expiry passed and no bid was seen", now)
    return True


def _ingest(
    rows: list[dict[str, Any]],
    snapshot: dict[str, Any],
    now: datetime,
    source: str,
    seen: set[str] | None = None,
    readable: set[str] | None = None,
) -> None:
    """``readable is None`` ingests every strategy present (backfill)."""

    def _ok(strategy: str) -> bool:
        return readable is None or strategy in readable

    if _ok("patterns"):
        _ingest_patterns(rows, snapshot.get("chart_patterns"), now, source, seen)
    if _ok("beauty"):
        _ingest_beauty(rows, snapshot.get("beauty_monthly"), now, source, seen)
    if _ok("swing"):
        _ingest_swing(rows, snapshot, now, source, seen)
    if _ok("ml6"):
        _ingest_ml6(rows, snapshot.get("ml6"), now, source, seen)
    if _ok("power_hour"):
        _ingest_power_hour(rows, snapshot.get("power_hour"), now, source, seen)
    if _ok("lottery_v2"):
        _ingest_lottery(rows, snapshot.get("lottery_v2"), now, source, seen)
    if _ok("levels"):
        _ingest_levels(rows, snapshot.get("level_watch"), now, source, seen)
    if _ok("chase"):
        _ingest_chase(rows, snapshot.get("chase_radar"), now, source, seen)


def _prepare(snapshot: dict[str, Any]) -> dict[str, Any]:
    prepared = dict(snapshot)
    prepared["_spots"] = _spot_index(snapshot)
    prepared["_bids"] = _bid_index(snapshot)
    prepared["_tape"] = _tape_index(snapshot)
    prepared["_ml6_sells"] = _ml6_sell_bid(snapshot)
    return prepared


def _finalize_stale_backfill(rows: list[dict[str, Any]], now: datetime) -> None:
    """Old saved signals with no price path are recorded, not given a made-up P&L."""
    for row in rows:
        if row.get("source") != "backfill" or row.get("status") != "open":
            continue
        strategy = str(row.get("strategy") or "")
        if strategy in INTRADAY:
            entry_day = _et_day(row.get("entry_at"))
            if entry_day is not None and entry_day < _as_et(now).date():
                _close_unpriced(row, "saved signal has no prints to settle", now)
            continue
        if strategy == "swing" and sessions_held(row.get("entry_at"), now) >= SWING_FORWARD_SESSIONS:
            _close_unpriced(row, "saved swing signal is older than 42 sessions and has no later close", now)
            continue
        if strategy in {"patterns", "levels"} and sessions_held(row.get("entry_at"), now) >= 60:
            mark = _f(row.get("mark"))
            entry = _f(row.get("entry"))
            if mark is None or entry is None or abs(mark - entry) < 1e-6:
                _close_unpriced(row, "saved signal is older than 60 sessions and has no later price", now)
            continue
        if strategy in {"beauty", "ml6"}:
            expiry = str(row.get("expiry") or "")[:10]
            today = _as_et(now).date().isoformat()
            if expiry and today > expiry:
                _close_unpriced(row, "saved signal expired with no bid", now)


def _load(path: Path) -> dict[str, Any]:
    raw = load_json_state(path)
    if not isinstance(raw, dict):
        raw = {}
    rows = [row for row in (raw.get("rows") or []) if isinstance(row, dict)]
    return {
        "version": 1,
        "kind": "modeled",
        "rows": rows,
        "backfill": raw.get("backfill") if isinstance(raw.get("backfill"), dict) else {},
    }


def _save(path: Path, book: dict[str, Any]) -> None:
    rows = list(book.get("rows") or [])
    open_rows = [row for row in rows if row.get("status") == "open"]
    closed = [row for row in rows if row.get("status") != "open"]
    closed.sort(key=lambda row: str(row.get("exit_at") or row.get("entry_at") or ""))
    book["rows"] = open_rows + closed[-4000:]
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(book, indent=2, default=str))


def _read_json(path: Path) -> Any:
    if not path.exists():
        return None
    return load_json_state(path)


def _already(rows: list[dict[str, Any]], strategy: str, symbol: str, anchor: str) -> bool:
    for row in rows:
        if row.get("strategy") == strategy and row.get("symbol") == symbol and row.get("anchor") == anchor:
            return True
    return False


def _archive_unpriced(
    rows: list[dict[str, Any]],
    *,
    strategy: str,
    symbol: str,
    anchor: str,
    entry_at: str,
    direction: str = "long",
    contract: str | None = None,
    detail: str = "",
) -> None:
    """A saved signal with no entry price. Count it, and do not invent a P&L."""
    if _already(rows, strategy, symbol, anchor):
        return
    spec = RULES[strategy]
    rows.append(
        {
            "id": f"{strategy}|{symbol}|{anchor}|{direction}|{entry_at}|archive",
            "strategy": strategy,
            "strategy_label": spec["label"],
            "symbol": symbol,
            "direction": direction,
            "anchor": anchor,
            "status": "closed",
            "outcome_kind": "modeled",
            "basis": spec["basis"],
            "entry": None,
            "exit": None,
            "entry_at": entry_at,
            "exit_at": entry_at,
            "pnl_usd": None,
            "return_pct": None,
            "win": None,
            "contracts": 1,
            "notional_usd": UNDERLYING_NOTIONAL if spec["basis"] == "underlying" else None,
            "outcome_rule": spec["rule"],
            "exit_reason": "saved signal had no entry price to settle",
            "source": "backfill",
            "mark": None,
            "unrealized_pnl_usd": None,
            "unrealized_pct": None,
            "target": None,
            "stop": None,
            "expiry": None,
            "contract": contract,
            "detail": detail[:280],
            "ladder": None,
        }
    )


def _live_cards(live: dict[str, Any] | None, strategy: str) -> list[dict[str, Any]]:
    if not isinstance(live, dict):
        return []
    if strategy == "beauty":
        return _rows(live.get("beauty_monthly"), "buy_beauty", "buy_now")
    if strategy == "levels":
        return _rows(live.get("level_watch"), "buy_level", "buy_now")
    if strategy == "ml6":
        return _rows(_ml6_actions(live.get("ml6")), "buy_now")
    return []


def _listed_on_live_board(live: dict[str, Any] | None, strategy: str, symbol: str, signaled_at: str) -> bool:
    """True when this price-less stamp is the signal the live card is already showing.

    Levels archives use anchor ``BUY_LEVEL`` and the live row uses ``breakout``, so
    the match is the symbol and the sticky signaled_at, not the archive anchor.
    A live card with a different stamp is a new signal; the old stamp stays historical.
    """
    action = {"beauty": "BUY_BEAUTY", "levels": "BUY_LEVEL", "ml6": "BUY_NOW"}.get(strategy)
    for card in _live_cards(live, strategy):
        if action and str(card.get("action") or "").upper() not in {action, ""}:
            continue
        if str(card.get("symbol") or "").upper() != symbol:
            continue
        card_stamp = _sticky_stamp(card, strategy)
        if card_stamp:
            if _stamp_eq(card_stamp, signaled_at):
                return True
            continue
        return True
    return False


def _adopt_unpriced_archive(
    rows: list[dict[str, Any]],
    *,
    strategy: str,
    symbol: str,
    sticky_at: str,
    anchor: str,
    entry: float,
    target: float | None,
    stop: float | None,
    expiry: str | None,
    contract: str | None,
    detail: str,
    basis: str,
    contracts: int,
) -> dict[str, Any] | None:
    """Turn an already-written price-less stamp into the live priced trade."""
    for row in rows:
        if row.get("strategy") != strategy or row.get("symbol") != symbol:
            continue
        if row.get("entry") is not None:
            continue
        if not _stamp_eq(row.get("entry_at"), sticky_at):
            continue
        row["anchor"] = anchor
        row["entry"] = round(entry, 4)
        row["status"] = "open"
        row["exit"] = None
        row["exit_at"] = None
        row["exit_reason"] = None
        row["pnl_usd"] = None
        row["return_pct"] = None
        row["win"] = None
        row["mark"] = round(entry, 4)
        row["unrealized_pnl_usd"] = 0.0
        row["unrealized_pct"] = 0.0
        row["target"] = target
        row["stop"] = stop
        row["expiry"] = expiry
        row["contract"] = contract
        row["detail"] = detail[:280]
        row["basis"] = basis
        row["contracts"] = contracts if basis == "premium" else 1
        row["notional_usd"] = UNDERLYING_NOTIONAL if basis == "underlying" else None
        row["saw_mark"] = basis == "underlying"
        row["on_board"] = True
        row["outcome_kind"] = "modeled"
        return row
    return None


def _ingest_signal_store(
    rows: list[dict[str, Any]],
    payload: Any,
    strategy: str,
    actions: set[str],
    live: dict[str, Any] | None = None,
) -> int:
    if not isinstance(payload, dict):
        return 0
    added = 0
    for value in payload.values():
        if not isinstance(value, dict):
            continue
        action = str(value.get("action") or "").upper()
        if action not in actions:
            continue
        symbol = str(value.get("symbol") or "").upper()
        entry_at = str(value.get("signaled_at") or "").strip()
        if not symbol or not entry_at:
            continue
        contract = str(value.get("contract") or "").strip()
        anchor = contract or action
        if _listed_on_live_board(live, strategy, symbol, entry_at):
            continue
        before = len(rows)
        _archive_unpriced(
            rows,
            strategy=strategy,
            symbol=symbol,
            anchor=anchor,
            entry_at=entry_at,
            contract=contract or None,
            detail=action,
        )
        added += len(rows) - before
    return added


def backfill_saved(
    book: dict[str, Any],
    root: Path,
    now: datetime,
    live: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Import signals already saved on disk. Does not fetch prices."""
    report: dict[str, Any] = {"imported": 0, "oldest": None, "files": []}
    before = len(book["rows"])
    candidates = [
        root / "outputs" / "lottery_v2_log.json",
        root / "outputs" / "last_api_snapshot.json",
        root / "outputs" / "latest_scan.json",
        root / "outputs" / "latest_ml6.json",
        root / "outputs" / "beauty_signal_times.json",
        root / "outputs" / "level_signal_times.json",
        root / "outputs" / "ml6_signal_times.json",
    ]
    for path in candidates:
        payload = _read_json(path)
        if payload is None:
            report["files"].append({"path": str(path.name), "found": False})
            continue
        report["files"].append({"path": str(path.name), "found": True})
        if path.name == "lottery_v2_log.json" and isinstance(payload, list):
            stamped = ""
            if payload and isinstance(payload[-1], dict):
                stamped = str(payload[-1].get("logged_at") or payload[-1].get("session_date") or "")
            _ingest(book["rows"], {"lottery_v2": {"tickets": payload}}, _parse_moment(stamped, now), "backfill")
            continue
        if path.name == "latest_ml6.json" and isinstance(payload, dict):
            _ingest(book["rows"], {"ml6": payload}, _parse_moment(payload.get("generated_at"), now), "backfill")
            continue
        if path.name == "beauty_signal_times.json":
            _ingest_signal_store(book["rows"], payload, "beauty", {"BUY_BEAUTY"}, live)
            continue
        if path.name == "level_signal_times.json":
            _ingest_signal_store(book["rows"], payload, "levels", {"BUY_LEVEL"}, live)
            continue
        if path.name == "ml6_signal_times.json":
            _ingest_signal_store(book["rows"], payload, "ml6", {"BUY_NOW"}, live)
            continue
        if isinstance(payload, dict):
            moment = _parse_moment(payload.get("generated_at"), now)
            snapshot = {
                "chart_patterns": payload.get("chart_patterns"),
                "beauty_monthly": payload.get("beauty_monthly"),
                "level_watch": payload.get("level_watch"),
                "power_hour": payload.get("power_hour"),
                "lottery_v2": payload.get("lottery_v2"),
                "ml6": payload.get("ml6"),
                "chase_radar": payload.get("chase_radar"),
                "action_cards": payload.get("action_cards"),
                "horizons": payload.get("horizons"),
                "quotes": (payload.get("watch") or {}).get("quotes") if isinstance(payload.get("watch"), dict) else payload.get("quotes"),
            }
            _ingest(book["rows"], snapshot, moment, "backfill")
    _finalize_stale_backfill(book["rows"], now)
    # The saved board listed these signals. Continue that appearance on the
    # first forward snapshot even if the imported outcome was already closed.
    for row in book["rows"][before:]:
        if row.get("entry") is not None:
            row["on_board"] = True
    added = book["rows"][before:]
    report["imported"] = len(added)
    dates = [_ct_date(row.get("entry_at")) for row in added]
    dates = [item for item in dates if item is not None]
    report["oldest"] = min(dates).isoformat() if dates else None
    report["note"] = (
        "No saved signals for these desks were on disk."
        if not any(item.get("found") for item in report["files"])
        else "Imported saved signals. Option rows whose session or expiry already passed, and that had no prints, are closed unpriced."
    )
    return report


def _summary(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for key, spec in RULES.items():
        mine = [row for row in rows if row.get("strategy") == key]
        closed = [row for row in mine if row.get("status") == "closed" and row.get("pnl_usd") is not None]
        unpriced = [row for row in mine if row.get("status") == "closed" and row.get("pnl_usd") is None]
        opened = [row for row in mine if row.get("status") == "open"]
        wins = sum(1 for row in closed if row.get("win") is True)
        losses = sum(1 for row in closed if row.get("win") is False)
        flats = sum(1 for row in closed if row.get("win") is None)
        pnl = round(sum(float(row.get("pnl_usd") or 0) for row in closed), 2)
        unreal = round(sum(float(row.get("unrealized_pnl_usd") or 0) for row in opened), 2)
        out.append(
            {
                "strategy": key,
                "label": spec["label"],
                "basis": spec["basis"],
                "rule": spec["rule"],
                "outcome_kind": "modeled",
                "signals": len(mine),
                "open": len(opened),
                "trades": len(closed),
                "wins": wins,
                "losses": losses,
                "flats": flats,
                "unpriced": len(unpriced),
                "pnl_usd": pnl,
                "unrealized_pnl_usd": unreal if opened else None,
            }
        )
    return out


def view(book: dict[str, Any]) -> dict[str, Any]:
    rows = list(book.get("rows") or [])
    open_rows = [row for row in rows if row.get("status") == "open"]
    closed_rows = [row for row in rows if row.get("status") != "open"]
    closed_rows.sort(key=lambda row: str(row.get("exit_at") or ""), reverse=True)
    shown = []
    for row in open_rows + closed_rows[:40]:
        shown.append({key: value for key, value in row.items() if key != "ladder"})
    return {
        "kind": "modeled",
        "label": "Modeled strategy record — not Webull paper fills and not the paper journal",
        "separate_from": ["webull_paper", "signal_journal"],
        "strategies": _summary(rows),
        "rows": shown,
        "backfill": book.get("backfill") or {},
        "omitted_because_already_tracked": [
            "0DTE",
            "Weekly",
            "Lottery",
            "Challenge",
            "RIP",
            "0DTE $1K",
            "Webull paper desks",
            "Kotegawa",
            "Million",
        ],
    }


def observe_snapshot(
    snapshot: dict[str, Any] | None,
    *,
    path: Path | None = None,
    now: datetime | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Record new signals and settle open modeled rows. Never touches an order path."""
    moment = _now(now)
    dest = path or default_path()
    base = root or ROOT
    with _LOCK:
        book = _load(dest)
        if not book.get("backfill"):
            book["backfill"] = backfill_saved(book, base, moment, live=snapshot or {})
        prepared = _prepare(snapshot or {})
        readable = _readable_strategies(prepared)
        seen: set[str] = set()
        _ingest(book["rows"], prepared, moment, "forward", seen, readable)
        for row in book["rows"]:
            if str(row.get("strategy") or "") not in readable:
                continue
            row["on_board"] = str(row.get("id")) in seen
        for row in book["rows"]:
            _settle_row(row, prepared, moment)
        _save(dest, book)
        return view(book)
