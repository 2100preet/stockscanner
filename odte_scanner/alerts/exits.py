"""One Telegram message when a Diamond, Sniper, or Gold Setup paper exit fills.

The customer-facing line never says Sure Winner. A target or stop that is
still working after about two minutes sends the same line once, marked
pending, and a later fill does not send it again. SPX is not a Webull order;
its line uses the modeled exit.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from odte_scanner.time_cst import CT

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SEEN = ROOT / "outputs" / "exit_alert_seen.json"
PENDING_AFTER_SEC = 120

_TIER_LABEL = {
    "diamond": ("💎", "DIAMOND"),
    "sniper": ("🎯", "SNIPER"),
    "afternoon": ("🌅", "AFTERNOON PUTS"),
    "gold": ("⭐", "GOLD SETUP"),
    "challenge": ("🏁", "CHALLENGE"),
    "weekly": ("📈", "SWING · 1 week"),
    "swing": ("📈", "SWING · 1–3M"),
}
_TIER_TARGET = {
    "diamond": 30,
    "sniper": 25,
    "afternoon": 100,
    "gold": 30,
    "challenge": 100,
    "weekly": 100,
    "swing": 80,
}
_TIER_STOP = {
    "diamond": 40,
    "sniper": 40,
    "afternoon": 40,
    "gold": 50,
    "challenge": 50,
    "weekly": 50,
    "swing": 50,
}
_FILLED = {"filled", "partial"}
_WORKING = {"submitted", "partial"}


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _as_ct(value: Any, *, now: datetime | None = None) -> datetime | None:
    parsed = _parse_dt(value)
    if parsed is None:
        return None
    return parsed.astimezone(CT)


def clock_ct(value: Any, *, now: datetime | None = None) -> str:
    """`9:13 CT` in the morning and `1:11 PM CT` after noon."""
    text = str(value or "").strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if match:
        hour = int(match.group(1))
        minute = match.group(2)
    else:
        moment = _as_ct(value, now=now)
        if moment is None and now is not None:
            moment = now.astimezone(CT) if now.tzinfo else now.replace(tzinfo=CT)
        if moment is None:
            return "— CT"
        hour = moment.hour
        minute = f"{moment.minute:02d}"
    suffix = ""
    show = hour
    if hour == 0:
        show = 12
    elif hour == 12:
        suffix = " PM"
    elif hour > 12:
        show = hour - 12
        suffix = " PM"
    return f"{show}:{minute}{suffix} CT"


def _compact_expiry(raw: Any) -> str:
    text = str(raw or "")[:10]
    parts = text.split("-")
    if len(parts) == 3 and all(part.isdigit() for part in parts):
        return f"{int(parts[1])}/{int(parts[2])}"
    return text


def _strike_text(strike: Any, right: str) -> str:
    side = "P" if str(right or "").upper().startswith("P") else "C"
    number = _num(strike)
    if number is None:
        return side
    base = str(int(number)) if float(number).is_integer() else f"{number:g}"
    return f"{base}{side}"


def _money(amount: float) -> str:
    sign = "+" if amount > 0 else ("−" if amount < 0 else "")
    absolute = abs(amount)
    if abs(absolute - round(absolute)) < 0.005:
        body = f"${absolute:,.0f}"
    else:
        body = f"${absolute:,.2f}"
    if amount == 0:
        return "$0"
    return f"{sign}{body}"


def _pct(amount: float) -> str:
    sign = "+" if amount > 0 else ("−" if amount < 0 else "")
    return f"{sign}{abs(amount):.1f}%"


def plain_exit_reason(detail: str, *, tier: str = "") -> str:
    """Target, stop, 10:30 CT flat, trail, or scale-out. Never a product nickname."""
    text = str(detail or "").strip()
    low = text.lower()
    if "scale out" in low or "scale-out" in low or low in {"scale", "scale-out"}:
        return "Scale-out"
    if "trail" in low or low == "be":
        return "Trail"
    if "10:30" in text or "10:30" in low:
        return "10:30 CT flat"
    if "2:45" in text or "14:45" in low:
        return "2:45 PM CT flat"
    if "2:30" in text or "14:30" in low:
        return "2:30 PM CT flat"
    # 15:45 ET is the challenge 0–1 DTE clock. Checked before "stop" so a
    # "time-stop" line is not labeled as the premium stop.
    if "15:45" in low:
        return "15:45 ET flat"
    if low in {"flat", "flatten"}:
        return "10:30 CT flat"
    stop_rule = re.search(r"[≤<=]\s*[−\-]\s*(\d+(?:\.\d+)?)\s*%", text)
    target_rule = re.search(r"≥\s*\+?\s*(\d+(?:\.\d+)?)\s*%", text)
    if "stop" in low or low == "stop":
        pct = float(stop_rule.group(1)) if stop_rule else float(_TIER_STOP.get(tier, 50))
        return f"Stop −{pct:.0f}% hit"
    if "take profit" in low or "target" in low or low == "target":
        pct = float(target_rule.group(1)) if target_rule else float(_TIER_TARGET.get(tier, 30))
        return f"Target +{pct:.0f}% hit"
    return "Exit"


def format_exit_alert(
    *,
    tier: str,
    symbol: str,
    strike: Any,
    right: str,
    expiry: Any,
    contracts: int,
    entry: float,
    entry_at: Any,
    exit_price: float,
    exit_at: Any,
    reason: str,
    tally: str,
    pending: bool = False,
    modeled: bool = False,
) -> str:
    """One line plus the tier's tally. `Sure Winner` is not in this copy."""
    emoji, name = _TIER_LABEL.get(tier, ("⭐", "GOLD SETUP"))
    qty = max(1, int(contracts or 1))
    noun = "contract" if qty == 1 else "contracts"
    pnl_pct = ((exit_price - entry) / entry * 100.0) if entry else 0.0
    pnl_usd = (exit_price - entry) * 100.0 * qty
    contract = _strike_text(strike, right)
    when_in = clock_ct(entry_at)
    when_out = clock_ct(exit_at)
    why = plain_exit_reason(reason, tier=tier)
    if modeled:
        # SPX is never a Webull order. The prices are the board model.
        entry_bit = f"Entry (modeled) @ ${entry:.2f}"
        exit_bit = f"Exit (modeled) @ ${exit_price:.2f}"
    else:
        # The entry on this line is the buy fill. A working exit is still a limit.
        exit_label = f"Limit ${exit_price:.2f} (working)" if pending else f"Filled @ ${exit_price:.2f}"
        entry_bit = f"Entry Filled @ ${entry:.2f}"
        exit_bit = f"Exit {exit_label}"
    line = (
        f"{emoji} {name} EXIT — {str(symbol or '').upper()} {contract} {_compact_expiry(expiry)}"
        f" · {qty} {noun}"
        f" · {entry_bit} @ {when_in} → {exit_bit} @ {when_out}"
        f" · {_pct(pnl_pct)} / {_money(pnl_usd)}"
        f" · {why}"
    )
    if tally:
        line += f" · {tally}"
    return line


