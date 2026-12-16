"""Route Signal Desk recommendations to Webull by trade type.

Default (golden_only):
  sure_winner → Sure Winner cards the desk renders gold (MAX and HIGH)

Gold cards are entries. Exits come from open sandbox longs and the Sure
Winner block in config: 0–1 DTE sells the whole lot at +30%, 2+ DTE sells
half at +30% when quantity allows, and the remaining lot trails once the
peak is +30% (back to entry, or half the peak gain, whichever comes first).
Same-day stops at −40% and flattens at 2:30 PM CT. 2+ DTE keeps −50% and is
not flattened by the clock. A rejected or still-working sell is unfinished.
The signal card does not have to stay gold, and the sell does not have to
match an open golden order. Sells are sell-to-close of a live long.

Other desks stay on the board and are not staged. SOLID sure winners and
unusual-flow prints (including Flow-desk Golden) are included in that exclusion.

When golden_only is false, the older desk router is unchanged:
  lottery  → 0DTE/1DTE BUY_NOW / SELL_NOW calls
  odte     → 0DTE action-board calls
  weekly   → 1-week action-board calls
  swing    → swing, monthly, and leap action-board calls
  challenge→ ENTRY / EXIT calls or puts ($1k→$1M sleeve)
  and the 100% hist-win gate applies. That gate is a historical filter,
  not a guarantee. Golden-only routing does not also require 100% hist-win,
  because Golden flow prints have no hist sample.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from odte_scanner.signals.exit_rules import (
    DEFAULT_EXIT_RULES,
    DEFAULT_GOLD_EXIT,
    GoldExitSpec,
    ScaleOut,
    gold_exit_plan_text,
    plan_gold_exit,
    plan_premium_exit,
)
from odte_scanner.signals.hold_rules import (
    BEFORE_OPEN_REASON,
    OPTION_SESSION_OPEN_ET_HOUR,
    et_session_hour,
    contract_expired,
    entry_block_reason,
    expiry_is_today,
    option_session_open,
    past_gold_flatten,
    past_odte_flatten,
    trading_dte,
)
from odte_scanner.trading.chase import CHASE_SLIPPAGE, chase_action, repair_signal_ask, reprice_limit
from odte_scanner.trading.ticks import initial_buy_limit, normalize_option_limit
from odte_scanner.trading.alerts_only import alerts_only_desks
from odte_scanner.trading.golden import golden_signal_kind
from odte_scanner.trading.webull import WebullBroker, WebullOrderIntent, parse_occ_contract, reject_kind
from odte_scanner.trading.afternoon_lots import is_afternoon_lot, is_flat_reject, ledger_open_qty, quote_mark

logger = logging.getLogger(__name__)

# The focus scan and the Sniper/Diamond hot path both write this ledger.
_SYNC_LOCK = threading.Lock()

_HOT_KINDS = frozenset({"sniper", "diamond", "afternoon_puts"})
_SIGNAL_RE = re.compile(r"signal (\d{1,2}):(\d{2}) CT")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        out = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return out if out.tzinfo else out.replace(tzinfo=timezone.utc)


def _follows_open(order: WebullOrderIntent, since: str) -> bool:
    """True when ``order`` is not from before the lot opened at ``since``.

    ``since`` is the opening buy's created_at. A sell's exit_clock is the
    trader clock; created_at is wall time. Those strings do not sort together:
    a UTC stamp before 10:00 sorts before ``T10:01-05:00`` even when the exit
    ran later that session, so the reject walk never reaches Limit $0.01.
    """
    if not since:
        return True
    opened = _parse_iso(since)
    stamp = _parse_iso((order.meta or {}).get("exit_clock")) or _parse_iso(order.created_at)
    if opened is None or stamp is None:
        return str(order.created_at or "") >= since
    return stamp >= opened


def _hot_kind(order: WebullOrderIntent) -> str | None:
    kind = str((order.meta or {}).get("golden_kind") or "")
    if kind in _HOT_KINDS:
        return kind
    desk = str(order.desk or "")
    return desk if desk in _HOT_KINDS else None


def _f(v: Any) -> float | None:
    try:
        if v is None or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _i(v: Any) -> int | None:
    try:
        if v is None or v == "":
            return None
        return int(v)
    except (TypeError, ValueError):
        return None


def paper_risk_kwargs(live: dict | None, risk: dict | None = None) -> dict[str, Any]:
    """Size kwargs for the paper books. Missing risk leaves the 1-lot default."""
    live = live or {}
    raw = live.get("max_risk_per_trade_usd")
    if raw is None and isinstance(risk, dict):
        raw = risk.get("max_risk_per_trade_usd")
    sw = _i(live.get("sure_winner_max_contracts"))
    ch = _i(live.get("challenge_max_contracts"))
    return {
        "max_risk_per_trade_usd": _f(raw),
        "sure_winner_max_contracts": 3 if sw is None else max(1, sw),
        # Challenge stays at 1–2 contracts even if config asks for more.
        "challenge_max_contracts": 2 if ch is None else max(1, min(2, ch)),
        "alerts_only_desks": sorted(alerts_only_desks(live)),
    }


def clears_perfect_hist_win(
    row: dict[str, Any],
    *,
    min_pct: float = 100.0,
    min_samples: int = 3,
) -> tuple[bool, str]:
    """Return (ok, reason) for the 100% hist-win live gate."""
    win = _f(
        row.get("hist_win_pct")
        if row.get("hist_win_pct") is not None
        else row.get("win_pct")
    )
    n = _i(
        row.get("hist_samples")
        if row.get("hist_samples") is not None
        else row.get("win_samples")
        if row.get("win_samples") is not None
        else row.get("hist_win_samples")
    ) or 0
    if win is None:
        return False, "no hist-win sample (new/IPO names like SPCX fail this gate)"
    if n < min_samples:
        return False, f"hist n={n} < {min_samples}"
    if float(win) + 1e-9 < float(min_pct):
        return False, f"hist win {win:.0f}% < {min_pct:.0f}% perfect gate"
    return True, f"hist win {win:.0f}% n={n}"


def _row_has_option_fields(row: dict[str, Any], *price_keys: str) -> tuple[bool, str]:
    """Field check used before staging so incomplete golden prints are not ledger spam."""
    if not str(row.get("symbol") or "").strip():
        return False, "symbol required"
    if _f(row.get("strike")) is None:
        return False, "strike required"
    expiry = str(row.get("expiry") or "").strip()
    if len(expiry) < 10 or expiry[4:5] != "-" or expiry[7:8] != "-":
        return False, "expiry must be YYYY-MM-DD"
    price = None
    for key in price_keys:
        price = _f(row.get(key))
        if price is not None and price > 0:
            break
    if price is None or price <= 0:
        return False, "limit price required (Webull options do not accept MARKET)"
    return True, ""


# A sell limit at one cent is marketable: the exchange fills at the bid if the
# bid is higher. Webull options reject MARKET, so this is the flatten when the
# desk has no live bid (or only the entry price echoed back).
FLATTEN_LIMIT = 0.01
# How long a gold stop rests at the stop price while the bid is below it.
HARD_STOP_REST_SEC = 15 * 60
# Webull takes option orders 9:30-16:00 ET. From 15:50 ET a stop that has the
# bid under it sells at the bid instead of resting into the close (Nov 17 MRK:
# stop at 15:52 ET rested past 16:00 and the lot was held overnight).
CLOSE_ESCALATE_ET_HOUR = 15 + 50 / 60
CORE_CLOSE_ET_HOUR = 16.0


def _is_clock_flatten(row: dict[str, Any]) -> bool:
    text = " ".join(
        str(row.get(key) or "")
        for key in ("detail", "headline", "reason", "exit_reason", "exit_plan")
    ).lower()
    return any(token in text for token in ("15:45", "2:30", "10:30", "time-stop", "time stop", "flatten"))


_TP_PLAN_RE = re.compile(
    r"(?:tp|take[\s-]*profit|target)\s*[+:]?\s*\+?\s*(\d+(?:\.\d+)?)\s*%",
    re.IGNORECASE,
)
# `(+60% premium)` and `(+60%)` both count. The gold book does not use this
# parse — its numbers come from the Sure Winner config block.
_PLUS_PLAN_RE = re.compile(
    r"\(\s*\+\s*(\d+(?:\.\d+)?)\s*%(?:\s*premium)?\s*\)",
    re.IGNORECASE,
)
_PREMIUM_PLAN_RE = re.compile(
    r"\+\s*(\d+(?:\.\d+)?)\s*%\s*premium",
    re.IGNORECASE,
)
_SL_PLAN_RE = re.compile(
    r"(?:sl|stop(?:[\s-]*loss)?)\s*[−\-–:]?\s*(\d+(?:\.\d+)?)\s*%",
    re.IGNORECASE,
)


def _pcts_from_exit_plan(text: str | None) -> tuple[float, float] | None:
    """Read TP and SL percents out of an exit-plan string.

    RIP tickets say ``TP +50% / SL −50%`` (or ``premium ≥$x (+50%) … stop −50%``).
    Both numbers have to be present. A plan with only a target does not drop
    the desk stop.
    """
    raw = str(text or "")
    if not raw.strip():
        return None
    tp_match = _TP_PLAN_RE.search(raw) or _PLUS_PLAN_RE.search(raw) or _PREMIUM_PLAN_RE.search(raw)
    sl_match = _SL_PLAN_RE.search(raw)
    if tp_match is None or sl_match is None:
        return None
    return float(tp_match.group(1)), abs(float(sl_match.group(1)))


def _exit_limit(row: dict[str, Any], opened: WebullOrderIntent | None) -> tuple[float | None, str]:
    """Price a golden exit. Clock flattens still leave when the bid is missing or stale."""
    from odte_scanner.trading.journal import _parse_live_exit_from_reason

    parsed = _parse_live_exit_from_reason(
        " ".join(str(row.get(key) or "") for key in ("detail", "reason", "headline"))
    )
    if parsed is not None and parsed > 0:
        return parsed, "live_reason"
    entry = None
    if opened is not None:
        entry = _f(opened.fill_price)
        if entry is None or entry <= 0:
            entry = _f(opened.limit_price)
    clock = _is_clock_flatten(row)
    for key in ("bid", "mark", "mid", "ask"):
        price = _f(row.get(key))
        if price is None or price <= 0:
            continue
        if clock and entry is not None and abs(price - entry) <= 1e-6:
            return FLATTEN_LIMIT, "flatten_floor"
        return price, key
    if clock:
        return FLATTEN_LIMIT, "flatten_floor"
    return None, "limit price required (Webull options do not accept MARKET)"


def _option_order_ready(intent: WebullOrderIntent) -> tuple[bool, str]:
    """Reject rows that cannot become a Webull single-leg option order."""
    from odte_scanner.trading.webull import build_option_place_order

    try:
        build_option_place_order(intent)
    except ValueError as exc:
        return False, str(exc)
    return True, ""


def _golden_rows(
    sure_winners: dict[str, Any] | None,
    option_flow: dict[str, Any] | list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Sure Winner cards only. Unusual-flow prints stay on the board."""
    del option_flow  # kept so older callers can still pass the tape
    rows: list[dict[str, Any]] = []
    if isinstance(sure_winners, dict):
        rows.extend([r for r in (sure_winners.get("winners") or []) if isinstance(r, dict)])
        rows.extend([r for r in (sure_winners.get("buy_now") or []) if isinstance(r, dict)])
    return rows