def format_challenge_entry_alert(order: Any) -> str:
    """One line when a Challenge paper buy is staged. No account id."""
    symbol = str(getattr(order, "symbol", "") or "").upper()
    right = str(getattr(order, "right", "") or "C")
    expiry = getattr(order, "expiry", "")
    strike = getattr(order, "strike", None)
    try:
        qty = max(1, int(getattr(order, "quantity", None) or 1))
    except (TypeError, ValueError):
        qty = 1
    noun = "contract" if qty == 1 else "contracts"
    status = str(getattr(order, "status", "") or "")
    label = {
        "filled": "Filled",
        "partial": "Partial",
        "submitted": "Limit working",
        "dry_run": "Preview",
        "deferred": "Queued for the open",
    }.get(status, status or "Working")
    price = _num(getattr(order, "fill_price", None)) if status in {"filled", "partial"} else None
    if price is None or price <= 0:
        price = _num(getattr(order, "limit_price", None))
    price_bit = f" @ ${price:.2f}" if price is not None and price > 0 else ""
    return (
        f"🏁 CHALLENGE ENTRY — {symbol} {_strike_text(strike, right)} {_compact_expiry(expiry)}"
        f" · {qty} {noun} · {label}{price_bit} · paper sandbox"
    )


def format_challenge_journal_entry(trade: dict[str, Any]) -> str:
    """One line when the challenge journal books an entry. Not a broker fill."""
    symbol = str(trade.get("symbol") or "").upper()
    right = str(trade.get("right") or "C")
    try:
        qty = max(1, int(trade.get("contracts") or 1))
    except (TypeError, ValueError):
        qty = 1
    noun = "contract" if qty == 1 else "contracts"
    price = _num(trade.get("entry_ask"))
    price_bit = f" @ ${price:.2f}" if price is not None and price > 0 else ""
    return (
        f"🏁 CHALLENGE ENTRY — {symbol} {_strike_text(trade.get('strike'), right)} {_compact_expiry(trade.get('expiry'))}"
        f" · {qty} {noun} · journal{price_bit} · journal book"
    )


def format_challenge_journal_exit(trade: dict[str, Any]) -> str:
    """One line when the challenge journal books an exit. P&L stays on that book."""
    symbol = str(trade.get("symbol") or "").upper()
    right = str(trade.get("right") or "C")
    try:
        qty = max(1, int(trade.get("contracts") or 1))
    except (TypeError, ValueError):
        qty = 1
    noun = "contract" if qty == 1 else "contracts"
    entry = _num(trade.get("entry_ask")) or 0.0
    exit_px = _num(trade.get("exit_bid"))
    if exit_px is None:
        exit_px = _num(trade.get("mark")) or 0.0
    pnl = _num(trade.get("pnl_usd"))
    if pnl is None:
        pnl = (exit_px - entry) * 100.0 * qty
    pct = _num(trade.get("profit_pct"))
    if pct is None and entry:
        pct = (exit_px - entry) / entry * 100.0
    why = plain_exit_reason(str(trade.get("exit_reason") or trade.get("reason") or ""), tier="challenge")
    entry_bit = f"${entry:.2f}" if entry else "—"
    exit_bit = f"${exit_px:.2f}" if exit_px else "—"
    return (
        f"🏁 CHALLENGE EXIT — {symbol} {_strike_text(trade.get('strike'), right)} {_compact_expiry(trade.get('expiry'))}"
        f" · {qty} {noun} · journal"
        f" · Entry {entry_bit} → Exit {exit_bit}"
        f" · {_pct(pct or 0.0)} / {_money(pnl or 0.0)}"
        f" · {why} · journal book"
    )


def format_challenge_status(mode: str, reason: str = "") -> str:
    """One notice when auto-enter pauses or comes back quality-only."""
    key = str(mode or "").strip().lower()
    label = {
        "paused": "🏁 CHALLENGE PAUSED — auto-enter is off",
        "quality_only": "🏁 CHALLENGE RESUMED — quality only",
    }.get(key)
    if not label:
        return ""
    lines = [label]
    why = str(reason or "").strip()
    if why:
        lines.append(why[:180])
    if key == "paused":
        lines.append("Board ENTRY cards stay on the desk until auto-enter resumes.")
    else:
        lines.append("Quality names can enter again. Sniper cards stay on the board only.")
    lines.append("Paper sandbox only · journal book is separate")
    return "\n".join(lines)


def notify_challenge_entry(order: Any) -> str:
    """Send the entry line. No-op when Telegram is not configured."""
    text = format_challenge_entry_alert(order)
    if str(getattr(order, "symbol", "") or "").upper() == "SPX":
        return text
    try:
        from odte_scanner.alerts.telegram import send_telegram_text

        send_telegram_text(text)
    except Exception:  # noqa: BLE001
        logger.info("challenge entry alert failed for %s", getattr(order, "symbol", ""))
    return text


def tally_text(pnls: list[float]) -> str:
    wins = sum(1 for value in pnls if value > 0)
    losses = sum(1 for value in pnls if value < 0)
    net = sum(pnls)
    return f"Today {wins}W/{losses}L · {_money(net)}"


def _tier_of(order: Any, orders: list[Any]) -> str | None:
    meta = getattr(order, "meta", None) or {}
    stamped = str(meta.get("exit_tier") or "").lower()
    if stamped in _TIER_LABEL:
        return stamped
    closes = str(meta.get("closes_order_id") or "")
    contract = str(getattr(order, "contract", "") or "")
    for other in orders:
        if str(getattr(other, "action", "") or "").upper() != "BUY":
            continue
        if closes and str(getattr(other, "id", "") or "") == closes:
            return _tier_of_buy(other)
        if contract and str(getattr(other, "contract", "") or "") == contract:
            found = _tier_of_buy(other)
            if found:
                return found
    return None