def _flow_rows(option_flow: dict[str, Any] | list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if isinstance(option_flow, dict):
        prints = option_flow.get("prints")
        if not prints:
            prints = list(option_flow.get("golden") or []) + list(option_flow.get("unusual") or [])
        return [r for r in (prints or []) if isinstance(r, dict)]
    if isinstance(option_flow, list):
        return [r for r in option_flow if isinstance(r, dict)]
    return []


def _with_occ(row: dict[str, Any]) -> dict[str, Any]:
    """Copy a signal and let its OCC symbol override a drifted right or expiry.

    A contract for a different strike keeps that strike. The previous bid and
    ask belonged to the signal strike, so they are dropped instead of riding
    along onto the traded contract.
    """
    ident = parse_occ_contract(row.get("contract"))
    if not ident:
        return row
    merged = dict(row)
    old_strike = _f(row.get("strike"))
    new_strike = _f(ident.get("strike"))
    merged.update(ident)
    if old_strike is not None and new_strike is not None and abs(old_strike - new_strike) > 0.02:
        merged["signal_strike"] = row.get("signal_strike", old_strike)
        merged["signal_ask"] = row.get("signal_ask", row.get("ask"))
        merged["bid"] = None
        merged["ask"] = None
        merged["mid"] = None
        merged["mark"] = None
    return merged


_HISTORY_LOCK = threading.Lock()
_HISTORY_LAST: dict[str, float] = {}
HISTORY_EVERY_SEC = 60.0


EXPIRY_EVERY_SEC = 300.0
_EXPIRY_LAST: dict[str, float] = {}


def _maybe_close_expired(broker: Any, now: datetime | None, force: bool = False) -> dict[str, Any] | None:
    """Close expired lots at intrinsic value, at most every 5 minutes per ledger.

    The first pass in a process is the backfill: every expired lot still long
    in the ledger gets its close-out row.
    """
    import time as _time

    from odte_scanner.trading import expiry as expiry_mod

    if not expiry_mod.enabled():
        return None
    key = str(getattr(broker, "path", "") or id(broker))
    clock = _time.monotonic()
    with _HISTORY_LOCK:
        last = _EXPIRY_LAST.get(key)
        if not force and last is not None and clock - last < EXPIRY_EVERY_SEC:
            return None
        _EXPIRY_LAST[key] = clock
    return expiry_mod.close_expired(broker, now)


def board_option_desk(bucket: str) -> str:
    """Desk name for an action-board contract. 0DTE stays odte. Monthly is swing."""
    text = str(bucket or "").lower()
    if "week" in text:
        return "weekly"
    if any(token in text for token in ("swing", "month", "leap")):
        return "swing"
    return "odte"


def _maybe_import_history(broker: WebullBroker, now: datetime | None, *, force: bool = False, days: int = 1) -> dict[str, Any] | None:
    """Pull Webull order history for the current ET session, once a minute."""
    import time as _time
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    if not broker._live():
        return None
    import os as _os

    if str(_os.environ.get("WEBULL_HISTORY_RECONCILE", "1")).strip().lower() in {"0", "false", "off", "no"}:
        return None
    key = str(broker.path)
    with _HISTORY_LOCK:
        last = _HISTORY_LAST.get(key)
        if last is None:
            # First pass after a deploy backfills the last week (Webull's
            # history window), so rows lost before this fix come back.
            days = max(days, 7)
        mono = _time.monotonic()
        if not force and last is not None and mono - last < HISTORY_EVERY_SEC:
            return None
        _HISTORY_LAST[key] = mono
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    et = moment.astimezone(ZoneInfo("America/New_York")).date()
    start = (et - timedelta(days=max(0, days - 1))).isoformat()
    end = (et + timedelta(days=1)).isoformat()
    rows = broker.order_history(start, end)
    if rows is None:
        return {"ok": False}
    summary = broker.import_history(rows)
    summary["ok"] = True
    if summary.get("added") or summary.get("updated"):
        logger.warning("webull history reconcile %s", summary)
    return summary


class AutoTrader:
    def __init__(
        self,
        broker: WebullBroker,
        *,
        require_perfect_hist: bool = True,
        min_hist_win_pct: float = 100.0,
        min_hist_win_samples: int = 3,
        desks: dict[str, bool] | None = None,
        max_contracts: int = 1,
        max_orders_per_sync: int = 3,
        max_golden_buys_per_sync: int = 2,
        golden_only: bool = True,
        close_legacy_positions: bool = False,
        second_desk: str = "challenge",
        exit_rules: dict | None = None,
        max_risk_per_trade_usd: float | None = None,
        sure_winner_max_contracts: int = 3,
        challenge_max_contracts: int = 2,
        edge_gate: bool = False,
        edge_route: set[str] | None = None,
        challenge_paper: bool = False,
        alerts_only_desks: Iterable[str] | None = None,
        lock: threading.Lock | None = None,
    ):
        self.broker = broker
        # Paper traders share the module lock because they share the paper ledger.
        # The Sniper LIVE trader passes its own lock so it cannot block paper.
        self._sync_lock = lock if lock is not None else _SYNC_LOCK
        self.require_perfect_hist = bool(require_perfect_hist)
        self.min_hist_win_pct = float(min_hist_win_pct)
        self.min_hist_win_samples = int(min_hist_win_samples)
        self.golden_only = bool(golden_only)
        # Off by default. Golden-flow positions opened before the gold-card
        # rule are not sold or flattened unless this is explicitly on.
        self.close_legacy_positions = bool(close_legacy_positions)
        # Second sandbox account. Gold stays on WEBULL_ACCOUNT_ID. This desk
        # goes to WEBULL_ACCOUNT_ID_2 and is not sent when that id is missing.
        self.second_desk = str(second_desk or "").strip().lower()
        self.exit_rules = exit_rules
        self._now: datetime | None = None
        self._position_accounts: set[str] = set()
        self._positions_by_contract: dict[str, dict[str, Any]] | None = None
        merged = {
            "lottery": True,
            "odte": True,
            "weekly": True,
            "swing": True,
            "challenge": True,
            "sure_winner": True,
            "golden_flow": True,
            "diamond": True,
            "sniper": True,
            "afternoon_puts": True,
            "lunch_credit": True,
        }
        if desks:
            merged.update(desks)
        self.desks = merged
        self.max_contracts = max(1, int(max_contracts))
        # None keeps every desk on max_contracts. A cap raises Sure Winner and
        # Challenge only, and only as far as the premium still fits.
        self.max_risk_per_trade_usd = (
            None if max_risk_per_trade_usd is None else float(max_risk_per_trade_usd)
        )
        self.sure_winner_max_contracts = max(1, int(sure_winner_max_contracts))
        self.challenge_max_contracts = max(1, min(2, int(challenge_max_contracts)))
        # Off unless the owner sets live_trading.challenge_paper or CHALLENGE_PAPER=1.
        # Exits of a challenge lot already on the book still run.
        self.challenge_paper = bool(challenge_paper)
        # Desks whose signal alert still goes out but whose paper BUY is never sent.
        # Exits of a lot already on the book still run. Sniper LIVE passes none.
        self.alerts_only_desks = frozenset(str(d) for d in (alerts_only_desks or ()))
        self.max_orders_per_sync = max(1, int(max_orders_per_sync))
        # Separate from the HTTP budget so sells/cancels still run when buys are capped.
        self.max_golden_buys_per_sync = max(0, int(max_golden_buys_per_sync))
        self.filtered: list[dict[str, Any]] = []
        self.last_reconcile: dict[str, Any] = {}
        from odte_scanner.trading.risk_controls import load_risk_controls

        self.risk_controls = load_risk_controls()
        self._closed_contracts: set[str] = set()
        # The edge table is information. Sandbox paper buys stay on so a
        # round trip can be recorded. A non-paper broker, if one is ever
        # constructed, still refuses a new buy when the route is empty.
        # Resting orders are not cancelled for the gate.
        self.edge_gate = bool(edge_gate)
        if edge_route is not None:
            self.edge_route = {str(name) for name in edge_route}
        elif self.edge_gate and not getattr(broker, "paper", True):
            from odte_scanner.edge.view import option_route

            self.edge_route = option_route()
        else:
            self.edge_route = set()

    def _reconcile_broker(self, now: datetime | None) -> dict[str, Any]:
        """Start of every pass: reload the shared ledger, recover stuck staged
        rows, and (at most once a minute) pull Webull's order history so lost
        or stale rows match the paper account."""
        out: dict[str, Any] = {}
        try:
            self.broker.reload()
        except Exception as exc:  # noqa: BLE001
            logger.warning("ledger reload failed: %s", exc)
        try:
            out["staged"] = self.broker.reconcile_staged(now)
        except Exception as exc:  # noqa: BLE001
            logger.warning("staged reconcile failed: %s", exc)
        try:
            out["history"] = _maybe_import_history(self.broker, now)
        except Exception as exc:  # noqa: BLE001
            logger.warning("webull history import failed: %s", exc)
        try:
            out["expiry"] = _maybe_close_expired(self.broker, now)
        except Exception as exc:  # noqa: BLE001
            logger.warning("expiry close-out failed: %s", exc)
        self.last_reconcile = out
        return out

    def _edge_allows_buy(self, desk: str) -> bool:
        if getattr(self.broker, "paper", True) or not self.edge_gate:
            return True
        from odte_scanner.edge.gate import source_for_webull

        return source_for_webull(desk) in self.edge_route

    @staticmethod
    def _is_position_buy(order: WebullOrderIntent) -> bool:
        """A buy we can sell: a fill, a partial, or a simulated dry-run/staged row.

        A live SUBMITTED limit with no fill is not a position.
        """
        if order.action != "BUY":
            return False
        if str((order.meta or {}).get("position_intent") or "").upper() == "BUY_TO_CLOSE":
            return False  # closes a short (lunch credit leg); not a long to sell
        # A "staged" row was saved before the HTTP call. It is not a position
        # until Webull confirms it — flattening one is how the unsent IWM 279C
        # drew "close intent mismatches position" rejects all afternoon.
        if order.status in {"filled", "partial", "dry_run"}:
            return True
        if order.status == "submitted":
            return str((order.meta or {}).get("fill_state") or "") in {"filled", "partial"}
        return False

    @staticmethod
    def _is_working_buy(order: WebullOrderIntent) -> bool:
        """Resting unfilled limit, or a deferred submit that must not be duplicated."""
        if order.action != "BUY":
            return False
        if order.status == "deferred":
            return True
        if order.status != "submitted":
            return False
        return str((order.meta or {}).get("fill_state") or "working") not in {"filled", "partial"}

    def _already_open(
        self,
        symbol: str,
        desk: str,
        right: str = "C",
        contract: str | None = None,
    ) -> bool:
        sym = symbol.upper()
        occ = str(contract or "")
        blocking = {"staged", "dry_run", "submitted", "deferred", "filled", "partial"}
        for o in self.broker.orders:
            if o.action != "BUY":
                continue
            if o.status not in blocking:
                # A rejected buy is not sent again. 429 rows stay deferred and
                # are retried on the same client order id.
                if o.status != "rejected" or (o.meta or {}).get("retryable") is True:
                    continue
            if desk == "afternoon_puts" and self._stale_afternoon_lot(o):
                # A prior-session 0DTE lot (expired, or closed by our own
                # filled sell) can't be open now. It must not block a new entry.
                continue
            if occ and o.contract and occ == o.contract:
                return True
            if o.symbol == sym and o.desk == desk and o.right == right.upper():
                if occ and o.contract and occ != o.contract:
                    continue
                return True
        return False

    def _signal_day(self, row: dict[str, Any]) -> str:
        """Chicago day of the signal: the board's day, else the trader's clock."""
        day = str(row.get("day_cst") or "").strip()
        if day:
            return day
        from odte_scanner.time_cst import CT

        moment = self._now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(CT).date().isoformat()

    def _signal_already_routed(self, desk: str, symbol: str, right: str, row: dict[str, Any]) -> bool:
        """True when this desk already has an entry for this signal (symbol, side, bar, day).

        Any buy counts except a retryable reject: a cancelled chase or a
        window-end cancel must not reopen the same signal on another strike.
        Rows from before the signal stamps are matched on 'signal HH:MM CT'
        in the order reason.
        """
        at_ct = str(row.get("at_ct") or "").strip()
        if not at_ct:
            return False
        day = self._signal_day(row)
        sym = symbol.upper()
        for order in self.broker.orders:
            if order.action != "BUY" or str(order.symbol or "").upper() != sym:
                continue
            if str(order.right or "").upper()[:1] != right:
                continue
            meta = order.meta or {}
            if _hot_kind(order) != desk:
                continue
            if order.status == "rejected" and meta.get("retryable") is True:
                continue
            if order.status == "skipped":
                continue
            seen_at = str(meta.get("signal_at_ct") or "")
            if not seen_at:
                found = _SIGNAL_RE.search(str(order.reason or ""))
                seen_at = f"{int(found[1]):02d}:{found[2]}" if found else ""
            if seen_at != at_ct:
                continue
            seen_day = str(meta.get("signal_day") or "")
            if not seen_day:
                from odte_scanner.time_cst import CT

                created = _parse_iso(order.created_at)
                seen_day = created.astimezone(CT).date().isoformat() if created else ""
            if seen_day != day:
                continue
            return True
        return False

    def _tracks_exit(self, order: WebullOrderIntent) -> bool:
        """Positions this bridge may sell or cancel.

        Sure Winner gold orders always. Older golden-flow orders only when
        ``close_legacy_positions`` is on, so a deploy does not flatten them.
        """
        if order.desk == self.second_desk:
            return True
        kind = str((order.meta or {}).get("golden_kind") or "")
        if kind in {"sure_winner_gold", "diamond", "sniper", "afternoon_puts"}:
            return True
        if not self.close_legacy_positions:
            return False
        return kind == "golden_flow" or order.desk in {"golden_flow", "sure_winner"}

    def _open_golden_buys(self) -> list[WebullOrderIntent]:
        return [
            o
            for o in self.broker.orders
            if self._is_position_buy(o) and self._tracks_exit(o) and o.desk != self.second_desk
        ]

    def _symbol_has_unfilled_golden(self, symbol: str) -> bool:
        """True when this underlying already has a working Sure Winner buy.

        The per-sync cap still limits a burst across names. It does not by
        itself stop the next pass from stacking another strike of the same
        name while the first order is unfilled.
        """
        sym = str(symbol or "").upper()
        for order in self.broker.orders:
            if order.action != "BUY" or order.symbol != sym:
                continue
            if str((order.meta or {}).get("golden_kind") or "") != "sure_winner_gold":
                continue
            if order.status in {"staged", "dry_run", "deferred"} or self._is_working_buy(order):
                return True
        return False

    def _working_golden_buys(self) -> list[WebullOrderIntent]:
        return [
            o
            for o in self.broker.orders
            if self._is_working_buy(o) and self._tracks_exit(o) and o.desk != self.second_desk
        ]

    def _open_desk_buys(self, desk: str) -> list[WebullOrderIntent]:
        return [o for o in self.broker.orders if self._is_position_buy(o) and o.desk == desk]

    def _working_desk_buys(self, desk: str) -> list[WebullOrderIntent]:
        return [o for o in self.broker.orders if self._is_working_buy(o) and o.desk == desk]

    def _golden_buy_matching(
        self,
        row: dict[str, Any],
        right: str,
        orders: list[WebullOrderIntent],
    ) -> WebullOrderIntent | None:
        """The open golden buy this sell closes, or None.

        A contract match is required when either side has an OCC symbol.
        Otherwise symbol, right, expiry, and strike must all agree.
        """
        sym = str(row.get("symbol") or "").upper()
        contract = str(row.get("contract") or "")
        right_u = str(right or "C").upper()
        if right_u not in {"C", "P"}:
            right_u = "C"
        strike = _f(row.get("strike"))
        expiry = str(row.get("expiry") or "")[:10]
        for o in orders:
            if o.symbol != sym or o.right != right_u:
                continue
            if contract or o.contract:
                if contract and o.contract and contract == o.contract:
                    return o
                continue
            if strike is None or o.strike is None or abs(float(strike) - float(o.strike)) > 1e-6:
                continue
            if not expiry or not o.expiry or expiry != str(o.expiry)[:10]:
                continue
            return o
        return None

    def _find_open_golden(self, row: dict[str, Any], right: str) -> WebullOrderIntent | None:
        """Filled, partial, or simulated golden buy this sell can close."""
        return self._golden_buy_matching(row, right, self._open_golden_buys())

    def _find_working_golden(self, row: dict[str, Any], right: str) -> WebullOrderIntent | None:
        """Unfilled golden limit. Exit cancels it instead of selling it."""
        return self._golden_buy_matching(row, right, self._working_golden_buys())

    def _matches_open_golden(self, row: dict[str, Any], right: str) -> bool:
        return self._find_open_golden(row, right) is not None

    STALE_STAGED_SEC = 20.0

    def _queued_sells(self, now: datetime | None) -> list[WebullOrderIntent]:
        """Deferred sells to resend now: one per option, inside 9:30-16:00 ET.

        Older duplicates for the same contract are cancelled, so a lot never
        gets more than one exit at the open.
        """
        rows = [o for o in self.broker.orders if o.status == "deferred" and o.action == "SELL"]
        newest: dict[str, WebullOrderIntent] = {}
        for order in sorted(rows, key=lambda o: str(o.created_at or "")):
            key = str(order.contract or order.id)
            older = newest.get(key)
            if older is not None:
                older.meta["cancel_reason"] = "duplicate queued exit — one exit per option"
                self.broker.cancel(older)
            newest[key] = order
        hour = et_session_hour(now)
        out: list[WebullOrderIntent] = []
        for order in newest.values():
            queued = (order.meta or {}).get("reject_kind") == "outside_hours" or (order.meta or {}).get("queued_for_open")
            if queued and not (OPTION_SESSION_OPEN_ET_HOUR <= hour < CORE_CLOSE_ET_HOUR):
                continue
            out.append(order)
        return out

    def _sell_blocks(self, order: WebullOrderIntent) -> bool:
        """A sell that is really open. A staged row older than 20s with no
        broker id never reached Webull and must not block the next exit."""
        if order.status in ("dry_run", "submitted"):
            return True
        if order.status == "deferred" and order.action == "SELL":
            # One queued exit per option. Nov 17 MRK: 16 sells were staged
            # after 4 PM ET because a deferred sell did not count as working.
            return (order.meta or {}).get("retryable") is not False
        if order.status != "staged":
            return False
        if order.broker_order_id:
            return True
        # Wall clock, not the desk clock: the row was written in real time.
        age = WebullBroker._age_sec(order.created_at)
        return age is None or age < self.STALE_STAGED_SEC

    def _sell_already_working(self, row: dict[str, Any], right: str) -> bool:
        """Skip a second SELL while one for the same option is still open."""
        sym = str(row.get("symbol") or "").upper()
        contract = str(row.get("contract") or "")
        right_u = str(right or "C").upper()
        strike = _f(row.get("strike"))
        expiry = str(row.get("expiry") or "")[:10]
        for o in self.broker.orders:
            if o.action != "SELL" or not self._sell_blocks(o):
                continue
            if contract and o.contract and contract == o.contract:
                return True
            if o.symbol == sym and o.right == right_u:
                if contract or o.contract:
                    continue
                same_strike = (
                    strike is not None
                    and o.strike is not None
                    and abs(float(strike) - float(o.strike)) <= 1e-6
                )
                same_expiry = bool(expiry and o.expiry and expiry == str(o.expiry)[:10])
                if same_strike and same_expiry:
                    return True
        return False

    # Webull codes that mean "there is no long here to sell". Dec 10: Challenge sent
    # 130 time-stop SELLs for an SLV lot that its stop had already closed, because
    # OPENAPI_OPTION_CAVERED_CALL_STOCK_NO_ENOUGH was treated as a retryable reject.
    TERMINAL_SELL_REJECTS = (
        "OPENAPI_OPTION_CAVERED_CALL_STOCK_NO_ENOUGH",
        "OPENAPI_OPTION_LONG_POSITION_MUST_BE_CLOSE_THAN_SELL_SHORT",
        "OPENAPI_ORDER_NOT_SUPPORT_REVERSE_OPTION",
        "OPENAPI_POSITION_ORDER_INTENT_MISMATCH",
    )
    SELL_REJECT_STORM_MAX = 3
    SELL_REJECT_STORM_WINDOW_SEC = 30 * 60

    def _sell_reject_storm(self, contract: str | None) -> bool:
        """True after 3 terminal 'no long to sell' rejects on this contract in 30 min.

        Only terminal codes count. Transient rejects (service down, tick size,
        outside hours) never pause a stop.
        """
        if not contract:
            return False
        hits = 0
        for order in self.broker.orders:
            if order.action != "SELL" or order.status != "rejected" or str(order.contract or "") != contract:
                continue
            text = f"{(order.meta or {}).get('reject_code') or ''} {order.error or ''}"
            if not any(code in text for code in self.TERMINAL_SELL_REJECTS):
                continue
            age = WebullBroker._age_sec(order.created_at)
            if age is not None and age <= self.SELL_REJECT_STORM_WINDOW_SEC:
                hits += 1
        return hits >= self.SELL_REJECT_STORM_MAX

    def _resting_sells(self, row: dict[str, Any], right: str) -> list[WebullOrderIntent]:
        """Open sells for this option. Same match as ``_sell_already_working``."""
        sym = str(row.get("symbol") or "").upper()
        contract = str(row.get("contract") or "")
        right_u = str(right or "C").upper()
        strike = _f(row.get("strike"))
        expiry = str(row.get("expiry") or "")[:10]
        found: list[WebullOrderIntent] = []
        for order in self.broker.orders:
            if order.action != "SELL" or not (self._sell_blocks(order) or order.status == "partial"):
                continue
            if contract and order.contract and contract == order.contract:
                found.append(order)
                continue
            if order.symbol == sym and order.right == right_u:
                if contract or order.contract:
                    continue
                same_strike = (
                    strike is not None
                    and order.strike is not None
                    and abs(float(strike) - float(order.strike)) <= 1e-6
                )
                same_expiry = bool(expiry and order.expiry and expiry == str(order.expiry)[:10])
                if same_strike and same_expiry:
                    found.append(order)
        return found

    def _flatten_sell_is_fresh(self, row: dict[str, Any], right: str, now: datetime | None) -> bool:
        """Leave a flatten that is still inside the fill window. Replace an older one.

        A 10:30 sell that never fills used to block every later pass. Cancelling
        it here lets the next row go out until the position is flat.
        """
        resting = self._resting_sells(row, right)
        if not resting:
            return False
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        fresh = False
        for sell in resting:
            raw_clock = str((sell.meta or {}).get("exit_clock") or sell.created_at or "")
            clock = None
            if raw_clock:
                try:
                    clock = datetime.fromisoformat(raw_clock.replace("Z", "+00:00"))
                except ValueError:
                    clock = None
                if clock is not None and clock.tzinfo is None:
                    clock = clock.replace(tzinfo=timezone.utc)
            age = None if clock is None else (moment - clock.astimezone(timezone.utc)).total_seconds()
            if age is not None and age < 120:
                fresh = True
                continue
            sell.meta["cancel_reason"] = "flatten retry — position still open"
            self.broker.cancel(sell)
        return fresh

    def _afternoon_scope(self, order: WebullOrderIntent | None) -> bool:
        """An Afternoon Puts paper lot. Never true on the Sniper LIVE broker."""
        return is_afternoon_lot(order) and not self._is_live_desk_broker()

    def _stale_afternoon_lot(self, order: WebullOrderIntent) -> bool:
        """An Afternoon Puts buy from a prior session that can't still be open.

        Its contract expired, or (with no expiry on the row) it was placed on a
        prior CT day and our own filled sells closed it. Working buys from today
        still block. So does any lot from today, to keep one entry per name a day.
        """
        if not self._afternoon_scope(order):
            return False
        if order.expiry:
            return contract_expired(order.expiry, self._now)
        placed = _parse_iso(str(order.created_at or ""))
        if placed is None:
            return False
        from odte_scanner.time_cst import CT

        moment = self._now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        if placed.astimezone(CT).date() >= moment.astimezone(CT).date():
            return False
        return ledger_open_qty(order, self.broker.orders) <= 0

    def _afternoon_held_qty(self, order: WebullOrderIntent) -> float:
        """Afternoon Puts lot still long: the filled buy less our own filled sells.

        Webull's positions snapshot can lower that count. Its silence can't zero
        it: Nov 6 the QQQ lot fell out of one snapshot and the −40% stop was never
        watched. When the positions call fails, a lot our own sell already closed
        (Nov 19/20), or an expired contract, is flat, not still long.
        """
        if order.status == "dry_run":
            return float(order.quantity or 1)
        if not self._is_position_buy(order):
            return 0.0
        if (order.meta or {}).get("position_gone"):
            return 0.0
        if contract_expired(order.expiry, self._now):
            return 0.0
        net = ledger_open_qty(order, self.broker.orders)
        if net <= 0:
            return 0.0
        book = self._positions_by_contract
        if book is not None:
            pos = book.get(str(order.contract or ""))
            qty = float((pos or {}).get("quantity") or 0)
            if qty > 0:
                return min(net, qty)
        return net

    def _afternoon_watch_mark(self, order: WebullOrderIntent) -> float | None:
        """Live contract bid for an Afternoon Puts lot that Webull gave no mark for."""
        mark, source = quote_mark(order)
        meta = order.meta
        previous = meta.get("exit_mark_source")
        meta["exit_watch_at"] = (self._now or datetime.now(timezone.utc)).isoformat()
        meta["exit_mark_source"] = source
        if mark is not None:
            meta["exit_mark"] = mark
        elif previous != source:
            logger.warning(
                "afternoon puts lot %s %s has no Webull mark and no live quote (%s); stop unwatched this tick",
                order.id,
                order.contract,
                source,
            )
        return mark

    def _held_qty(self, order: WebullOrderIntent) -> float:
        """Contracts still long. A live positions snapshot overrides the ledger."""
        if self._afternoon_scope(order):
            return self._afternoon_held_qty(order)
        book = self._positions_by_contract
        acct = str((order.meta or {}).get("account_id") or self.broker.account_id or "")
        if book is not None and acct and self._position_accounts and acct not in self._position_accounts:
            if self._is_position_buy(order):
                filled = _f((order.meta or {}).get("filled_qty"))
                if filled is not None and filled > 0:
                    return filled
                return float(order.quantity or 1)
            return 0.0
        if book is not None:
            pos = book.get(str(order.contract or ""))
            if pos is not None:
                return float(pos.get("quantity") or 0)
            if order.status == "dry_run":
                return float(order.quantity or 1)
            if str((order.meta or {}).get("position_source") or "") == "webull":
                return 0.0
            if order.status in {"filled", "partial"}:
                return 0.0
        if (order.meta or {}).get("position_gone"):
            return 0.0
        if self._is_position_buy(order):
            filled = _f((order.meta or {}).get("filled_qty"))
            if filled is not None and filled > 0:
                return filled
            return float(order.quantity or 1)
        return 0.0

    def _managed_positions(self) -> list[dict[str, Any]] | None:
        """Positions on the margin account, plus the second account when it is set.

        ``None`` from the primary call means the book is unknown. A failed
        second-account call is left out of the book so those lots keep the ledger.
        """
        primary = self.broker.list_option_positions()
        if primary is None:
            return None
        rows: list[dict[str, Any]] = []
        for pos in primary:
            item = dict(pos)
            item.setdefault("account_id", self.broker.account_id)
            rows.append(item)
        second_id = str(getattr(self.broker, "account_id_2", "") or "")
        if second_id and second_id != str(self.broker.account_id or ""):
            second = self.broker.list_option_positions(second_id)
            if second is not None:
                for pos in second:
                    item = dict(pos)
                    item["account_id"] = second_id
                    rows.append(item)
        # Isolated desks hold their own option lots (Million on the Gold
        # paper account, MWF Intraday on the Challenge cash account when
        # that sandbox id is shared). Never manage, flatten or sell them here.
        try:
            from odte_scanner.desks.webull_desk import isolated_holdings, isolated_lots, subtract_isolated

            held = isolated_holdings()
            if held:
                rows = subtract_isolated(rows, held, self.broker.account_id, lots=isolated_lots())
        except Exception as exc:  # noqa: BLE001
            logger.warning("isolated desk holdings unavailable: %s", exc)
        return rows

    def _reconcile_positions(self, positions: list[dict[str, Any]] | None) -> None:
        """Mark ledger buys filled when the sandbox account actually holds them.

        ``None`` leaves the ledger alone (dry-run, or the positions call failed).
        """
        if positions is None:
            self._positions_by_contract = None
            self._position_accounts = set()
            return
        book: dict[str, dict[str, Any]] = {}
        accounts: set[str] = set()
        for pos in positions:
            occ = str(pos.get("contract") or "")
            if occ:
                book[occ] = pos
            acct = str(pos.get("account_id") or self.broker.account_id or "")
            if acct:
                accounts.add(acct)
        if not accounts and self.broker.account_id:
            accounts.add(str(self.broker.account_id))
        self._positions_by_contract = book
        self._position_accounts = accounts
        changed = False
        for order in self.broker.orders:
            if order.action != "BUY" or order.status in {"rejected", "cancelled", "skipped"}:
                continue
            pos = book.get(str(order.contract or ""))
            if not pos or float(pos.get("quantity") or 0) <= 0:
                continue
            qty = float(pos["quantity"])
            order.meta["filled_qty"] = qty
            order.meta["position_source"] = "webull"
            cost = _f(pos.get("cost"))
            if cost is not None and cost > 0 and not (order.fill_price and order.fill_price > 0):
                order.fill_price = cost
            if qty + 1e-9 >= float(order.quantity or 1):
                order.meta["fill_state"] = "filled"
                order.status = "filled"
            else:
                order.meta["fill_state"] = "partial"
                order.status = "partial"
            changed = True
        if changed:
            self.broker.save()

    def _lunch_leg_contracts(self) -> set[str]:
        legs: set[str] = set()
        for order in self.broker.orders:
            meta = order.meta or {}
            if str(order.desk or "") != "lunch_credit" and not meta.get("lunch_credit") and not meta.get("spread_id"):
                continue
            for value in (order.contract, meta.get("long_contract"), meta.get("short_contract")):
                if value:
                    legs.add(str(value))
        return legs

    def _position_rows(self) -> list[dict[str, Any]]:
        book = self._positions_by_contract
        if not book:
            return []
        return [pos for pos in book.values() if float(pos.get("quantity") or 0) > 0]

    def _desk_for_position(self, pos: dict[str, Any] | None) -> str:
        acct = str((pos or {}).get("account_id") or "")
        second = str(getattr(self.broker, "account_id_2", "") or "")
        if second and acct == second:
            return self.second_desk
        return "sure_winner"

    def _matching_position_buy(self, row: dict[str, Any]) -> WebullOrderIntent | None:
        """Any filled or simulated buy for this contract, golden or not."""
        right = str(row.get("right") or "C")
        return self._golden_buy_matching(
            row,
            right,
            [order for order in self.broker.orders if self._is_position_buy(order)],
        )

    def _find_open_long(self, row: dict[str, Any], right: str) -> WebullOrderIntent | None:
        """Ledger long this sell can close, including a non-golden fill."""
        opened = self._matching_position_buy(row)
        if opened is None or self._held_qty(opened) <= 0:
            return None
        return opened

    def _open_position(self, row: dict[str, Any], right: str) -> dict[str, Any] | None:
        """Broker long for this contract. The ledger does not have to know it."""
        book = self._positions_by_contract
        if not book:
            return None
        contract = str(row.get("contract") or "")
        if contract and contract in book and float(book[contract].get("quantity") or 0) > 0:
            return book[contract]
        probe = dict(row)
        probe["right"] = right
        for pos in book.values():
            if float(pos.get("quantity") or 0) <= 0:
                continue
            if self._rows_same_option(probe, pos):
                return pos
        return None

    @staticmethod
    def _rows_same_option(row: dict[str, Any], other: dict[str, Any]) -> bool:
        if str(row.get("symbol") or "").upper() != str(other.get("symbol") or "").upper():
            return False
        right = str(row.get("right") or "C").upper()
        other_right = str(other.get("right") or "C").upper()
        if right in {"PUT", "P"}:
            right = "P"
        elif right in {"CALL", "C"}:
            right = "C"
        if other_right in {"PUT", "P"}:
            other_right = "P"
        elif other_right in {"CALL", "C"}:
            other_right = "C"
        if right != other_right:
            return False
        strike = _f(row.get("strike"))
        other_strike = _f(other.get("strike"))
        if strike is None or other_strike is None or abs(strike - other_strike) > 1e-6:
            return False
        expiry = str(row.get("expiry") or "")[:10]
        other_expiry = str(other.get("expiry") or "")[:10]
        return bool(expiry and other_expiry and expiry == other_expiry)

    def _gold_spec(self) -> GoldExitSpec:
        rules = self.exit_rules or DEFAULT_EXIT_RULES
        rule = rules.get("sure_winner")
        gold = getattr(rule, "gold", None) if rule is not None else None
        return gold or DEFAULT_GOLD_EXIT

    def _uses_gold_exit(self, desk: str, order: WebullOrderIntent | None) -> bool:
        """Primary sandbox book. Challenge and RIP keep their own ladders."""
        if not self.golden_only:
            return False
        names = {self.second_desk, "challenge", "rip"}
        if str(desk or "") in names:
            return False
        if order is not None and str(order.desk or "") in names:
            return False
        return True

    def _lot_flattens(self, desk: str, expiry: str | None, now: datetime | None) -> bool:
        """Clock flatten.

        Sure Winner same-day lots leave at 2:30 PM CT. A Sure Winner weekly,
        and a 1 DTE that does not expire today, stays under the trail.
        Challenge still leaves same-day and next-session holds at 15:45 ET.
        """
        if str(desk or "") in {"diamond", "sniper"}:
            # Diamond and Sniper flat at 10:30 CT the same session, including
            # a weekly that does not expire today. Gold stays on 2:30 PM CT.
            return past_gold_flatten(now, "10:30")
        if str(desk or "") == "afternoon_puts":
            # A 0DTE from a prior session already expired. It has nothing to
            # flatten, and Webull rejects the order (Nov 19, Nov 17/18 lots).
            return past_gold_flatten(now, "14:45") and not contract_expired(expiry, now)
        if str(desk or "") == self.second_desk:
            if not past_odte_flatten(now):
                return False
            if expiry_is_today(expiry, now):
                return True
            dte = trading_dte(expiry, now)
            return dte == 1
        if not expiry_is_today(expiry, now):
            return False
        return past_gold_flatten(now, self._gold_spec().flatten_ct)

    def _position_for_order(self, order: WebullOrderIntent) -> dict[str, Any] | None:
        book = self._positions_by_contract
        if not book:
            return None
        pos = book.get(str(order.contract or ""))
        if pos is not None and float(pos.get("quantity") or 0) > 0:
            return pos
        return self._open_position(
            {
                "symbol": order.symbol,
                "right": order.right,
                "expiry": order.expiry,
                "strike": order.strike,
                "contract": order.contract,
            },
            str(order.right or "C"),
        )

    @staticmethod
    def _lot_mark(pos: dict[str, Any] | None) -> float | None:
        if not pos:
            return None
        for key in ("bid", "mark", "mid", "last"):
            price = _f(pos.get(key))
            if price is not None and price > 0:
                return price
        return None

    @staticmethod
    def _lot_entry(order: WebullOrderIntent | None, pos: dict[str, Any] | None) -> float | None:
        # The fill is what we paid. A later position cost can sit well below
        # that print, and a −50% line off the lower cost exits past −50%.
        if order is not None:
            fill = _f(order.fill_price)
            if fill is not None and fill > 0:
                return fill
            limit = _f(order.limit_price)
            if limit is not None and limit > 0 and pos is None:
                return limit
        cost = _f((pos or {}).get("cost"))
        if cost is not None and cost > 0:
            return cost
        if order is None:
            return None
        limit = _f(order.limit_price)
        if limit is not None and limit > 0:
            return limit
        return None

    def _exit_thresholds(
        self,
        desk: str,
        order: WebullOrderIntent | None,
    ) -> tuple[float, float] | None:
        """TP/SL percents for challenge and RIP. Sure Winner does not use this.

        An exit_plan string wins for those desks. Sure Winner reads the config
        spec in ``_gold_decision`` so a stale ``(+60% premium) / stop −45%``
        card cannot move the live sell.
        """
        if self._uses_gold_exit(desk, order):
            return None
        plan = ""
        explicit_tp = None
        explicit_sl = None
        if order is not None:
            plan = str((order.meta or {}).get("exit_plan") or "")
            explicit_tp = _f((order.meta or {}).get("take_profit_pct"))
            if explicit_tp is None:
                explicit_tp = _f((order.meta or {}).get("target_profit_pct"))
            explicit_sl = _f((order.meta or {}).get("stop_loss_pct"))
        parsed = _pcts_from_exit_plan(plan)
        if parsed is not None:
            return parsed
        if explicit_tp is not None and explicit_sl is not None:
            return float(explicit_tp), abs(float(explicit_sl))
        rules = self.exit_rules or DEFAULT_EXIT_RULES
        key = "challenge" if desk in {self.second_desk, "challenge"} else "sure_winner"
        if order is not None and str(order.desk or "") == "rip":
            key = "rip"
        rule = rules.get(key) or DEFAULT_EXIT_RULES.get(key) or DEFAULT_EXIT_RULES["sure_winner"]
        if str(rule.mode or "premium") != "premium":
            return None
        return float(rule.take_profit_pct), abs(float(rule.stop_loss_pct))

    def _scale_for_lot(
        self,
        desk: str,
        order: WebullOrderIntent | None,
        take_profit_pct: float,
        stop_loss_pct: float,
    ) -> ScaleOut | None:
        """Ladder for this lot. +50/−50 uses the RIP steps on either book.

        Any other stamped plan keeps a single full exit unless those percents
        are the desk default (Sure Winner +80/−50, Challenge +100/−50).
        """
        rules = self.exit_rules or DEFAULT_EXIT_RULES
        tp = float(take_profit_pct)
        sl = abs(float(stop_loss_pct))
        if abs(tp - 50.0) <= 0.51 and abs(sl - 50.0) <= 0.51:
            rip = rules.get("rip") or DEFAULT_EXIT_RULES["rip"]
            return rip.scale_out
        key = "challenge" if desk in {self.second_desk, "challenge"} else "sure_winner"
        if order is not None and str(order.desk or "") == "rip":
            key = "rip"
        # The RIP +30/−50 study rule is a full exit. Its ladder is the +50/−50 case above.
        if key == "rip":
            return None
        rule = rules.get(key) or DEFAULT_EXIT_RULES.get(key) or DEFAULT_EXIT_RULES["sure_winner"]
        if abs(tp - float(rule.take_profit_pct)) > 0.51 or abs(sl - abs(float(rule.stop_loss_pct))) > 0.51:
            return None
        return rule.scale_out

    def _original_qty(self, order: WebullOrderIntent, held: int) -> int:
        stamped = _i((order.meta or {}).get("original_qty"))
        if stamped is not None and stamped >= 1:
            return stamped
        qty = _i(order.quantity)
        if qty is not None and qty >= 1:
            return qty
        return max(1, held)

    def _note_scale_mark(
        self,
        order: WebullOrderIntent,
        peak: float,
        trail_armed: bool,
    ) -> None:
        """Remember the premium high on the buy so the next sync can trail."""
        meta = order.meta
        changed = False
        prev = _f(meta.get("peak_mark"))
        if prev is None or float(peak) > prev + 1e-9:
            meta["peak_mark"] = float(peak)
            changed = True
        if trail_armed and not meta.get("trail_armed"):
            meta["trail_armed"] = True
            changed = True
        if changed:
            self.broker.save()

    def _commit_scale_exit(self, order: WebullOrderIntent, row: dict[str, Any]) -> None:
        """Record rungs only after the sell is actually staged."""
        if row.get("sell_qty") is None and not row.get("scale_rungs"):
            return
        done = [int(x) for x in (order.meta.get("scale_rungs_done") or [])]
        for rung in row.get("scale_rungs") or []:
            try:
                number = int(rung)
            except (TypeError, ValueError):
                continue
            if number not in done:
                done.append(number)
        if row.get("scale_rungs"):
            order.meta["scale_rungs_done"] = done
        peak = _f(row.get("peak_mark"))
        prev = _f(order.meta.get("peak_mark"))
        if peak is not None and (prev is None or peak > prev):
            order.meta["peak_mark"] = peak
        if row.get("trail_armed"):
            order.meta["trail_armed"] = True
        original = _i(row.get("scale_original_qty"))
        if original is not None and original >= 1 and not order.meta.get("original_qty"):
            order.meta["original_qty"] = original
        self.broker.save()

    def _stamp_exit_plans(self, challenge: dict[str, Any] | None) -> None:
        """Keep RIP / challenge percents on the buy after the ticket leaves the board."""
        if not isinstance(challenge, dict):
            return
        tickets: list[dict[str, Any]] = []
        for key in ("tickets", "entry", "exit"):
            tickets.extend(row for row in (challenge.get(key) or []) if isinstance(row, dict))
        if not tickets:
            return
        changed = False
        for ticket in tickets:
            plan = str(ticket.get("exit_plan") or "").strip()
            tp = _f(ticket.get("take_profit_pct"))
            if tp is None:
                tp = _f(ticket.get("target_profit_pct"))
            sl = _f(ticket.get("stop_loss_pct"))
            if not plan and tp is None and sl is None:
                continue
            right = str(ticket.get("right") or "C")
            for order in self.broker.orders:
                if order.action != "BUY":
                    continue
                if self._golden_buy_matching(ticket, right, [order]) is None:
                    continue
                if plan and not (order.meta or {}).get("exit_plan"):
                    order.meta["exit_plan"] = plan[:320]
                    changed = True
                if tp is not None and (order.meta or {}).get("take_profit_pct") is None:
                    order.meta["take_profit_pct"] = tp
                    changed = True
                if sl is not None and (order.meta or {}).get("stop_loss_pct") is None:
                    order.meta["stop_loss_pct"] = sl
                    changed = True
        if changed:
            self.broker.save()

    def _exit_row_for_lot(
        self,
        *,
        symbol: str,
        right: str,
        contract: str | None,
        expiry: str | None,
        strike: float | None,
        bid: float | None,
        detail: str,
        exit_desk: str,
        sell_qty: int | None = None,
        scale_rungs: tuple[int, ...] | list[int] | None = None,
        peak_mark: float | None = None,
        trail_armed: bool = False,
        scale_original_qty: int | None = None,
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "symbol": symbol,
            "right": right or "C",
            "contract": contract,
            "expiry": expiry,
            "strike": strike,
            "headline": f"SELL NOW {symbol}",
            "detail": detail,
            "exit_desk": exit_desk,
        }
        if bid is not None and bid > 0:
            row["bid"] = bid
        if sell_qty is not None and int(sell_qty) >= 1:
            row["sell_qty"] = int(sell_qty)
        if scale_rungs:
            row["scale_rungs"] = [int(rung) for rung in scale_rungs]
        if peak_mark is not None:
            row["peak_mark"] = float(peak_mark)
        if trail_armed:
            row["trail_armed"] = True
        if scale_original_qty is not None and int(scale_original_qty) >= 1:
            row["scale_original_qty"] = int(scale_original_qty)
        return row

    def _gold_decision(
        self,
        *,
        order: WebullOrderIntent | None,
        entry: float,
        mark: float,
        held: int,
        original: int,
        expiry: str | None,
        peak_mark: float | None,
        force_short: bool = False,
    ):
        from odte_scanner.signals.exit_rules import DEFAULT_AFTERNOON_PUTS_EXIT, DEFAULT_SNIPER_EXIT

        spec = self._gold_spec()
        same_day = expiry_is_today(expiry, self._now)
        dte = trading_dte(expiry, self._now)
        kind_name = ""
        if order is not None:
            kind_name = str((order.meta or {}).get("golden_kind") or "")
            if str(order.desk or "") in {"sniper", "afternoon_puts"}:
                kind_name = str(order.desk or "")
        sniper = kind_name == "sniper"
        afternoon = kind_name == "afternoon_puts"
        # Diamond banks +30% on the whole lot and uses the same-day −40% stop.
        # The 2+ DTE half-and-trail, and the −50% weekly stop, were not the
        # sample that cleared. Sniper banks +25% on the whole lot. The half
        # trim plus a trail made less on the same entries. Afternoon Puts
        # sells half at +100% when two contracts are open and trails a 1-lot
        # after that print. The hard stop is −40% and the clock is 2:45 PM CT.
        if sniper:
            spec = DEFAULT_SNIPER_EXIT
            short = True
            same_day = True
        elif afternoon:
            spec = DEFAULT_AFTERNOON_PUTS_EXIT
            short = False
            same_day = True
        elif force_short:
            short = True
            same_day = True
        else:
            short = bool(same_day or (dte is not None and 0 <= dte <= 1))
        # A staged scale that never filled still holds the original quantity.
        # Count the half only once contracts have actually left the account.
        half_done = int(held) < int(original)
        return plan_gold_exit(
            entry=entry,
            mark=mark,
            held=held,
            original=original,
            spec=spec,
            same_day=same_day,
            short_dated=short,
            half_done=half_done,
            peak_mark=peak_mark,
        )

    def planned_stop_pct(
        self,
        desk: str,
        expiry: str | None,
        row: dict[str, Any] | None = None,
        order: WebullOrderIntent | None = None,
    ) -> float:
        """The % stop this lot will be held to, as a positive number (40 = −40%)."""
        from odte_scanner.signals.exit_rules import DEFAULT_AFTERNOON_PUTS_EXIT, DEFAULT_SNIPER_EXIT

        d = str(desk or "").lower()
        kind = ""
        if order is not None:
            kind = str((order.meta or {}).get("golden_kind") or "")
        elif isinstance(row, dict):
            try:
                kind = str(golden_signal_kind(row) or "")
            except Exception:  # noqa: BLE001
                kind = ""
        if d == "sniper" or kind == "sniper":
            return abs(float(DEFAULT_SNIPER_EXIT.same_day_stop_pct))
        if d == "afternoon_puts" or kind == "afternoon_puts":
            return abs(float(DEFAULT_AFTERNOON_PUTS_EXIT.same_day_stop_pct))
        spec = self._gold_spec()
        if d == "diamond" or kind == "diamond":
            return abs(float(spec.same_day_stop_pct))
        if self._uses_gold_exit(d, order):
            same = expiry_is_today(expiry, self._now)
            return abs(float(spec.same_day_stop_pct if same else spec.stop_loss_pct))
        try:
            thresholds = self._exit_thresholds(d, order)
        except Exception:  # noqa: BLE001
            thresholds = None
        if thresholds is not None:
            return abs(float(thresholds[1]))
        sl = _f((row or {}).get("stop_loss_pct")) if isinstance(row, dict) else None
        return abs(float(sl)) if sl else 50.0

    def _gold_stop_price(
        self,
        order: WebullOrderIntent | None,
        desk: str,
        entry: float,
        expiry: str | None,
    ) -> float | None:
        """Premium where the gold stop sits. Diamond and Sniper use −40%."""
        if entry <= 0:
            return None
        from odte_scanner.signals.exit_rules import DEFAULT_AFTERNOON_PUTS_EXIT, DEFAULT_SNIPER_EXIT

        kind = ""
        if order is not None:
            kind = str((order.meta or {}).get("golden_kind") or "")
            if str(order.desk or "") == "sniper":
                kind = "sniper"
            if str(order.desk or "") == "afternoon_puts":
                kind = "afternoon_puts"
        if str(desk or "") == "sniper":
            kind = "sniper"
        if str(desk or "") == "afternoon_puts":
            kind = "afternoon_puts"
        if kind == "sniper":
            pct = abs(float(DEFAULT_SNIPER_EXIT.same_day_stop_pct))
        elif kind == "afternoon_puts":
            pct = abs(float(DEFAULT_AFTERNOON_PUTS_EXIT.same_day_stop_pct))
        elif kind == "diamond" or str(desk or "") == "diamond":
            pct = abs(float(self._gold_spec().same_day_stop_pct))
        else:
            spec = self._gold_spec()
            pct = abs(float(spec.same_day_stop_pct if expiry_is_today(expiry, self._now) else spec.stop_loss_pct))
        return round(float(entry) * (1.0 - pct / 100.0), 2)

    def _sell_limit_is_marketable(self, limit: float | None, bid: float | None) -> bool:
        """A sell limit at or through the bid can fill. Above the bid it sits."""
        if limit is None or limit <= 0:
            return False
        if bid is None or bid <= 0:
            return limit <= FLATTEN_LIMIT + 1e-9
        return limit <= float(bid) + 0.011

    def _hard_stop_rest_is_over(self, sell: WebullOrderIntent, bid: float | None) -> bool:
        """A resting stop has sat above a live bid for HARD_STOP_REST_SEC."""
        if bid is None or bid <= 0 or self._sell_limit_is_marketable(_f(sell.limit_price), bid):
            return False
        # exit_clock is the trader's clock when the stop was staged; created_at is wall time.
        placed = _parse_iso((sell.meta or {}).get("exit_clock")) or _parse_iso(str(sell.created_at or ""))
        now = self._now or datetime.now(timezone.utc)
        if CLOSE_ESCALATE_ET_HOUR <= et_session_hour(now) < CORE_CLOSE_ET_HOUR:
            return True
        if placed is None:
            return False
        return (now - placed).total_seconds() >= HARD_STOP_REST_SEC

    def _hard_stop_timed_out(self, contract: str, since: str) -> bool:
        """A stop on this lot already rested too long, so the next exit sells at the bid."""
        if not contract:
            return False
        for sell in self.broker.orders:
            if sell.action != "SELL" or str(sell.contract or "") != contract:
                continue
            if not _follows_open(sell, since):
                continue
            if (sell.meta or {}).get("hard_stop_timed_out"):
                return True
        return False

    def _maintain_working_sells(self) -> None:
        """Refresh resting sells during the option session and drop stale ones.

        A rejected or still-working sell is not a finished exit. Filled sells
        stay filled. A sell with no live long is cancelled so it cannot open
        a short. Expired contracts are cancelled and not replaced. Nothing
        here runs when the option session is closed.
        """
        if not option_session_open(self._now):
            return
        self.broker.refresh_working_sells()
        for sell in list(self.broker.orders):
            if sell.action != "SELL" or sell.status not in {"submitted", "partial"}:
                continue
            if contract_expired(sell.expiry, self._now):
                sell.meta["cancel_reason"] = "expired contract — not resubmitted"
                self.broker.cancel(sell)
                continue
            probe = {
                "symbol": sell.symbol,
                "right": sell.right,
                "contract": sell.contract,
                "expiry": sell.expiry,
                "strike": sell.strike,
            }
            opened = self._find_open_long(probe, str(sell.right or "C"))
            position = self._open_position(probe, str(sell.right or "C"))
            held = 0.0
            afternoon = opened is not None and self._afternoon_scope(opened)
            if afternoon:
                # The ledger long, capped by the snapshot when it lists the lot.
                held = self._held_qty(opened)
            elif self._positions_by_contract is not None:
                if position is not None:
                    held = float(position.get("quantity") or 0)
            elif opened is not None:
                held = self._held_qty(opened)
            if held <= 0:
                sell.meta["cancel_reason"] = "no long to close — refusing a short"
                self.broker.cancel(sell)
                continue
            if int(sell.quantity or 1) > int(held + 1e-9):
                sell.meta["cancel_reason"] = "sell qty above the live long"
                self.broker.cancel(sell)
                continue
            bid = self._lot_mark(position)
            if bid is None and afternoon:
                bid = self._afternoon_watch_mark(opened)
            if (sell.meta or {}).get("hard_stop"):
                # A gold stop rests at the stop. Walking it down to each new
                # bid is how a −50% stop filled at −67%. But a stop the market
                # has gapped through never fills: Nov 10 a QUBT Limit $0.12 stop
                # sat for hours with the bid at $0.08. After a while, give up
                # the rest and let the normal exit sell at the bid.
                if self._hard_stop_rest_is_over(sell, bid):
                    sell.meta["hard_stop_timed_out"] = True
                    sell.meta["cancel_reason"] = (
                        f"stop rested {int(HARD_STOP_REST_SEC // 60)} min above the bid — sell at the bid"
                    )
                    self.broker.cancel(sell)
                continue
            if self._sell_limit_is_marketable(_f(sell.limit_price), bid):
                continue
            sell.meta["cancel_reason"] = "stale working sell — replace at a marketable limit"
            self.broker.cancel(sell)

    def _premium_exit_rows(self) -> list[dict[str, Any]]:
        """SELL rows when an open lot's premium crosses its exit.

        The gold board is not consulted. A lot is an open ledger buy we track,
        or a sandbox long that has no golden order. Legacy golden-flow buys
        stay put unless ``close_legacy_positions`` is on — this is not a wipe.
        Closed sessions do not submit exits, so a night pulse cannot flatten
        the open weekly lots.
        """
        if not option_session_open(self._now):
            return []
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()

        def consider(
            order: WebullOrderIntent | None,
            pos: dict[str, Any] | None,
            desk: str,
        ) -> None:
            contract = str((order.contract if order is not None else None) or (pos or {}).get("contract") or "")
            if contract and contract in seen:
                return
            if order is not None and not self._tracks_exit(order):
                return
            if order is not None and self._held_qty(order) <= 0:
                return
            if order is None and (pos is None or float(pos.get("quantity") or 0) <= 0):
                return
            mark = self._lot_mark(pos)
            if mark is None and order is not None and self._afternoon_scope(order):
                # No Webull mark (the lot is missing from the snapshot, or the
                # snapshot failed). Watch the stop on a live contract quote.
                mark = self._afternoon_watch_mark(order)
            entry = self._lot_entry(order, pos)
            if mark is None or entry is None or entry <= 0:
                return
            if order is not None:
                held = int(self._held_qty(order) + 1e-9)
            else:
                held = int(float((pos or {}).get("quantity") or 0) + 1e-9)
            if held < 1:
                return
            expiry = (order.expiry if order is not None else None) or (pos or {}).get("expiry")
            if contract_expired(str(expiry or ""), self._now):
                return
            # A live snapshot wins. Never sell more than the account is long.
            if self._positions_by_contract is not None and pos is not None:
                held = min(held, int(float(pos.get("quantity") or 0) + 1e-9))
            if held < 1:
                return
            same_day = expiry_is_today(expiry, self._now)
            original = held
            rungs_done: set[int] = set()
            peak_mark = None
            if order is not None:
                original = self._original_qty(order, held)
                for rung in (order.meta or {}).get("scale_rungs_done") or []:
                    number = _i(rung)
                    if number is not None:
                        rungs_done.add(number)
                peak_mark = _f((order.meta or {}).get("peak_mark"))
            if self._uses_gold_exit(desk, order):
                kind = str((order.meta or {}).get("golden_kind") or "") if order is not None else ""
                if str(desk or "") == "sniper":
                    kind = "sniper"
                decision = self._gold_decision(
                    order=order,
                    entry=entry,
                    mark=mark,
                    held=held,
                    original=original,
                    expiry=str(expiry or "") or None,
                    peak_mark=peak_mark,
                    force_short=kind == "diamond" or str(desk) == "diamond",
                )
            else:
                thresholds = self._exit_thresholds(desk, order)
                if thresholds is None:
                    return
                tp, sl = thresholds
                scale = None
                if order is not None and not same_day:
                    scale = self._scale_for_lot(desk, order, tp, sl)
                decision = plan_premium_exit(
                    entry=entry,
                    mark=mark,
                    held=held,
                    original=original,
                    take_profit_pct=tp,
                    stop_loss_pct=sl,
                    scale=scale,
                    same_day=same_day,
                    rungs_done=rungs_done,
                    peak_mark=peak_mark,
                )
            from odte_scanner.trading.risk_controls import dollar_stop_hit

            dollar_loss = dollar_stop_hit(self.risk_controls, entry=float(entry), mark=float(mark), held=int(held))
            if dollar_loss is not None and (decision is None or decision.quantity < held):
                from odte_scanner.signals.exit_rules import PremiumExit

                decision = PremiumExit(
                    quantity=int(held),
                    detail=(
                        f"stop loss ${dollar_loss:,.0f} ≥ ${self.risk_controls.dollar_stop_usd:,.0f} per-trade cap"
                    ),
                )
            if decision is None:
                return
            if order is not None and decision.peak_mark is not None:
                self._note_scale_mark(order, decision.peak_mark, decision.trail_armed)
            if decision.quantity < 1:
                return
            probe = {
                "symbol": (order.symbol if order is not None else None) or (pos or {}).get("symbol"),
                "right": (order.right if order is not None else None) or (pos or {}).get("right") or "C",
                "contract": contract or None,
                "expiry": expiry,
                "strike": order.strike if order is not None and order.strike is not None else (pos or {}).get("strike"),
            }
            if self._sell_already_working(probe, str(probe["right"] or "C")):
                return
            if contract:
                seen.add(contract)
            exit_desk = self.second_desk if desk == self.second_desk else "golden_exit"
            scaled = decision.peak_mark is not None
            hard_stop = str(decision.detail or "").startswith("stop loss") and self._uses_gold_exit(desk, order)
            if hard_stop and self._hard_stop_timed_out(contract, str((order.created_at if order is not None else "") or "")):
                hard_stop = False
            stop_px = self._gold_stop_price(order, desk, entry, str(expiry or "") or None) if hard_stop else None
            # Rest the stop AT the stop. A limit at a gapped bid fills past it.
            sell_bid = stop_px if stop_px is not None and stop_px > 0 else mark
            exit_row = self._exit_row_for_lot(
                symbol=str(probe["symbol"] or ""),
                right=str(probe["right"] or "C"),
                contract=str(probe["contract"] or "") or None,
                expiry=str(probe["expiry"] or "") or None,
                strike=_f(probe["strike"]),
                bid=sell_bid,
                detail=decision.detail,
                exit_desk=exit_desk,
                sell_qty=decision.quantity if scaled else None,
                scale_rungs=decision.new_rungs if scaled else None,
                peak_mark=decision.peak_mark if scaled else None,
                trail_armed=decision.trail_armed if scaled else False,
                scale_original_qty=original if scaled else None,
            )
            if hard_stop:
                exit_row["hard_stop"] = True
            rows.append(exit_row)

        for order in self.broker.orders:
            if not self._is_position_buy(order) or not self._tracks_exit(order):
                continue
            consider(order, self._position_for_order(order), order.desk or "sure_winner")
        lunch_legs = self._lunch_leg_contracts()
        for pos in self._position_rows():
            if str(pos.get("contract") or "") in lunch_legs:
                continue  # a credit-spread wing: the lunch router owns it, never sell one leg
            order = self._matching_position_buy(pos)
            if order is not None and not (order.desk == "webull_import" and not self._tracks_exit(order)):
                continue
            # A buy restored from Webull history with no desk is managed like
            # any other live long the ledger cannot place.
            consider(None, pos, self._desk_for_position(pos))
        return rows

    def _legacy_close_rows(self) -> list[dict[str, Any]]:
        """Sell or cancel pre-gold-card positions when the switch is on.

        These are not tied to 15:45. Turning the switch on closes them on the
        next sync, including the 10/16 and 11/20 sandbox lots.
        """
        if not self.close_legacy_positions:
            return []
        rows: list[dict[str, Any]] = []
        for order in self.broker.orders:
            if order.action != "BUY" or not self._tracks_exit(order):
                continue
            if str((order.meta or {}).get("golden_kind") or "") == "sure_winner_gold":
                continue
            if self._is_position_buy(order) and self._held_qty(order) <= 0:
                continue
            if not self._is_position_buy(order) and not self._is_working_buy(order):
                continue
            probe = {
                "symbol": order.symbol,
                "right": order.right,
                "contract": order.contract,
                "expiry": order.expiry,
                "strike": order.strike,
            }
            if self._sell_already_working(probe, order.right or "C"):
                continue
            detail = (
                "close legacy non-golden position"
                if self._is_position_buy(order)
                else "cancel legacy unfilled order"
            )
            rows.append(
                {
                    **probe,
                    "headline": f"SELL NOW {order.symbol}",
                    "detail": detail,
                    "bid": FLATTEN_LIMIT,
                }
            )
        return rows

    def _flatten_when_signal_leaves(self, now: datetime | None) -> list[dict[str, Any]]:
        """Flatten Sure Winner same-day lots at 2:30 PM CT, and challenge at 15:45 ET.

        Sure Winner weeklies stay open overnight. Challenge 1 DTE still leaves
        at 15:45 ET so a short-dated hold does not gap. Unfilled DAY limits are
        cancelled at 15:45 ET. Nothing is sent outside the option session.
        """
        if not option_session_open(now):
            return []
        # Diamond and Sniper flat at 10:30 CT. Gold's 2:30 PM clock must not
        # gate that pass — it used to return here until 14:30 and the 10:30
        # lots never saw a sell.
        desk_flat_due = past_gold_flatten(now, "10:30")
        gold_due = past_gold_flatten(now, self._gold_spec().flatten_ct)
        desk_due = past_odte_flatten(now)
        if not desk_flat_due and not gold_due and not desk_due:
            return []
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        resting = [
            o
            for o in self.broker.orders
            if self._tracks_exit(o) and (self._is_position_buy(o) or self._is_working_buy(o))
        ]
        for order in resting:
            probe = {
                "symbol": order.symbol,
                "right": order.right,
                "contract": order.contract,
                "expiry": order.expiry,
                "strike": order.strike,
            }
            # Unfilled DAY orders are pulled at the close even when the option
            # itself is a weekly. Filled weeklies and 2DTEs stay open.
            if self._is_working_buy(order):
                if not desk_due:
                    continue
            elif not self._lot_flattens(order.desk, order.expiry, now):
                continue
            elif self._held_qty(order) <= 0:
                continue
            if self._flatten_sell_is_fresh(probe, order.right or "C", now):
                continue
            contract = str(order.contract or "")
            if contract:
                seen.add(contract)
            exit_desk = self.second_desk if order.desk == self.second_desk else "golden_exit"
            kind = str((order.meta or {}).get("golden_kind") or "")
            if str(order.desk or "") == "afternoon_puts" or kind == "afternoon_puts":
                detail = "flatten 2:45 PM CT"
            elif str(order.desk or "") in {"diamond", "sniper"} or kind in {"diamond", "sniper"}:
                detail = "flatten 10:30 CT"
            elif order.desk == self.second_desk and not expiry_is_today(order.expiry, now):
                detail = "challenge 0–1DTE time-stop — flatten by 15:45 ET"
            elif order.desk != self.second_desk and expiry_is_today(order.expiry, now):
                detail = (
                    "0DTE time-stop — flatten by 2:30 PM CT "
                    "(open golden contract left the board)"
                )
            else:
                detail = "0DTE time-stop — flatten by 2:30 PM CT (open position)"
            mark = self._lot_mark(self._position_for_order(order))
            rows.append(
                self._exit_row_for_lot(
                    symbol=order.symbol,
                    right=str(order.right or "C"),
                    contract=order.contract,
                    expiry=order.expiry,
                    strike=order.strike,
                    bid=mark,
                    detail=detail,
                    exit_desk=exit_desk,
                )
            )
        for pos in self._position_rows():
            contract = str(pos.get("contract") or "")
            if contract and contract in seen:
                continue
            order = self._matching_position_buy(pos)
            if order is not None:
                # Tracked lots were handled above. Legacy golden-flow stays
                # unless the mass-close switch is on.
                continue
            desk = self._desk_for_position(pos)
            expiry = str(pos.get("expiry") or "")
            if not self._lot_flattens(desk, expiry, now):
                continue
            right = str(pos.get("right") or "C")
            if self._flatten_sell_is_fresh(pos, right, now):
                continue
            if contract:
                seen.add(contract)
            exit_desk = self.second_desk if desk == self.second_desk else "golden_exit"
            if desk == self.second_desk and not expiry_is_today(expiry, now):
                detail = "challenge 0–1DTE time-stop — flatten by 15:45 ET"
            else:
                detail = "0DTE time-stop — flatten by 2:30 PM CT (open position)"
            rows.append(
                self._exit_row_for_lot(
                    symbol=str(pos.get("symbol") or ""),
                    right=right,
                    contract=contract or None,
                    expiry=expiry or None,
                    strike=_f(pos.get("strike")),
                    bid=self._lot_mark(pos),
                    detail=detail,
                    exit_desk=exit_desk,
                )
            )
        return rows

    @staticmethod
    def _order_key(row: dict[str, Any], right: str, action: str) -> str:
        contract = str(row.get("contract") or "")
        if contract:
            return f"{action}|occ:{contract}"
        return (
            f"{action}|{str(row.get('symbol') or '').upper()}|{right}|"
            f"{row.get('expiry')}|{row.get('strike')}"
        )

    def _entry_limit(self, desk: str, row: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Daily loss limit or kill switch for a new paper entry on this desk."""
        from odte_scanner.trading import risk_controls as rc_mod

        try:
            kind = None
            if isinstance(row, dict):
                try:
                    kind = golden_signal_kind(row)
                except Exception:  # noqa: BLE001
                    kind = None
            stamp = (self._now or datetime.now(timezone.utc)).replace(second=0, microsecond=0)
            key = (len(self.broker.orders), stamp.isoformat())
            if getattr(self, "_tally_key", None) != key:
                self._tally = rc_mod.daily_tally(self.broker.orders, self._now)
                self._tally_key = key
            block = rc_mod.entry_block(
                desk, orders=None, now=self._now, controls=self.risk_controls, kind=kind, tally=self._tally
            )
        except Exception as exc:  # noqa: BLE001
            # Gold Setup fails closed: if its loser/loss limit cannot be read, no new paper
            # entry. (Dec 11 review: the limit was bypassed on 27 of 34 days.) Other desks keep
            # the old fail-open behavior so Sniper paper, which feeds the live mirror, is untouched.
            try:
                is_gold = rc_mod.desk_tier(desk, golden_signal_kind(row) if isinstance(row, dict) else None) == "gold"
            except Exception:  # noqa: BLE001
                is_gold = str(desk) in {"sure_winner", "golden_flow"}
            if is_gold:
                logger.warning("daily limit check failed (Gold Setup entry blocked): %s", exc)
                return {
                    "scope": "gold",
                    "reason": "daily limit check failed, entry blocked (fail closed)",
                    "short": "daily limit check unavailable",
                }
            logger.warning("daily limit check failed (entry allowed): %s", exc)
            return None
        if block is None:
            return None
        self.last_limit_block = block
        try:
            message = rc_mod.limit_alerts_due(block, day=self._tally.get("day") or "")
            if message:
                from odte_scanner.alerts.telegram import send_telegram_text

                send_telegram_text(message)
        except Exception as exc:  # noqa: BLE001
            logger.info("daily limit alert not sent: %s", exc)
        return block

    def _note_filtered(self, row: dict[str, Any], reason: str) -> None:
        if len(self.filtered) >= 80:
            return
        self.filtered.append(
            {
                "symbol": str(row.get("symbol") or "").upper(),
                "reason": reason,
                "tier": row.get("confidence_tier") or row.get("tier") or row.get("color"),
            }
        )

    def _paper_entry_qty(
        self,
        row: dict[str, Any],
        desk: str,
        second: bool,
        limit_price: float | None,
    ) -> int:
        """Contracts for a new paper buy.

        With no risk cap, every desk stays on ``max_contracts`` (the 1-lot
        default). A cap raises Sure Winner to 3 and Challenge to 2 when the
        next contract still fits. Lottery and the other desks stay put.
        Same-day expiry stays 1 contract and flattens on the clock.
        """
        desk_l = str(desk or "").lower()
        if desk_l == "afternoon_puts":
            return 1
        from odte_scanner.trading.risk_controls import risk_sized_qty

        sized = risk_sized_qty(
            self.risk_controls,
            premium=_f(limit_price),
            stop_pct=self.planned_stop_pct(desk_l, row.get("expiry"), row),
        )
        if sized is not None:
            return sized
        if self.max_risk_per_trade_usd is None:
            return self.max_contracts
        if second or desk_l in {self.second_desk, "challenge"}:
            cap = self.challenge_max_contracts
        elif desk_l == "sure_winner":
            cap = self.sure_winner_max_contracts
        else:
            return self.max_contracts
        if expiry_is_today(row.get("expiry"), self._now):
            return 1
        premium = _f(limit_price)
        if premium is None or premium <= 0:
            return 1
        risk = float(self.max_risk_per_trade_usd)
        qty = 1
        while qty < cap and (qty + 1) * premium * 100.0 <= risk + 1e-6:
            qty += 1
        return qty

    def _is_challenge_desk(self, desk: str, second: bool = False) -> bool:
        if str(desk or "").lower() == "challenge":
            return True
        return bool(second and self.second_desk == "challenge")

    def _maybe_challenge_entry_alert(self, intent: WebullOrderIntent | None) -> WebullOrderIntent | None:
        """Telegram when a challenge paper buy is actually staged. Exits use the exit alerter."""
        if intent is None or str(getattr(intent, "desk", "") or "") != "challenge":
            return intent
        if not self.challenge_paper:
            return intent
        if str(getattr(intent, "status", "") or "") not in {"submitted", "filled", "partial", "dry_run", "deferred"}:
            return intent
        try:
            from odte_scanner.alerts.exits import notify_challenge_entry

            notify_challenge_entry(intent)
        except Exception as exc:  # noqa: BLE001
            logger.info("challenge entry alert not sent: %s", exc)
        return intent

    def _challenge_buy_rows(self, challenge: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Rows this sync may buy.

        ``paper_orders`` (set by the snapshot) is the journal's open flips.
        Older callers that only pass ``entry`` still work when the flag is on.
        The flag off means no new challenge buy, even if the board shows ENTRY.
        """
        if not isinstance(challenge, dict):
            return []
        if "paper_orders" in challenge:
            pending = [row for row in (challenge.get("paper_orders") or []) if isinstance(row, dict)]
            has_work = bool(pending) or any(
                isinstance(row, dict) for row in (challenge.get("entry") or [])
            )
        else:
            pending = [
                row
                for row in list(challenge.get("entry") or [])
                + [
                    ticket
                    for ticket in (challenge.get("tickets") or [])
                    if isinstance(ticket, dict) and str(ticket.get("action") or "").upper() == "ENTRY"
                ]
                if isinstance(row, dict)
            ]
            has_work = bool(pending)
        if not self.challenge_paper:
            if has_work:
                self._note_filtered(
                    {"symbol": "CHALLENGE"},
                    "challenge paper is off (set live_trading.challenge_paper or CHALLENGE_PAPER=1)",
                )
            return []
        if not bool(getattr(self.broker, "paper", False)) or not bool(getattr(self.broker, "sandbox", False)):
            self._note_filtered({"symbol": "CHALLENGE"}, "challenge orders are paper sandbox only")
            return []
        return pending

    def _route_buy(
        self,
        *,
        desk: str,
        row: dict[str, Any],
        right: str = "C",
        price_key: str = "ask",
    ) -> WebullOrderIntent | None:
        route_started = _now_iso()
        row = _with_occ(row)
        right = str(row.get("right") or right or "C").upper()
        if right in {"PUT", "P"}:
            right = "P"
        elif right in {"CALL", "C"}:
            right = "C"
        sym = str(row.get("symbol") or "").upper()
        if not sym:
            return None
        # Challenge buys are opt-in and sandbox-only. Checked before the quote
        # fetch so an off desk does not spend an HTTP call. Exits do not use this.
        if self._is_challenge_desk(desk, bool(self.golden_only and desk == self.second_desk)):
            if not self.challenge_paper:
                self._note_filtered(
                    row,
                    "challenge paper is off (set live_trading.challenge_paper or CHALLENGE_PAPER=1)",
                )
                return None
            if not bool(getattr(self.broker, "paper", False)) or not bool(getattr(self.broker, "sandbox", False)):
                self._note_filtered(row, "challenge orders are paper sandbox only")
                return None
        from odte_scanner.alerts.dispatcher import contract_expired_for_card

        # Never buy a contract that already expired before this card's session.
        # Compared to the card's day, not the wall clock, so historical test
        # fixtures (and replay) still route.
        if contract_expired_for_card(row):
            self._note_filtered(row, "expired contract — not ordered")
            return None
        if desk in _HOT_KINDS and not row.get("replaces"):
            # Before the quote fetch: an already-routed signal costs no HTTP call.
            # One signal is one entry. When spot moves, the board picks the next
            # strike, and a contract-only check would buy that strike too.
            if self._signal_already_routed(desk, sym, right, row):
                return None
            contract_early = str(row.get("contract") or "")
            if contract_early and self._already_open(sym, desk, right, contract_early):
                return None
        if sym != "SPX":
            from odte_scanner.options.contract_quote import refresh_traded_quote

            refresh_traded_quote(row)
        quote_ready = _now_iso()
        limit = self._entry_limit(desk, row)
        if limit is not None:
            # Entries only. The signal alert still goes out, labeled skipped.
            row["paper_entry_skipped"] = limit["reason"]
            self._note_filtered(row, f"paper entry skipped — {limit['reason']}")
            return None
        if not self._edge_allows_buy(desk):
            self._note_filtered(row, "edge gate: live route empty")
            return None
        blocked = entry_block_reason(row.get("expiry"), self._now, dte=_i(row.get("dte")))
        preopen = blocked == BEFORE_OPEN_REASON
        if blocked and not preopen:
            self._note_filtered(row, blocked)
            return None
        kind = golden_signal_kind(row)
        second = bool(self.golden_only and desk == self.second_desk)
        if second:
            account_2 = str(getattr(self.broker, "account_id_2", "") or "").strip()
            if not account_2:
                self._note_filtered(row, "WEBULL_ACCOUNT_ID_2 is not set")
                return None
            if account_2.upper() == "DEA32RD3":
                self._note_filtered(
                    row,
                    "WEBULL_ACCOUNT_ID_2 is the account number, not the internal account_id",
                )
                return None
            ready_row, missing = _row_has_option_fields(row, price_key, "ask", "mid", "mark", "chase_limit")
            if not ready_row:
                self._note_filtered(row, missing)
                return None
            kind = None
        elif self.golden_only:
            if kind is None:
                self._note_filtered(row, "not a golden signal")
                return None
            if kind == "diamond":
                if sym == "SPX" or row.get("webull") is False:
                    self._note_filtered(row, "SPX diamond is not a Webull order")
                    return None
                desk = "diamond"
            elif kind == "sniper":
                if sym == "SPX" or row.get("webull") is False:
                    self._note_filtered(row, "SPX sniper is not a Webull order")
                    return None
                desk = "sniper"
            elif kind == "afternoon_puts":
                if sym == "SPX" or row.get("webull") is False:
                    self._note_filtered(row, "SPX afternoon puts is not a Webull order")
                    return None
                desk = "afternoon_puts"
            else:
                desk = "sure_winner" if kind == "sure_winner_gold" else "golden_flow"
            if kind == "sure_winner_gold" and self._symbol_has_unfilled_golden(sym):
                self._note_filtered(row, "golden working buy already open for this symbol")
                return None
            ready_row, missing = _row_has_option_fields(row, price_key, "ask", "mid", "mark", "chase_limit")
            if not ready_row:
                self._note_filtered(row, missing)
                return None
        if desk in self.alerts_only_desks:
            # The signal alert is sent by the dispatcher either way; this only skips the order.
            row["paper_entry_skipped"] = "alerts only, no paper order"
            self._note_filtered(row, f"{desk} is alerts-only: no paper order")
            return None
        if not self.desks.get(desk, False):
            return None
        contract_id = str(row.get("contract") or "")
        if contract_id and contract_id in self._closed_contracts:
            return None
        if self._already_open(sym, desk, right, contract_id or None):
            return None
        if kind in {"diamond", "sniper", "afternoon_puts"} and self._entry_chase_abandoned(sym, contract_id, desk):
            self._note_filtered(row, "chase stopped — not reopened")
            return None

        explicit_limit = _f(row.get("chase_limit"))
        live_ask = _f(row.get("live_ask")) or _f(row.get(price_key) or row.get("ask") or row.get("mid") or row.get("mark"))
        live_bid = _f(row.get("live_bid")) or _f(row.get("bid"))
        if explicit_limit is not None and explicit_limit > 0:
            limit_for_size = normalize_option_limit(
                explicit_limit,
                side="BUY",
                cap=live_ask if live_ask is not None and live_ask > 0 else None,
            )
        elif live_ask is not None and live_ask > 0:
            limit_for_size = initial_buy_limit(live_bid, live_ask)
        else:
            limit_for_size = None
        quantity = self._paper_entry_qty(row, desk, second, limit_for_size)
        if self._is_challenge_desk(desk, second):
            stamped = _i(row.get("contracts_for_bankroll"))
            if stamped is not None and stamped >= 1:
                quantity = stamped
            quantity = max(1, min(2, self.challenge_max_contracts, int(quantity)))
            if expiry_is_today(row.get("expiry"), self._now):
                quantity = 1

        ok, why = (True, "gate off")
        if self.golden_only and kind:
            ok, why = True, f"golden gate: {kind}"
        elif second:
            ok, why = True, "second desk sleeve"
        elif self.require_perfect_hist:
            ok, why = clears_perfect_hist_win(
                row,
                min_pct=self.min_hist_win_pct,
                min_samples=self.min_hist_win_samples,
            )
        if not ok:
            intent = self.broker.stage(
                desk=desk,
                action="BUY",
                symbol=sym,
                right=right,
                contract=str(row.get("contract") or "") or None,
                expiry=str(row.get("expiry") or "") or None,
                strike=_f(row.get("strike")),
                quantity=quantity,
                limit_price=limit_for_size,
                reason=str(row.get("detail") or row.get("headline") or row.get("thesis") or ""),
                hist_win_pct=_f(row.get("hist_win_pct") if row.get("hist_win_pct") is not None else row.get("win_pct")),
                hist_samples=_i(row.get("hist_samples") or row.get("win_samples") or row.get("hist_win_samples")),
                meta={"gate": "blocked", "gate_reason": why},
            )
            intent.status = "skipped"
            intent.error = f"100% hist-win gate: {why}"
            intent.updated_at = intent.created_at
            self.broker.save()
            return intent

        intent = self.broker.stage(
            desk=desk,
            action="BUY",
            symbol=sym,
            right=right,
            contract=str(row.get("contract") or "") or None,
            expiry=str(row.get("expiry") or "") or None,
            strike=_f(row.get("strike")),
            quantity=quantity,
            limit_price=limit_for_size,
            reason=str(row.get("detail") or row.get("headline") or row.get("thesis") or why),
            hist_win_pct=_f(row.get("hist_win_pct") if row.get("hist_win_pct") is not None else row.get("win_pct")),
            hist_samples=_i(row.get("hist_samples") or row.get("win_samples") or row.get("hist_win_samples")),
            meta={
                "gate": "passed",
                "gate_reason": why,
                "golden_kind": kind,
                "original_qty": quantity,
                **({"ask_cap": live_ask} if live_ask else {}),
                **({"account_id": str(self.broker.account_id_2)} if second else {}),
                **self._exit_plan_meta(row),
                **(
                    {"gold_exit": True, "diamond_flat_ct": "10:30"}
                    if kind == "diamond"
                    else (
                        {"gold_exit": True, "sniper_flat_ct": "10:30"}
                        if kind == "sniper"
                        else (
                            {"gold_exit": True, "afternoon_flat_ct": "14:45"}
                            if kind == "afternoon_puts"
                            else (self._gold_order_plan(row) if kind and not second else {})
                        )
                    )
                ),
            },
            )
        if kind in {"sniper", "diamond", "afternoon_puts"}:
            # The baseline is the live ask of this contract, never the limit.
            # A chase replacement keeps the baseline it already froze.
            passed = _f(row.get("signal_ask"))
            quoted = _f(row.get("live_ask")) or _f(row.get("ask"))
            if row.get("signal_ask_live") and passed is not None and passed > 0:
                intent.meta["signal_ask"] = passed
                intent.meta["signal_ask_live"] = True
            elif quoted is not None and quoted > 0:
                intent.meta["signal_ask"] = quoted
                if row.get("quote_source") in {"tradier", "polygon"} or row.get("live_ask") not in (None, "", 0):
                    intent.meta["signal_ask_live"] = True
            started = str(row.get("chase_started_at") or intent.created_at or "")
            if started:
                intent.meta["chase_started_at"] = started
            replaces = str(row.get("replaces") or "")
            if replaces:
                intent.meta["replaces"] = replaces
            count = _i(row.get("reprice_count"))
            if count:
                intent.meta["reprice_count"] = count
        for src, dst in (
            ("detected_at", "detected_at"),
            ("at_ct", "signal_at_ct"),
            ("day_cst", "signal_day"),
            ("cycle_started_at", "cycle_started_at"),
            ("boards_ready_at", "boards_ready_at"),
        ):
            value = row.get(src)
            if value and not intent.meta.get(dst):
                intent.meta[dst] = str(value)
        if kind in _HOT_KINDS and not intent.meta.get("signal_day"):
            intent.meta["signal_day"] = self._signal_day(row)
        # This order's own route timing (a chase replacement gets fresh ones).
        intent.meta["route_started_at"] = route_started
        intent.meta["quote_ready_at"] = quote_ready
        try:
            intent.meta["planned_stop_pct"] = self.planned_stop_pct(desk, intent.expiry, row, intent)
            if self.risk_controls.dollar_stop_enabled:
                intent.meta["dollar_stop_usd"] = self.risk_controls.dollar_stop_usd
        except Exception as exc:  # noqa: BLE001
            logger.debug("planned stop not stamped: %s", exc)
        ready, missing = _option_order_ready(intent)
        if not ready:
            intent.status = "skipped"
            intent.error = missing
            intent.updated_at = intent.created_at
            self.broker.save()
            return intent
        if preopen:
            return self._maybe_challenge_entry_alert(self._defer_until_open(intent))
        return self._maybe_challenge_entry_alert(self._submit_broker(intent))

    def _gold_order_plan(self, row: dict[str, Any]) -> dict[str, Any]:
        """Store the config exit text on the buy. The engine does not parse it."""
        spec = self._gold_spec()
        dte = _i(row.get("dte"))
        same = expiry_is_today(row.get("expiry"), self._now) or dte == 0
        return {
            "exit_plan": gold_exit_plan_text(spec, dte=dte, same_day=same)[:320],
            "gold_exit": True,
        }

    @staticmethod
    def _exit_plan_meta(row: dict[str, Any]) -> dict[str, Any]:
        """Percents the exit engine needs after the entry card leaves the board."""
        meta: dict[str, Any] = {}
        plan = str(row.get("exit_plan") or "").strip()
        if plan:
            meta["exit_plan"] = plan[:320]
        tp = _f(row.get("take_profit_pct"))
        if tp is None:
            tp = _f(row.get("target_profit_pct"))
        sl = _f(row.get("stop_loss_pct"))
        if tp is not None:
            meta["take_profit_pct"] = tp
        if sl is not None:
            meta["stop_loss_pct"] = sl
        return meta

    def _defer_until_open(self, intent: WebullOrderIntent) -> WebullOrderIntent:
        """Keep one order id for a pre-open signal. The open sync submits it."""
        intent.status = "deferred"
        intent.error = "queued until 09:30 ET"
        intent.meta["queued_for_open"] = True
        intent.meta["retryable"] = True
        intent.meta["fill_state"] = "deferred"
        intent.updated_at = intent.created_at
        self.broker.save()
        return intent

    def _safe_exit(self, row: dict[str, Any]) -> WebullOrderIntent | None:
        """One bad row must not stop the exits behind it."""
        try:
            return self._route_exit_row(row)
        except Exception as exc:  # noqa: BLE001
            logger.exception("exit route failed for %s %s: %s", row.get("symbol"), row.get("contract"), exc)
            return None

    def _route_exit_row(self, row: dict[str, Any]) -> WebullOrderIntent | None:
        right = str(row.get("right") or "C").upper()
        if right not in {"C", "P"}:
            right = "C"
        desk = str(row.get("exit_desk") or "golden_exit")
        return self._route_sell(desk=desk, row=row, right=right)

    def _route_sell(
        self,
        *,
        desk: str,
        row: dict[str, Any],
        right: str = "C",
    ) -> WebullOrderIntent | None:
        row = _with_occ(row)
        right = str(row.get("right") or right or "C").upper()
        if right in {"PUT", "P"}:
            right = "P"
        elif right in {"CALL", "C"}:
            right = "C"
        sym = str(row.get("symbol") or "").upper()
        if not sym:
            return None
        kind = golden_signal_kind(row)
        opened: WebullOrderIntent | None = None
        position: dict[str, Any] | None = None
        limit_price = _f(row.get("bid") or row.get("ask") or row.get("mid") or row.get("mark"))
        limit_source = "row"
        quantity = self.max_contracts
        contract = str(row.get("contract") or "") or None
        expiry = str(row.get("expiry") or "") or None
        strike = _f(row.get("strike"))
        second = bool(self.golden_only and desk == self.second_desk)
        exit_kind: str | None = None
        if self.golden_only:
            # Gold on the sell row is not required. Close the ledger fill or
            # any sandbox long in this contract. A nearby strike stays open.
            if second:
                opened = self._golden_buy_matching(row, right, self._open_desk_buys(self.second_desk))
                working = self._golden_buy_matching(row, right, self._working_desk_buys(self.second_desk))
            else:
                opened = self._find_open_golden(row, right)
                working = self._find_working_golden(row, right)
            if opened is None:
                opened = self._find_open_long(row, right)
            if opened is None:
                position = self._open_position(row, right)
            if opened is None and position is None:
                if working is not None:
                    return self._cancel_unfilled(working, row)
                self._note_filtered(row, "sell only closes an open sandbox long")
                return None
            if self._sell_already_working(row, right):
                return None
            if self._sell_reject_storm(contract or str(getattr(opened, "contract", "") or "")):
                self._note_filtered(row, "exit paused: Webull keeps rejecting this close as no long to sell")
                return None
            if position is None and opened is not None:
                position = self._position_for_order(opened)
            if opened is not None:
                # The sell follows the book that holds the long.
                second = opened.desk == self.second_desk
                if second:
                    desk = self.second_desk
            elif position is not None and self._desk_for_position(position) == self.second_desk:
                second = True
                desk = self.second_desk
            if position is not None and _f(row.get("bid") or row.get("mark")) is None:
                mark = self._lot_mark(position)
                if mark is not None:
                    row = dict(row)
                    row["bid"] = mark
            limit_price, limit_source = _exit_limit(row, opened)
            if limit_price is None:
                self._note_filtered(row, limit_source)
                return None
            if self._positions_by_contract is not None and position is None and opened is not None:
                # The account snapshot is the source of the long. A ledger fill
                # the sandbox does not hold must not be sold into a short.
                if self._open_position(
                    {
                        "symbol": opened.symbol,
                        "right": opened.right,
                        "contract": opened.contract,
                        "expiry": opened.expiry,
                        "strike": opened.strike,
                    },
                    str(opened.right or right),
                ) is None and self._held_qty(opened) <= 0:
                    self._note_filtered(row, "no long to close — refusing a short")
                    return None
            if opened is not None:
                # The fill has to be the option we bought, not a nearby strike on the sell row.
                contract = str(opened.contract or row.get("contract") or "") or None
                expiry = str(opened.expiry or row.get("expiry") or "") or None
                strike = opened.strike if opened.strike is not None else strike
                right = str(opened.right or right or "C").upper()
                held = self._held_qty(opened)
                if held <= 0:
                    self._note_filtered(row, "sandbox position is already flat")
                    return None
                quantity = max(1, int(opened.quantity or self.max_contracts))
                if held >= 1:
                    quantity = max(1, int(held))
                sym = opened.symbol or sym
            else:
                contract = str((position or {}).get("contract") or row.get("contract") or "") or None
                expiry = str((position or {}).get("expiry") or row.get("expiry") or "") or None
                pos_strike = _f((position or {}).get("strike"))
                strike = pos_strike if pos_strike is not None else strike
                right = str((position or {}).get("right") or right or "C").upper()
                held = float((position or {}).get("quantity") or 0)
                if held <= 0:
                    self._note_filtered(row, "sandbox position is already flat")
                    return None
                quantity = max(1, int(held))
                sym = str((position or {}).get("symbol") or sym)
                exit_kind = "position_exit"
            requested = _i(row.get("sell_qty"))
            if requested is not None and requested >= 1:
                quantity = max(1, min(int(quantity), int(requested)))
            if not second:
                desk = "golden_exit"
        elif not self.desks.get(desk, False):
            return None
        account_id = ""
        if second:
            if opened is not None:
                account_id = str((opened.meta or {}).get("account_id") or "")
            if not account_id and position is not None:
                account_id = str(position.get("account_id") or "")
            if not account_id:
                account_id = str(getattr(self.broker, "account_id_2", "") or "")
        escalation = 0
        if self.golden_only and contract:
            escalation = self._escalation_level(contract, opened)
            if escalation >= 2:
                limit_price, limit_source = FLATTEN_LIMIT, "escalated_floor"
            elif escalation == 1:
                bid = self._lot_mark(position)
                if bid is not None and bid > 0 and (limit_price is None or bid < float(limit_price)):
                    limit_price, limit_source = bid, "escalated_bid"
        entry_price = _f(opened.fill_price) if opened is not None else None
        if entry_price is None and position is not None:
            entry_price = _f(position.get("cost"))
        exit_tier = None
        entry_at = None
        if opened is not None:
            kind_name = str((opened.meta or {}).get("golden_kind") or "")
            if kind_name == "diamond" or str(opened.desk or "") == "diamond":
                exit_tier = "diamond"
            elif kind_name == "sniper" or str(opened.desk or "") == "sniper":
                exit_tier = "sniper"
            elif kind_name == "afternoon_puts" or str(opened.desk or "") == "afternoon_puts":
                exit_tier = "afternoon"
            elif kind_name in {"sure_winner_gold", "sure_winner"} or str(opened.desk or "") == "sure_winner":
                exit_tier = "gold"
            elif str(opened.desk or "") == "challenge":
                exit_tier = "challenge"
            elif str(opened.desk or "") == "weekly":
                exit_tier = "weekly"
            elif str(opened.desk or "") == "swing":
                exit_tier = "swing"
            entry_at = opened.created_at or opened.updated_at
        intent = self.broker.stage(
            desk=desk,
            action="SELL",
            symbol=sym,
            right=right,
            contract=contract,
            expiry=expiry,
            strike=strike,
            quantity=quantity,
            limit_price=limit_price,
            reason=str(row.get("detail") or row.get("headline") or row.get("exit_plan") or "SELL/EXIT"),
            hist_win_pct=_f(row.get("hist_win_pct") if row.get("hist_win_pct") is not None else row.get("win_pct")),
            hist_samples=_i(row.get("hist_samples") or row.get("win_samples")),
            meta={
                "gate": "exit",
                "gate_reason": "exit signals bypass entry hist gate",
                "golden_kind": None if second else (exit_kind or ("golden_exit" if self.golden_only else kind)),
                "limit_source": limit_source,
                "closes_order_id": opened.id if opened is not None else None,
                **({"entry_price": entry_price} if entry_price is not None else {}),
                **({"entry_at": entry_at} if entry_at else {}),
                **({"exit_tier": exit_tier} if exit_tier else {}),
                **({"exit_clock": self._now.isoformat()} if self._now is not None else {}),
                **({"hard_stop": True} if row.get("hard_stop") and not escalation else {}),
                **({"escalation": escalation} if escalation else {}),
                **({"sell_qty": int(row["sell_qty"])} if row.get("sell_qty") is not None else {}),
                **({"scale_rungs": list(row.get("scale_rungs") or [])} if row.get("scale_rungs") else {}),
                **({"account_id": account_id} if account_id else {}),
                **(
                    {"position_id": str(position.get("position_id"))}
                    if position is not None and position.get("position_id")
                    else {}
                ),
            },
        )
        ready, missing = _option_order_ready(intent)
        if not ready:
            intent.status = "skipped"
            intent.error = missing
            intent.updated_at = intent.created_at
            self.broker.save()
            return intent
        sold = self.broker.submit(intent)
        if sold.status == "rejected":
            try:
                self._after_sell_reject(sold, opened)
            except Exception as exc:  # noqa: BLE001
                logger.warning("sell reject follow-up failed for %s: %s", sold.id, exc)
        # A partial *entry* still has a resting buy. Scaling a full entry down
        # also leaves the ledger buy marked partial (position qty < original).
        # That runner has to stay open, so only cancel when this sell is the
        # whole remaining lot and it is not a scale slice.
        closes_all = True
        if opened is not None:
            still_held = self._held_qty(opened)
            closes_all = int(quantity) + 1e-9 >= still_held
        if (
            opened is not None
            and opened.status == "partial"
            and sold.status in {"dry_run", "submitted", "staged"}
            and closes_all
            and row.get("sell_qty") is None
        ):
            self.broker.cancel(opened)
        if opened is not None and sold.status in {"dry_run", "submitted", "staged", "filled", "partial"}:
            self._commit_scale_exit(opened, row)
        return sold

    ESCALATION_KINDS = {"held", "other"}

    def _escalation_level(self, contract: str, opened: WebullOrderIntent | None) -> int:
        """Rejected sells on this contract while the long was still held.

        0 = normal limit, 1 = re-price to the bid, 2+ = Limit $0.01 (marketable;
        fills at the bid). Counted since the buy that opened the lot.
        """
        since = str((opened.created_at if opened is not None else "") or "")
        count = 0
        for order in self.broker.orders:
            if order.action != "SELL" or str(order.contract or "") != contract:
                continue
            if not _follows_open(order, since):
                continue
            if order.status == "cancelled":
                # A working sell cancelled because the bid ran under it also
                # escalates. Nov 17 JPM: eight cancel/replace rounds at each
                # new bid while the premium slid from $0.30 to $0.09.
                if str((order.meta or {}).get("cancel_reason") or "").startswith("stale working sell"):
                    count += 1
                continue
            if order.status != "rejected":
                continue
            kind = str((order.meta or {}).get("reject_kind") or "")
            if not kind:
                from odte_scanner.trading.webull import parse_webull_error

                kind = reject_kind(parse_webull_error(order.error)[0])
            if kind in self.ESCALATION_KINDS:
                count += 1
        return count

    def _after_sell_reject(self, sell: WebullOrderIntent, opened: WebullOrderIntent | None) -> None:
        """Re-check the position after a rejected sell and record the next step."""
        code = (sell.meta or {}).get("reject_code")
        kind = str((sell.meta or {}).get("reject_kind") or reject_kind(code))
        if kind == "tick":
            kind = "other"
        if opened is not None and self._afternoon_scope(opened):
            text = (sell.meta or {}).get("reject_reason") or sell.error
            if is_flat_reject(code, text) or contract_expired(sell.expiry, self._now):
                # Webull says there is no long to close (Nov 20 "close intent
                # mismatch"), or the 0DTE already expired (Nov 19). A retry at
                # Limit $0.01 can't fill. Stop sending closes for this lot.
                now_iso = (self._now or datetime.now(timezone.utc)).isoformat()
                sell.meta["reject_kind"] = "no_position"
                sell.meta["next_step"] = "Webull shows no long for this Afternoon Puts lot — not retried"
                opened.meta["position_gone"] = True
                opened.meta["position_gone_at"] = now_iso
                opened.meta["position_gone_reason"] = str(code or text or "expired contract")[:160]
                logger.warning(
                    "afternoon puts close rejected as flat for %s %s (%s); lot marked gone",
                    opened.id,
                    opened.contract,
                    code or "expired",
                )
                self.broker.save()
                return
        positions = self._managed_positions()
        if positions is not None:
            self._reconcile_positions(positions)
        probe = {
            "symbol": sell.symbol,
            "right": sell.right,
            "contract": sell.contract,
            "expiry": sell.expiry,
            "strike": sell.strike,
        }
        held_pos = self._open_position(probe, str(sell.right or "C")) if positions is not None else None
        if positions is not None and held_pos is None:
            sell.meta["reject_kind"] = "no_position"
            sell.meta["next_step"] = "Webull shows no position — not retried"
            if opened is not None:
                opened.meta["position_gone"] = True
                opened.meta["position_gone_at"] = (self._now or datetime.now(timezone.utc)).isoformat()
        else:
            sell.meta["reject_kind"] = "held"
            for other in self._resting_sells(probe, str(sell.right or "C")):
                if other is sell:
                    continue
                other.meta["cancel_reason"] = "cleared after a rejected exit — resend at a lower limit"
                self.broker.cancel(other)
            level = self._escalation_level(str(sell.contract or ""), opened)
            sell.meta["next_step"] = "retry at the bid" if level <= 1 else "retry at Limit $0.01"
        self.broker.save()

    def _cancel_unfilled_at_cutoff(self) -> None:
        """Cancel managed unfilled buys at 15:45 ET, including deferred rows with no broker id.

        This does not use the sync budget, so a busy pass still pulls day orders.
        Filled weeklies and legacy golden-flow lots are not in the working set.
        """
        for order in list(self.broker.orders):
            if not self._is_working_buy(order) or not self._tracks_exit(order):
                continue
            reason = "0DTE time-stop — flatten by 15:45 ET"
            order.meta["cancel_reason"] = reason
            self.broker.cancel(order)

    def _cancel_unfilled(self, order: WebullOrderIntent, row: dict[str, Any]) -> WebullOrderIntent:
        """Pull a resting limit. If detail now says it filled, sell that fill instead."""
        reason = str(row.get("detail") or row.get("headline") or row.get("exit_plan") or "cancel unfilled")
        order.meta["cancel_reason"] = reason[:320]
        order.reason = reason[:320]
        result = self.broker.cancel(order)
        if result.status == "cancelled":
            return result
        self.broker.refresh_fill(order)
        if self._is_position_buy(order):
            return self._route_sell(
                desk="golden_exit",
                row=row,
                right=str(order.right or "C"),
            ) or result
        return result

    def _queue_exit_alerts(
        self,
        orders: list[Any],
        now: datetime | None,
        diamond: dict[str, Any] | None,
        sniper: dict[str, Any] | None,
        afternoon: dict[str, Any] | None = None,
    ) -> threading.Thread | None:
        """Send exit Telegram off the order lock. A resting book with no sell is a no-op."""
        interesting = [
            order
            for order in orders
            if str(getattr(order, "action", "") or "").upper() == "SELL"
            and str(getattr(order, "status", "") or "") in {"filled", "partial", "submitted", "rejected"}
        ]
        if not interesting:
            return None

        def _run() -> None:
            try:
                from odte_scanner.alerts.exits import dispatch_exit_alerts

                dispatch_exit_alerts(
                    orders,
                    now=now,
                    diamond=diamond if isinstance(diamond, dict) else None,
                    sniper=sniper if isinstance(sniper, dict) else None,
                    afternoon=afternoon if isinstance(afternoon, dict) else None,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("exit alert dispatch failed: %s", exc)

        thread = threading.Thread(target=_run, name="exit-alerts", daemon=True)
        thread.start()
        self._exit_alert_thread = thread
        return thread

    def sync(
        self,
        *,
        actions: dict[str, Any] | None = None,
        lottery: dict[str, Any] | None = None,
        challenge: dict[str, Any] | None = None,
        sure_winners: dict[str, Any] | None = None,
        option_flow: dict[str, Any] | None = None,
        diamond: dict[str, Any] | None = None,
        sniper: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Route every desk. Shares a lock with the Sniper/Diamond hot path."""
        with self._sync_lock:
            result = self._sync_under_lock(
                actions=actions,
                lottery=lottery,
                challenge=challenge,
                sure_winners=sure_winners,
                option_flow=option_flow,
                diamond=diamond,
                sniper=sniper,
                now=now,
            )
            orders = list(self.broker.orders)
            moment = self._now
        self._queue_exit_alerts(orders, moment, diamond, sniper)
        self._after_paper_sync(sniper=sniper, now=moment)
        return result

    def sync_exits(self, *, now: datetime | None = None, lock_timeout: float = 3.0) -> dict[str, Any]:
        """Exits only: stops, targets, trails, clock flattens, and sell retries.

        Runs on its own 5–10 s loop so a slow focus scan cannot hold a stop or
        a 10:30 flatten. It never opens a position. If the main sync holds the
        lock, this tick is skipped (that sync runs the same exits).
        """
        if not self._sync_lock.acquire(timeout=max(0.0, float(lock_timeout))):
            return {"skipped": "sync busy"}
        try:
            result = self._sync_exits_locked(now)
            orders = list(self.broker.orders)
            moment = self._now
        finally:
            self._sync_lock.release()
        if result.get("sent"):
            self._queue_exit_alerts(orders, moment, None, None)
        self._after_paper_sync(now=moment)
        return result

    def _sync_exits_locked(self, now: datetime | None) -> dict[str, Any]:
        started = time.monotonic()
        sent: list[dict[str, Any]] = []
        self._now = now
        self.broker._session_now = now
        self._closed_contracts = set()
        self.filtered = []
        self._reconcile_broker(now)
        if not self.golden_only:
            return {"sent": sent, "ms": round((time.monotonic() - started) * 1000)}
        self.broker.refresh_working_buys()
        self._reconcile_positions(self._managed_positions())
        session = option_session_open(now)
        if session:
            self._maintain_working_sells()
        if past_odte_flatten(now) and session:
            self._cancel_unfilled_at_cutoff()
        self._stamp_exit_plans(None)

        def take(intent: WebullOrderIntent | None) -> None:
            if intent is None:
                return
            if intent.contract and intent.action == "SELL":
                self._closed_contracts.add(str(intent.contract))
            sent.append(
                {"id": intent.id, "contract": intent.contract, "status": intent.status, "reason": intent.reason}
            )

        budget = max(1, self.max_orders_per_sync)
        for row in self._premium_exit_rows():
            if budget <= 0:
                break
            budget -= 1
            take(self._safe_exit(row))
        # Clock flattens never wait on the budget.
        for row in self._flatten_when_signal_leaves(now):
            take(self._safe_exit(row))
        if session:
            for intent in self._queued_sells(now):
                if contract_expired(intent.expiry, now):
                    intent.meta["cancel_reason"] = "expired contract — not resubmitted"
                    self.broker.cancel(intent)
                    continue
                if (intent.meta or {}).get("retryable") is False:
                    continue
                take(self.broker.submit(intent))
        return {"sent": sent, "ms": round((time.monotonic() - started) * 1000)}

    def sync_hot(
        self,
        *,
        diamond: dict[str, Any] | None = None,
        sniper: dict[str, Any] | None = None,
        afternoon: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Chase and route Sniper, Diamond, and Afternoon Puts. Does not walk the focus board."""
        with self._sync_lock:
            result = self._sync_hot_locked(diamond=diamond, sniper=sniper, afternoon=afternoon, now=now)
            orders = list(self.broker.orders)
            moment = self._now
        self._queue_exit_alerts(orders, moment, diamond, sniper, afternoon)
        self._after_paper_sync(sniper=sniper, now=moment)
        return result

    def _sync_hot_locked(
        self,
        *,
        diamond: dict[str, Any] | None,
        sniper: dict[str, Any] | None,
        now: datetime | None,
        afternoon: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        submitted: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        self.filtered = []
        budget = self.max_orders_per_sync

        def _take(intent: WebullOrderIntent | None, *, count_budget: bool = True) -> None:
            nonlocal budget
            if intent is None:
                return
            row = intent.to_dict()
            if intent.status in ("dry_run", "submitted", "staged", "cancelled", "filled", "partial"):
                submitted.append(row)
                if count_budget:
                    budget -= 1
            else:
                skipped.append(row)
                if count_budget and intent.status in ("rejected", "deferred"):
                    budget -= 1
            if intent.contract and (
                intent.action == "SELL" or (intent.action == "BUY" and intent.status == "cancelled")
            ):
                self._closed_contracts.add(str(intent.contract))

        self._now = now
        self.broker._session_now = now
        self._closed_contracts = set()
        self._reconcile_broker(now)
        try:
            self.broker.refresh_working_buys()
        except Exception as exc:  # noqa: BLE001
            logger.warning("working buy refresh failed: %s", exc)
        try:
            self.broker.refresh_working_sells()
        except Exception as exc:  # noqa: BLE001
            logger.warning("working sell refresh failed: %s", exc)
        self._submit_hot_signals(diamond, sniper, _take, lambda: budget > 0, afternoon=afternoon)
        return {
            "submitted": submitted,
            "skipped": skipped[:40],
            "submitted_n": len(submitted),
            "skipped_n": len(skipped),
            "filtered": self.filtered[:40],
            "recent": self.broker.recent(80),
        }

    def _submit_hot_signals(
        self,
        diamond: dict[str, Any] | None,
        sniper: dict[str, Any] | None,
        take: Callable[..., None],
        budget_left: Callable[[], bool],
        afternoon: dict[str, Any] | None = None,
    ) -> None:
        """Reprice working Sniper/Diamond/Afternoon Puts buys, then route new ones."""
        if not self.golden_only:
            return
        self._chase_working_entries(diamond, sniper, take, afternoon=afternoon)
        from odte_scanner.options.quote_sanity import quote_reject_reason
        from odte_scanner.signals.diamond import DAILY_CAP, PAPER_ONLY_LANE
        from odte_scanner.signals.sniper import DAILY_CAP as SNIPER_CAP

        placed = {"dry_run", "submitted", "staged", "filled", "partial"}
        lane_names = frozenset(PAPER_ONLY_LANE)

        def _paper_lane(row: dict[str, Any]) -> bool:
            # Outside the 3-name cap. A flag on any other symbol does not
            # exempt it; only the published paper lane qualifies.
            return bool(row.get("paper_only_lane")) and str(row.get("symbol") or "").upper() in lane_names

        diamond_buys = 0
        for row in (diamond or {}).get("signals") or []:
            if not isinstance(row, dict) or not row.get("send_order") or _paper_lane(row):
                continue
            if not budget_left() or diamond_buys >= DAILY_CAP:
                continue
            reason = quote_reject_reason(row)
            if reason:
                self._note_filtered(row, reason)
                continue
            intent = self._route_buy(desk="diamond", row=row, right="C")
            take(intent)
            if intent is not None and intent.status in placed:
                diamond_buys += 1

        sniper_buys = 0
        for row in (sniper or {}).get("signals") or []:
            if not isinstance(row, dict) or not row.get("send_order"):
                continue
            if not budget_left() or sniper_buys >= SNIPER_CAP:
                continue
            reason = quote_reject_reason(row)
            if reason:
                self._note_filtered(row, reason)
                continue
            right = str(row.get("right") or "C").upper()[:1]
            if right not in {"C", "P"}:
                right = "C"
            intent = self._route_buy(desk="sniper", row=row, right=right)
            take(intent)
            if intent is not None and intent.status in placed:
                sniper_buys += 1

        from odte_scanner.signals.afternoon_puts import DAILY_CAP as AFTERNOON_CAP

        afternoon_buys = 0
        for row in (afternoon or {}).get("signals") or []:
            if not isinstance(row, dict) or not row.get("send_order"):
                continue
            if not budget_left() or afternoon_buys >= AFTERNOON_CAP:
                continue
            reason = quote_reject_reason(row)
            if reason:
                self._note_filtered(row, reason)
                continue
            intent = self._route_buy(desk="afternoon_puts", row=row, right="P")
            take(intent)
            if intent is not None and intent.status in placed:
                afternoon_buys += 1

        # After the capped desks, so an ANT fill cannot spend a Diamond,
        # Sniper, or Afternoon seat. The Diamond exit plan still applies.
        for row in (diamond or {}).get("signals") or []:
            if not isinstance(row, dict) or not row.get("send_order") or not _paper_lane(row):
                continue
            if not budget_left():
                continue
            reason = quote_reject_reason(row)
            if reason:
                self._note_filtered(row, reason)
                continue
            intent = self._route_buy(desk="diamond", row=row, right="C")
            take(intent)

    @staticmethod
    def _chase_kind(order: WebullOrderIntent) -> str | None:
        kind = str((order.meta or {}).get("golden_kind") or "")
        desk = str(order.desk or "")
        if kind == "sniper" or desk == "sniper":
            return "sniper"
        if kind == "diamond" or desk == "diamond":
            return "diamond"
        if kind == "afternoon_puts" or desk == "afternoon_puts":
            return "afternoon_puts"
        return None

    @staticmethod
    def _chase_age_sec(order: WebullOrderIntent, now: datetime) -> float:
        raw = str((order.meta or {}).get("chase_started_at") or order.created_at or "")
        if not raw:
            return 0.0
        try:
            started = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        moment = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        return (moment.astimezone(timezone.utc) - started.astimezone(timezone.utc)).total_seconds()

    def _hot_quote(
        self,
        order: WebullOrderIntent,
        boards: list[dict[str, Any]],
    ) -> tuple[float | None, float | None]:
        """Live ask and bid of this order's contract. The board is the fallback.

        A card for a different strike is ignored, so the 280 put cannot reprice
        the 277.5 put.
        """
        from odte_scanner.options.contract_quote import fetch_contract_quote

        fresh = fetch_contract_quote(
            {
                "symbol": order.symbol,
                "expiry": order.expiry,
                "strike": order.strike,
                "right": order.right,
                "contract": order.contract,
            }
        )
        if fresh and _f(fresh.get("ask")):
            return _f(fresh.get("ask")), _f(fresh.get("bid"))
        contract = str(order.contract or "")
        sym = str(order.symbol or "").upper()
        right = str(order.right or "C").upper()[:1]
        strike = _f(order.strike)
        fallback: tuple[float | None, float | None] | None = None
        for board in boards:
            for row in board.get("signals") or []:
                if not isinstance(row, dict):
                    continue
                ask = _f(row.get("ask"))
                if ask is None or ask <= 0:
                    continue
                bid = _f(row.get("bid"))
                row_contract = str(row.get("contract") or "")
                if contract and row_contract and contract == row_contract:
                    return ask, bid
                if str(row.get("symbol") or "").upper() != sym:
                    continue
                row_right = str(row.get("right") or "C").upper()[:1]
                if row_right != right:
                    continue
                row_strike = _f(row.get("strike"))
                if strike is not None and row_strike is not None and abs(row_strike - strike) > 0.02:
                    continue
                fallback = (ask, bid)
        if fallback is None:
            return None, None
        return fallback

    def _entry_chase_abandoned(self, symbol: str, contract: str | None, desk: str) -> bool:
        occ = str(contract or "")
        sym = str(symbol or "").upper()
        for order in self.broker.orders:
            if order.action != "BUY" or order.status != "cancelled":
                continue
            if not (order.meta or {}).get("chase_abandoned"):
                continue
            if occ and order.contract and occ == str(order.contract):
                return True
            if not occ and order.symbol == sym and order.desk == desk:
                return True
        return False

    def _note_unfilled_cancel(self, order: WebullOrderIntent, kind: str) -> None:
        """Short Telegram note so a cancelled buy is not scored as a fill."""
        try:
            from odte_scanner.alerts.dispatcher import notify_unfilled_cancel

            notify_unfilled_cancel(order.to_dict(), kind)
        except Exception:  # noqa: BLE001
            logger.info("unfilled cancel note not sent for %s", order.symbol)

    def _chase_working_entries(
        self,
        diamond: dict[str, Any] | None,
        sniper: dict[str, Any] | None,
        take: Callable[..., None] | None,
        afternoon: dict[str, Any] | None = None,
    ) -> None:
        """Cancel or replace a working hot-desk buy. Exit math stays on the fill."""
        boards = [board for board in (diamond, sniper, afternoon) if isinstance(board, dict)]
        now = self._now or datetime.now(timezone.utc)
        past_morning = past_gold_flatten(now, "10:30")
        past_afternoon = past_gold_flatten(now, "14:15")
        for order in list(self.broker.orders):
            kind = self._chase_kind(order)
            if kind is None or not self._is_working_buy(order):
                continue
            if str(order.symbol or "").upper() == "SPX":
                order.meta["chase_abandoned"] = True
                order.meta["cancel_reason"] = "SPX is not a Webull order"
                logger.info("cancel unfilled SPX %s — alert only", order.contract or "")
                self.broker.cancel(order)
                continue
            if not (order.meta or {}).get("chase_started_at") and order.created_at:
                order.meta["chase_started_at"] = order.created_at
            ask, bid = self._hot_quote(order, boards)
            signal_ask, live_baseline = repair_signal_ask(
                _f((order.meta or {}).get("signal_ask")),
                ask,
                bid,
                live=bool((order.meta or {}).get("signal_ask_live")),
            )
            if signal_ask is not None:
                order.meta["signal_ask"] = signal_ask
            if live_baseline:
                order.meta["signal_ask_live"] = True
            limit = _f(order.limit_price)
            past_window = past_afternoon if kind == "afternoon_puts" else past_morning
            action = chase_action(
                limit=limit,
                ask=ask,
                signal_ask=signal_ask,
                age_sec=self._chase_age_sec(order, now),
                past_window=past_window,
                bid=bid,
            )
            if action == "hold":
                continue
            if action == "cap":
                if not order.meta.get("chase_capped"):
                    order.meta["chase_capped"] = True
                    self.broker.save()
                    logger.info(
                        "chase cap %s %s %s live ask %.2f is more than %.0f%% above signal ask %.2f — not replacing",
                        kind,
                        order.symbol,
                        order.contract or "",
                        float(ask or 0),
                        CHASE_SLIPPAGE * 100.0,
                        float(signal_ask or 0),
                    )
                continue
            if action == "cancel":
                if past_window and kind == "afternoon_puts":
                    reason = "past 14:15 CT entry window · not filled — cancelled"
                elif past_window:
                    reason = "past 10:30 CT entry window · not filled — cancelled"
                else:
                    reason = "not filled — cancelled"
                logger.info(
                    "cancel unfilled %s %s %s — %s",
                    kind,
                    order.symbol,
                    order.contract or "",
                    reason,
                )
                order.meta["chase_abandoned"] = True
                order.meta["cancel_reason"] = reason
                self.broker.cancel(order)
                if order.contract:
                    self._closed_contracts.add(str(order.contract))
                if str(order.symbol or "").upper() != "SPX" and order.status == "cancelled":
                    self._note_unfilled_cancel(order, kind)
                continue
            if ask is None:
                continue
            new_limit = reprice_limit(float(ask), signal_ask, limit)
            if new_limit is None:
                continue
            order.meta["cancel_reason"] = f"reprice {float(limit or 0):.2f} -> {new_limit:.2f} ask {float(ask):.2f}"
            cancelled = self.broker.cancel(order)
            if cancelled.status != "cancelled":
                logger.info(
                    "reprice %s %s %s left working — cancel did not land",
                    kind,
                    order.symbol,
                    order.contract or "",
                )
                continue
            fresh = self._route_buy(
                desk=kind,
                row={
                    "symbol": order.symbol,
                    "right": order.right,
                    "contract": order.contract,
                    "expiry": order.expiry,
                    "strike": order.strike,
                    "ask": ask,
                    "bid": bid,
                    "chase_limit": new_limit,
                    "signal_ask": signal_ask,
                    "signal_ask_live": bool((order.meta or {}).get("signal_ask_live")),
                    "chase_started_at": (order.meta or {}).get("chase_started_at") or order.created_at,
                    "detected_at": (order.meta or {}).get("detected_at"),
                    "at_ct": (order.meta or {}).get("signal_at_ct"),
                    "reprice_count": int((order.meta or {}).get("reprice_count") or 0) + 1,
                    "replaces": order.id,
                    "sniper": kind == "sniper",
                    "diamond": kind == "diamond",
                    "afternoon_puts": kind == "afternoon_puts",
                    "action": (
                        "SNIPER"
                        if kind == "sniper"
                        else ("AFTERNOON_PUTS" if kind == "afternoon_puts" else "DIAMOND")
                    ),
                    "desk": (
                        "Sniper"
                        if kind == "sniper"
                        else ("AfternoonPuts" if kind == "afternoon_puts" else "Diamond")
                    ),
                    "webull": True,
                    "detail": order.reason or "",
                    "exit_plan": (order.meta or {}).get("exit_plan") or "",
                },
                right=str(order.right or "C"),
                price_key="ask",
            )
            if take is not None:
                take(fresh, count_budget=False)
            if fresh is None or fresh.status in {"skipped", "rejected"}:
                logger.info(
                    "reprice %s %s %s did not replace (status=%s)",
                    kind,
                    order.symbol,
                    order.contract or "",
                    None if fresh is None else fresh.status,
                )
                continue
            logger.info(
                "reprice %s %s %s limit %.2f -> %.2f live ask %.2f signal ask %.2f",
                kind,
                order.symbol,
                order.contract or "",
                float(limit or 0),
                float(fresh.limit_price or new_limit),
                float(ask),
                float(signal_ask or 0),
            )

    def _sync_under_lock(
        self,
        *,
        actions: dict[str, Any] | None = None,
        lottery: dict[str, Any] | None = None,
        challenge: dict[str, Any] | None = None,
        sure_winners: dict[str, Any] | None = None,
        option_flow: dict[str, Any] | None = None,
        diamond: dict[str, Any] | None = None,
        sniper: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        submitted: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        self.filtered = []
        seen: set[str] = set()
        budget = self.max_orders_per_sync
        golden_buys = 0

        def _take(intent: WebullOrderIntent | None, *, count_budget: bool = True) -> None:
            nonlocal budget, golden_buys
            if intent is None:
                return
            d = intent.to_dict()
            if intent.status in ("dry_run", "submitted", "staged", "cancelled", "filled", "partial"):
                submitted.append(d)
                if count_budget:
                    budget -= 1
            else:
                skipped.append(d)
                # A rejected or still-deferred HTTP call still hit Webull. Count
                # it, or one cycle will fire every golden row and trip 429s.
                if count_budget and intent.status in ("rejected", "deferred"):
                    budget -= 1
                    err = str(intent.error or "").upper()
                    if "ACCOUNT_ACCESS_DENIED" in err or "INVALID ACCOUNT" in err:
                        budget = 0
            if (
                intent.action == "BUY"
                and (intent.meta or {}).get("golden_kind")
                and (intent.meta or {}).get("golden_kind") not in {"diamond", "sniper"}
                and intent.status in ("dry_run", "submitted", "staged", "deferred", "rejected", "filled")
            ):
                golden_buys += 1
            # An exit this pass closes the contract. Do not open it again
            # because the golden print is still on the tape.
            if intent.contract and (
                intent.action == "SELL"
                or (intent.action == "BUY" and intent.status == "cancelled")
            ):
                self._closed_contracts.add(str(intent.contract))

        # Fill state first, so an exit sells a fill and cancels a resting limit.
        # Positions from the sandbox account override a SUBMITTED ledger row.
        self._now = now
        self.broker._session_now = now
        self._closed_contracts = set()
        self._reconcile_broker(now)
        self.broker.refresh_working_buys()
        self._reconcile_positions(self._managed_positions())
        if self.golden_only and option_session_open(now):
            self._maintain_working_sells()
        if self.golden_only and past_odte_flatten(now) and option_session_open(now):
            self._cancel_unfilled_at_cutoff()
        if self.golden_only:
            # TP/SL from the open book, before board cards. A gold card is an
            # entry, not a requirement for the exit.
            self._stamp_exit_plans(challenge)
            for row in self._premium_exit_rows():
                if budget <= 0:
                    break
                _take(self._safe_exit(row))

        # --- Lottery (0DTE convex calls) ---
        if lottery and budget > 0:
            for row in lottery.get("sell_now") or []:
                if budget <= 0:
                    break
                if isinstance(row, dict):
                    _take(self._route_sell(desk="lottery", row=row, right="C"))
            for row in lottery.get("buy_now") or []:
                if budget <= 0:
                    break
                if isinstance(row, dict) and str(row.get("action") or "").upper() in (
                    "BUY_NOW",
                    "BUY",
                    "",
                ):
                    _take(self._route_buy(desk="lottery", row=row, right="C"))

        # --- Main action board by DTE bucket ---
        if actions and budget > 0:
            for row in actions.get("sell_now") or []:
                if budget <= 0:
                    break
                if not isinstance(row, dict):
                    continue
                bucket = str(row.get("dte_bucket") or row.get("horizon") or "odte").lower()
                desk = board_option_desk(bucket)
                right = str(row.get("right") or "C").upper()
                if right not in {"C", "P"}:
                    right = "C"
                _take(self._route_sell(desk=desk, row=row, right=right))
            for row in actions.get("buy_now") or []:
                if budget <= 0:
                    break
                if not isinstance(row, dict):
                    continue
                bucket = str(row.get("dte_bucket") or row.get("horizon") or "odte").lower()
                desk = board_option_desk(bucket)
                right = str(row.get("right") or "C").upper()
                if right not in {"C", "P"}:
                    right = "C"
                _take(self._route_buy(desk=desk, row=row, right=right))

        # --- Challenge sleeve (calls & puts) ---
        # When the second sleeve is challenge, gold buys run first and this
        # walk happens after them so the margin account keeps its budget.
        # New buys require challenge_paper. Exits stay on either way.
        defer_challenge = bool(self.golden_only and self.second_desk == "challenge")
        challenge_buys = self._challenge_buy_rows(challenge if isinstance(challenge, dict) else None)
        if challenge and budget > 0 and not defer_challenge:
            for row in challenge.get("exit") or []:
                if budget <= 0:
                    break
                if isinstance(row, dict):
                    _take(
                        self._route_sell(
                            desk="challenge",
                            row=row,
                            right=str(row.get("right") or "C"),
                        )
                    )
            for row in challenge_buys:
                if budget <= 0:
                    break
                if not isinstance(row, dict):
                    continue
                _take(
                    self._route_buy(
                        desk="challenge",
                        row=row,
                        right=str(row.get("right") or "C"),
                        price_key="ask",
                    )
                )

        if self.golden_only and budget > 0 and self.close_legacy_positions:
            for row in self._legacy_close_rows():
                if budget <= 0:
                    break
                right = str(row.get("right") or "C").upper()
                if right not in {"C", "P"}:
                    right = "C"
                _take(self._route_sell(desk="golden_exit", row=row, right=right))

        if self.golden_only:
            # Clock flattens are not part of the buy budget. A full tape used
            # to consume every slot and leave Diamond and Sniper open past 10:30.
            for row in self._flatten_when_signal_leaves(now):
                _take(self._safe_exit(row), count_budget=False)

        # Retry 429s after exits so a flatten can cancel a deferred id first.
        # The same client_order_id is submitted again. Nothing is sent outside
        # 09:30–16:15 ET, and a buy is not resent at or after 15:45. Golden buy
        # retries stop at the per-sync cap; a deferred sell is not held back
        # by that cap.
        if budget > 0 and option_session_open(now):
            queued_sells = {id(o) for o in self._queued_sells(now)}
            for intent in [
                o for o in self.broker.orders
                if o.status == "deferred" and (o.action != "SELL" or id(o) in queued_sells)
            ]:
                if budget <= 0:
                    break
                if intent.action == "BUY" and past_odte_flatten(now):
                    self.broker.cancel(intent)
                    continue
                if intent.action == "SELL" and contract_expired(intent.expiry, now):
                    intent.meta["cancel_reason"] = "expired contract — not resubmitted"
                    self.broker.cancel(intent)
                    continue
                if (intent.meta or {}).get("retryable") is False:
                    continue
                if (
                    intent.action == "BUY"
                    and (intent.meta or {}).get("golden_kind")
                    and (intent.meta or {}).get("golden_kind") not in {"diamond", "sniper"}
                    and golden_buys >= self.max_golden_buys_per_sync
                ):
                    continue
                _take(self._submit_broker(intent))

        if self.golden_only:
            for row in _golden_rows(sure_winners, option_flow):
                if not isinstance(row, dict):
                    continue
                if budget <= 0 or golden_buys >= self.max_golden_buys_per_sync:
                    if golden_signal_kind(row) is None:
                        self._note_filtered(row, "not a golden signal")
                    continue
                from odte_scanner.options.quote_sanity import quote_reject_reason

                reason = quote_reject_reason(row)
                if reason:
                    self._note_filtered(row, reason)
                    continue
                right = str(row.get("right") or "C").upper()
                if right not in {"C", "P"}:
                    right = "C"
                _take(self._route_buy(desk="sure_winner", row=row, right=right))
            for row in _flow_rows(option_flow):
                self._note_filtered(row, "unusual flow is not auto-traded")
            self._submit_hot_signals(diamond, sniper, _take, lambda: budget > 0)

        if defer_challenge and challenge and budget > 0:
            for row in challenge.get("exit") or []:
                if budget <= 0:
                    break
                if isinstance(row, dict):
                    _take(
                        self._route_sell(
                            desk="challenge",
                            row=row,
                            right=str(row.get("right") or "C"),
                        )
                    )
            for row in challenge_buys:
                if budget <= 0:
                    break
                if not isinstance(row, dict):
                    continue
                from odte_scanner.options.quote_sanity import quote_reject_reason

                reason = quote_reject_reason(row)
                if reason:
                    self._note_filtered(row, reason)
                    continue
                _take(
                    self._route_buy(
                        desk="challenge",
                        row=row,
                        right=str(row.get("right") or "C"),
                        price_key="ask",
                    )
                )

        return {
            "broker": self.broker.status(),
            "status": self.broker.status(),
            "require_perfect_hist": self.require_perfect_hist,
            "min_hist_win_pct": self.min_hist_win_pct,
            "min_hist_win_samples": self.min_hist_win_samples,
            "desks": self.desks,
            "golden_only": self.golden_only,
            "max_golden_buys_per_sync": self.max_golden_buys_per_sync,
            "filtered": self.filtered[:40],
            "filtered_n": len(self.filtered),
            "submitted": submitted,
            "skipped": skipped[:40],
            "submitted_n": len(submitted),
            "skipped_n": len(skipped),
            "edge_gate": self.edge_gate,
            "edge_route": sorted(self.edge_route),
            "recent": self.broker.recent(40),
            "activity": self.broker.activity(40),
            "disclaimer": self.broker.status()["disclaimer"],
        }

    def _submit_broker(self, intent: WebullOrderIntent) -> WebullOrderIntent:
        """Submit on this trader's broker, then maybe mirror a paper Sniper buy live."""
        out = self.broker.submit(intent)
        self._maybe_mirror_sniper_live(out)
        return out

    def _is_live_desk_broker(self) -> bool:
        try:
            from odte_scanner.trading.sniper_live import is_live_broker

            return is_live_broker(self.broker)
        except Exception:  # noqa: BLE001
            return False

    def _maybe_mirror_sniper_live(self, intent: WebullOrderIntent | None) -> None:
        if intent is None or self._is_live_desk_broker():
            return
        if str(intent.action or "").upper() != "BUY":
            return
        try:
            from odte_scanner.trading.sniper_live import mirror_paper_entry

            mirror_paper_entry(intent, now=self._now)
        except Exception:  # noqa: BLE001
            logger.exception("sniper live mirror failed")

    def _after_paper_sync(
        self,
        *,
        sniper: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> None:
        if self._is_live_desk_broker():
            return
        try:
            from odte_scanner.trading.sniper_live import tick_sniper_live

            tick_sniper_live(sniper=sniper, now=now)
        except Exception:  # noqa: BLE001
            logger.exception("sniper live tick failed")