def _tier_of_buy(order: Any) -> str | None:
    meta = getattr(order, "meta", None) or {}
    kind = str(meta.get("golden_kind") or "").lower()
    desk = str(getattr(order, "desk", "") or "").lower()
    if kind == "diamond" or desk == "diamond":
        return "diamond"
    if kind == "sniper" or desk == "sniper":
        return "sniper"
    if kind == "afternoon_puts" or desk == "afternoon_puts":
        return "afternoon"
    if kind in {"sure_winner_gold", "sure_winner"} or desk == "sure_winner":
        return "gold"
    if kind == "challenge" or desk == "challenge":
        return "challenge"
    if kind == "weekly" or desk == "weekly":
        return "weekly"
    if kind == "swing" or desk == "swing":
        return "swing"
    return None


def _is_target_or_stop(detail: str) -> bool:
    low = str(detail or "").lower()
    if any(token in low for token in ("scale", "trail", "flatten", "10:30", "2:30", "time-stop", "time stop")):
        return False
    return "stop" in low or "take profit" in low or "target" in low


def _matching_buy(order: Any, orders: list[Any]) -> Any | None:
    """The buy this sell closes. Prefer a fill over a cancelled reprice."""
    meta = getattr(order, "meta", None) or {}
    closes = str(meta.get("closes_order_id") or "")
    contract = str(getattr(order, "contract", "") or "")
    same: list[Any] = []
    for other in orders:
        if str(getattr(other, "action", "") or "").upper() != "BUY":
            continue
        if closes and str(getattr(other, "id", "") or "") == closes:
            return other
        if contract and str(getattr(other, "contract", "") or "") == contract:
            same.append(other)
    filled = [
        other
        for other in same
        if str(getattr(other, "status", "") or "") in _FILLED and _num(getattr(other, "fill_price", None)) not in (None, 0)
    ]
    if filled:
        return filled[-1]
    return same[-1] if same else None


def _event_from_order(order: Any, orders: list[Any], now: datetime) -> dict[str, Any] | None:
    if str(getattr(order, "action", "") or "").upper() != "SELL":
        return None
    desk = str(getattr(order, "desk", "") or "")
    if desk not in {"golden_exit", "diamond", "sniper", "sure_winner", "challenge", "weekly", "swing"}:
        return None
    buy = _matching_buy(order, orders)
    tier = _tier_of(order, orders)
    if tier is None and buy is not None:
        tier = _tier_of_buy(buy)
    if tier is None:
        return None
    status = str(getattr(order, "status", "") or "")
    meta = getattr(order, "meta", None) or {}
    entry = _num(meta.get("entry_price"))
    if (entry is None or entry <= 0) and buy is not None:
        entry = _num(getattr(buy, "fill_price", None))
    if entry is None or entry <= 0:
        return None
    filled = status in _FILLED and _num(getattr(order, "fill_price", None)) not in (None, 0)
    pending = False
    if filled:
        exit_px = float(getattr(order, "fill_price"))
        exit_at = getattr(order, "updated_at", None) or now
    elif status in _WORKING and _is_target_or_stop(str(getattr(order, "reason", "") or "")):
        clock = _parse_dt(meta.get("exit_clock") or getattr(order, "created_at", None))
        if clock is None:
            return None
        age = (now.astimezone(timezone.utc) - clock.astimezone(timezone.utc)).total_seconds()
        if age < PENDING_AFTER_SEC:
            return None
        exit_px = _num(getattr(order, "limit_price", None))
        if exit_px is None or exit_px <= 0:
            return None
        exit_at = now
        pending = True
    else:
        return None
    try:
        qty = int(float(meta.get("filled_qty") or getattr(order, "quantity", None) or 1))
    except (TypeError, ValueError):
        qty = 1
    qty = max(1, qty)
    if not meta.get("entry_at") and buy is not None:
        meta = dict(meta)
        meta["entry_at"] = getattr(buy, "updated_at", None) or getattr(buy, "created_at", None) or ""
    return {
        "order_id": str(getattr(order, "id", "") or ""),
        "tier": tier,
        "symbol": getattr(order, "symbol", ""),
        "contract": getattr(order, "contract", None),
        "strike": getattr(order, "strike", None),
        "right": getattr(order, "right", "") or "C",
        "expiry": getattr(order, "expiry", ""),
        "contracts": qty,
        "entry": entry,
        "entry_at": meta.get("entry_at") or "",
        "exit": exit_px,
        "exit_at": exit_at,
        "reason": str(getattr(order, "reason", "") or ""),
        "pending": pending,
        "pnl": (exit_px - entry) * 100.0 * qty,
    }


def _event_from_spx(row: dict[str, Any], *, tier: str) -> dict[str, Any] | None:
    if str(row.get("symbol") or "").upper() != "SPX":
        return None
    name = str(row.get("tier") or tier or "").lower()
    if name not in _TIER_LABEL:
        return None
    entry = _num(row.get("ask"))
    if entry is None or entry <= 0:
        entry = _num(row.get("premium"))
    pct = _num(row.get("option_pct"))
    if entry is None or entry <= 0 or pct is None:
        return None
    exit_px = entry * (1.0 + pct / 100.0)
    if exit_px <= 0:
        return None
    qty = 1
    day = str(row.get("day") or "")
    entry_at = str(row.get("at_ct") or "")
    exit_at = str(row.get("exit_at_ct") or entry_at)
    return {
        "order_id": str(row.get("order_id") or f"spx-{name}-{day}"),
        "tier": name,
        "symbol": "SPX",
        "strike": row.get("strike"),
        "right": row.get("right") or "C",
        "expiry": row.get("expiry") or day,
        "contracts": qty,
        "entry": entry,
        "entry_at": entry_at,
        "exit": exit_px,
        "exit_at": exit_at,
        "reason": str(row.get("reason") or ""),
        "pending": False,
        "modeled": True,
        "pnl": (exit_px - entry) * 100.0 * qty,
        "day": day,
    }


_SESSION_GATED_TIERS = frozenset({"sniper", "diamond", "afternoon"})


def _store_symbols(path: Path, day: str) -> set[str]:
    from odte_scanner.signals.slot_lock import frozen_session_symbols

    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    if not isinstance(blob, dict):
        return set()
    return set(frozen_session_symbols(blob, day))


def locked_symbols_by_tier(
    day: str,
    *,
    diamond_store: str | Path | None = None,
    sniper_store: str | Path | None = None,
    afternoon_store: str | Path | None = None,
) -> dict[str, set[str]]:
    """Names persisted on each desk's day book during the entry window."""
    from odte_scanner.signals.afternoon_puts_board import DEFAULT_STORE as AFTERNOON_STORE
    from odte_scanner.signals.diamond_board import DEFAULT_STORE as DIAMOND_STORE
    from odte_scanner.signals.sniper_board import DEFAULT_STORE as SNIPER_STORE

    return {
        "diamond": _store_symbols(Path(diamond_store) if diamond_store else DIAMOND_STORE, day),
        "sniper": _store_symbols(Path(sniper_store) if sniper_store else SNIPER_STORE, day),
        "afternoon": _store_symbols(Path(afternoon_store) if afternoon_store else AFTERNOON_STORE, day),
    }


def _event_allowed(
    event: dict[str, Any],
    *,
    now: datetime,
    locked_by_tier: dict[str, set[str]] | None,
) -> bool:
    """Sniper and modeled SPX exits need a same-day lock and cash-session hours."""
    from odte_scanner.market.sessions import exit_alert_session_open

    tier = str(event.get("tier") or "")
    modeled = bool(event.get("modeled"))
    gated = modeled or tier in _SESSION_GATED_TIERS
    if gated and not exit_alert_session_open(now):
        return False
    if locked_by_tier is None:
        return True
    if not (modeled or tier == "sniper"):
        return True
    allowed = locked_by_tier.get(tier) or set()
    symbol = str(event.get("symbol") or "").upper()
    return bool(symbol) and symbol in allowed


def _day_of(event: dict[str, Any], now: datetime) -> str:
    stamped = str(event.get("day") or "")
    if len(stamped) >= 10 and stamped[4:5] == "-":
        return stamped[:10]
    moment = _as_ct(event.get("exit_at"), now=now)
    if moment is None:
        moment = now.astimezone(CT) if now.tzinfo else now.replace(tzinfo=CT)
    return moment.date().isoformat()


def collect_exit_alerts(
    orders: list[Any] | None,
    *,
    now: datetime,
    seen: set[str],
    spx_exits: list[dict[str, Any]] | None = None,
    locked_by_tier: dict[str, set[str]] | None = None,
) -> list[dict[str, Any]]:
    """Alerts still owed. A seen order id is skipped, including a pending one that later fills."""
    moment = now if now.tzinfo else now.replace(tzinfo=CT)
    events: list[dict[str, Any]] = []
    for order in orders or []:
        event = _event_from_order(order, list(orders or []), moment)
        if event and event.get("order_id"):
            events.append(event)
    for row in spx_exits or []:
        if not isinstance(row, dict):
            continue
        event = _event_from_spx(row, tier=str(row.get("tier") or ""))
        if event and event.get("order_id"):
            events.append(event)
    today = moment.astimezone(CT).date().isoformat()
    out: list[dict[str, Any]] = []
    claimed: set[str] = set()
    for event in events:
        order_id = str(event["order_id"])
        if not order_id or order_id in seen or order_id in claimed:
            continue
        if not _event_allowed(event, now=moment, locked_by_tier=locked_by_tier):
            continue
        claimed.add(order_id)
        day = _day_of(event, moment)
        pnls = [
            float(other["pnl"])
            for other in events
            if other["tier"] == event["tier"] and _day_of(other, moment) == day and not other["pending"]
        ]
        if event["pending"] and day == today:
            pnls.append(float(event["pnl"]))
        tally = tally_text(pnls)
        message = format_exit_alert(
            tier=event["tier"],
            symbol=event["symbol"],
            strike=event["strike"],
            right=event["right"],
            expiry=event["expiry"],
            contracts=int(event["contracts"]),
            entry=float(event["entry"]),
            entry_at=event["entry_at"],
            exit_price=float(event["exit"]),
            exit_at=event["exit_at"],
            reason=event["reason"],
            tally=tally,
            pending=bool(event["pending"]),
            modeled=bool(event.get("modeled")),
        )
        out.append(
            {
                "order_id": order_id,
                "tier": event["tier"],
                "symbol": event.get("symbol"),
                "contract": event.get("contract"),
                "message": message,
                "pending": event["pending"],
                "pnl": event["pnl"],
            }
        )
    return out


def format_reject_alert(
    *,
    tier: str,
    symbol: str,
    strike: Any,
    right: str,
    expiry: Any,
    limit: float | None,
    reason: str | None,
    next_step: str | None,
    at: Any,
) -> str:
    """Exit-failure line. The limit is labeled Limit; Sure Winner is not in this copy."""
    _emoji, name = _TIER_LABEL.get(tier, ("⭐", "GOLD SETUP"))
    contract = _strike_text(strike, right)
    price = f"Limit ${float(limit):.2f}" if limit is not None and limit > 0 else "Limit —"
    line = (
        f"⚠️ {name} EXIT REJECTED — {str(symbol or '').upper()} {contract} {_compact_expiry(expiry)}"
        f" · {price} @ {clock_ct(at)}"
        f" · Webull: {reason or 'rejected'}"
    )
    if next_step:
        line += f" · next: {next_step}"
    return line + " · paper"


def _reject_clock(order: Any) -> Any:
    """When this sell belongs on the tape.

    ``exit_clock`` is the trader clock passed into sync. ``created_at`` is wall
    time, so a weekend or pre-dawn UTC run stamps Sunday while the session
    clock has already rolled to the next weekday. The day filter has to follow
    the trader clock, the same way a reject is counted against its lot.
    """
    meta = getattr(order, "meta", None) or {}
    clock = meta.get("exit_clock")
    if _parse_dt(clock) is not None:
        return clock
    return getattr(order, "created_at", None)


def collect_reject_alerts(orders: list[Any] | None, *, now: datetime, seen: set[str]) -> list[dict[str, Any]]:
    """One exit-failure line per contract, reject kind, and day."""
    moment = now if now.tzinfo else now.replace(tzinfo=CT)
    today = moment.astimezone(CT).date().isoformat()
    out: list[dict[str, Any]] = []
    for order in orders or []:
        if str(getattr(order, "action", "") or "").upper() != "SELL":
            continue
        if str(getattr(order, "status", "") or "") != "rejected":
            continue
        meta = getattr(order, "meta", None) or {}
        if not meta.get("reject_code") and not meta.get("reject_reason"):
            continue  # rows from before reasons were stored
        stamp = _reject_clock(order)
        created = _as_ct(stamp, now=moment)
        if created is None or created.date().isoformat() != today:
            continue
        tier = _tier_of(order, list(orders or []))
        if tier is None:
            continue
        kind = str(meta.get("reject_kind") or "other")
        key = f"rej:{getattr(order, 'contract', '')}:{kind}:{today}"
        if key in seen or any(item["order_id"] == key for item in out):
            continue
        out.append(
            {
                "order_id": key,
                "tier": tier,
                "symbol": getattr(order, "symbol", ""),
                "contract": getattr(order, "contract", None),
                "pending": False,
                "pnl": 0.0,
                "message": format_reject_alert(
                    tier=tier,
                    symbol=getattr(order, "symbol", ""),
                    strike=getattr(order, "strike", None),
                    right=getattr(order, "right", "") or "C",
                    expiry=getattr(order, "expiry", ""),
                    limit=_num(getattr(order, "limit_price", None)),
                    reason=meta.get("reject_reason") or meta.get("reject_code"),
                    next_step=meta.get("next_step"),
                    at=stamp,
                ),
            }
        )
    return out


def _load_seen(path: Path) -> set[str]:
    if not path.exists():
        return set()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    if isinstance(raw, dict):
        raw = raw.get("ids") or raw.get("keys") or []
    if not isinstance(raw, list):
        return set()
    return {str(item) for item in raw}


def _save_seen(path: Path, ids: set[str]) -> None:
    from odte_scanner.json_util import atomic_write_text

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"ids": sorted(ids)}, indent=2)
    atomic_write_text(path, payload)


def dispatch_exit_alerts(
    orders: list[Any] | None = None,
    *,
    now: datetime | None = None,
    seen_path: str | Path | None = None,
    diamond: dict[str, Any] | None = None,
    sniper: dict[str, Any] | None = None,
    afternoon: dict[str, Any] | None = None,
    send: Callable[[str], dict[str, Any]] | None = None,
    diamond_store: str | Path | None = None,
    sniper_store: str | Path | None = None,
    afternoon_store: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Send at most one Telegram line per order id. Returns the lines that went out."""
    moment = now or datetime.now(CT)
    path = Path(seen_path) if seen_path else DEFAULT_SEEN
    seen = _load_seen(path)
    spx: list[dict[str, Any]] = []
    for board, tier in ((diamond, "diamond"), (sniper, "sniper"), (afternoon, "afternoon")):
        if not isinstance(board, dict):
            continue
        for row in board.get("spx_exits") or []:
            if isinstance(row, dict):
                item = dict(row)
                item.setdefault("tier", tier)
                spx.append(item)
    day = (moment if moment.tzinfo else moment.replace(tzinfo=CT)).astimezone(CT).date().isoformat()
    locked = locked_symbols_by_tier(
        day,
        diamond_store=diamond_store,
        sniper_store=sniper_store,
        afternoon_store=afternoon_store,
    )
    pending = collect_exit_alerts(
        orders,
        now=moment,
        seen=seen,
        spx_exits=spx,
        locked_by_tier=locked,
    )
    try:
        pending.extend(collect_reject_alerts(orders, now=moment, seen=seen))
    except Exception as exc:  # noqa: BLE001
        logger.warning("exit reject alerts skipped: %s", exc)
    if not pending:
        return []
    sender = send
    if sender is None:
        from odte_scanner.alerts.telegram import configured, send_telegram_text

        if not configured().get("ok"):
            return []
        sender = send_telegram_text
    sent: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []
    changed = False
    for alert in pending:
        if alert["order_id"] in seen:
            continue
        try:
            result = sender(alert["message"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("exit alert failed for %s: %s", alert["order_id"], exc)
            result = {"ok": False, "error": str(exc)[:200]}
        ok = isinstance(result, dict) and bool(result.get("ok"))
        attempts.append(
            {
                "time": datetime.now(timezone.utc).isoformat(),
                "symbol": alert.get("symbol"),
                "contract": alert.get("contract"),
                "kind": "EXIT",
                "side": "SELL",
                "ok": ok,
                "error": None if ok else str((result or {}).get("error") or "send failed")[:200],
            }
        )
        if not ok:
            continue
        seen.add(alert["order_id"])
        changed = True
        sent.append(alert)
    if changed:
        _save_seen(path, seen)
    if attempts:
        try:
            from odte_scanner.alert_pulse import append_alert_log

            append_alert_log(attempts)
        except Exception as exc:  # noqa: BLE001
            logger.warning("exit alert log failed: %s", exc)
    return sent
