"""Protective stop-loss for the owner's own (manual) Webull option trades.

Every few seconds during the option session the watcher reads the account's
option positions. For each long position the owner opened himself it keeps
one protective sell order on Webull:

* STOP_LOSS_LIMIT, stop = average cost x (1 - MANUAL_STOP_PCT), Limit about
  MANUAL_STOP_LIMIT_GAP_PCT below the stop, both snapped to legal ticks.
* Once the sellable price is +20% over average cost, the stop ratchets up and
  is never lowered. The new stop is max(average cost x 1.10, high-water mark
  x 0.80); the Limit stays the same gap under it. The high-water mark is the
  best bid seen, or the position mark when the row has no bid (parsed Webull
  positions already store a bid-first mark). Ask is ignored. The mark is kept
  in the state file across restarts. The resting ``ms-`` order is modified in
  place, and only when the new stop is at least max($0.05, about 2%) higher.
  Webull can accept that replace and still leave the stop price unchanged, so
  the order is read back. An unchanged stop is not the owner editing it: the
  old order is cancelled and the new stop is placed. A failed or empty status
  read is not proof the order is gone. Another sell is sent only after a fresh
  open-orders read shows the old one is not working. If that cannot be
  confirmed, this poll does nothing and the next poll retries.
* Quantity = the owner's quantity. Contracts the bots hold (Sniper LIVE on
  the live account, any ``wb-`` order on paper) are never touched.
* He adds to the position, or the average cost changes: the old stop is
  cancelled and a new one is placed at the new size and cost, unless the
  trail is already on, in which case the stop is not lowered. The new sell
  is sent only after open orders show the old one is gone. A failed or empty
  status read does not count as cancelled. If the cancel shows up after that
  check, the next poll sees the position has no stop and places one.
  If that new stop fails once the cancel is confirmed, it is retried up to
  three times (1s, 2s, then 4s; at most 7s so a cycle cannot hang). Before
  each retry, open orders are read again. A working ``ms-`` sell on that
  contract — including a place that returned an error but actually landed —
  is kept and not duplicated. If every retry fails, a stop for the full
  current quantity is placed at the previous stop price, Limit the usual gap
  under it. If that also fails, the next cycle retries as before and a
  [MANUAL STOP] alert (paper: [MANUAL STOP · PAPER]) says the position is
  unprotected. A trailing raise that cancels and then places uses the same
  retry-then-restore path.
* He closes the position: the stop is cancelled.
* When that stop fills, the alert adds realized P&L from the average premium
  stored with the stop. An add replaces that average, the state file keeps it
  across restarts, and it is still there after Webull has dropped the position.
  Dollar P&L is the premium difference times the filled contracts times 100,
  shown with the percent, for example +$125.00 (+25.0%) or -$45.00 (-15.0%).
  A partial fill uses the filled quantity and says how many contracts are left.
  If that average is missing or not positive, the fill is still reported and
  the P&L is left off.
* A stop (ours or his own sell order) already rests: no duplicate.
* He cancels our stop by hand: we leave it alone for the rest of the day,
  unless the position size changes (he sold part), then the rest is protected.
* He edits our stop in the app: we keep his edit.
* Restarts adopt the open ``ms-`` orders already at Webull, so they are
  idempotent.
* Cheap multi-day lottos (cost <= MANUAL_STOP_LOTTO_MAX_COST and DTE >=
  MANUAL_STOP_LOTTO_MIN_DTE) skip the tight initial stop. Entry cost is the
  risk cap. The position is still tracked. Once the sellable price is
  +MANUAL_STOP_LOTTO_ACTIVATE_PCT over cost, a 1-lot gets a trailing stop
  max(cost x 1.10, high x MANUAL_STOP_LOTTO_TRAIL_FACTOR); a multi-lot uses
  the house-money runner below.
* House-money runner: a tracked multi-day position (DTE >=
  MANUAL_STOP_RUNNER_MIN_DTE, qty >= 2) that reaches
  +MANUAL_STOP_RUNNER_TRIGGER_PCT over cost sells all but
  max(1, round(qty x MANUAL_STOP_RUNNER_KEEP_FRACTION)) contracts (at least
  one kept, at least one sold) with a marketable Limit after any resting
  stop is cancelled. The kept contracts ride with no tight stop while DTE >
  0. On expiration day the usual trailing stop is placed on the runner.
  The carve-out is persisted so it never fires twice.

Webull single-leg sell options orders only accept time in force DAY, so every
stop expires at the close. The watcher places a fresh one at the next open.

If Webull refuses STOP_LOSS_LIMIT on options for the account, the watcher falls
back to a price watch: when the position's last price is at or under the stop
it sends a Limit sell.

Switches (env):
  MANUAL_STOP_LIVE    off (default) | observe (read live, place nothing) | 1 (live)
  MANUAL_STOP_PAPER   1 runs on the paper sandbox (MANUAL_STOP_PAPER_ACCOUNT_ID,
                      else WEBULL_ACCOUNT_ID). Ignored when live is on.
  MANUAL_STOP_PCT     15
  MANUAL_STOP_LIMIT_GAP_PCT 5
  MANUAL_STOP_POLL_SEC 8 (clamped 5..10)
  MANUAL_STOP_STYLE   auto (default) | stop_limit | watch
  MANUAL_STOP_LOTTO_MAX_COST       0.50
  MANUAL_STOP_LOTTO_MIN_DTE        2
  MANUAL_STOP_LOTTO_ACTIVATE_PCT   1.00  (+100%, i.e. 2.0x cost)
  MANUAL_STOP_LOTTO_TRAIL_FACTOR   0.75
  MANUAL_STOP_RUNNER_ENABLED       true
  MANUAL_STOP_RUNNER_MIN_DTE       2
  MANUAL_STOP_RUNNER_TRIGGER_PCT   1.00  (+100% over cost)
  MANUAL_STOP_RUNNER_KEEP_FRACTION 0.25

Live mode protects NEW contracts only. The first time live (or observe) mode
runs, every option contract held in the live account is written once to
`outputs/manual_stops_live_baseline.json`. That file is never refreshed.
Contracts listed in it never get a stop, even if the owner adds to them.
Only contracts first opened after the baseline get one. If the baseline is
missing and cannot be built (positions unreadable), or the file is corrupt,
live mode places and cancels nothing and sends a [MANUAL STOP] alert.
  MANUAL_STOP_LIVE_BASELINE  optional path override for the baseline file

Never logs or alerts secret values.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from odte_scanner.ext_hours.common import is_trading_day
from odte_scanner.trading.ticks import is_tick_reject
from odte_scanner.trading.webull import format_occ_contract, parse_occ_contract

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS = ROOT / "outputs"
CT = ZoneInfo("America/Chicago")

LIVE_ENV = "MANUAL_STOP_LIVE"
PAPER_ENV = "MANUAL_STOP_PAPER"
PAPER_ACCOUNT_ENV = "MANUAL_STOP_PAPER_ACCOUNT_ID"
PCT_ENV = "MANUAL_STOP_PCT"
GAP_ENV = "MANUAL_STOP_LIMIT_GAP_PCT"
POLL_ENV = "MANUAL_STOP_POLL_SEC"
STYLE_ENV = "MANUAL_STOP_STYLE"
BASELINE_PATH_ENV = "MANUAL_STOP_LIVE_BASELINE"
BASELINE_NAME = "manual_stops_live_baseline.json"
LOTTO_MAX_COST_ENV = "MANUAL_STOP_LOTTO_MAX_COST"
LOTTO_MIN_DTE_ENV = "MANUAL_STOP_LOTTO_MIN_DTE"
LOTTO_ACTIVATE_ENV = "MANUAL_STOP_LOTTO_ACTIVATE_PCT"
LOTTO_TRAIL_ENV = "MANUAL_STOP_LOTTO_TRAIL_FACTOR"
RUNNER_ENABLED_ENV = "MANUAL_STOP_RUNNER_ENABLED"
RUNNER_MIN_DTE_ENV = "MANUAL_STOP_RUNNER_MIN_DTE"
RUNNER_TRIGGER_ENV = "MANUAL_STOP_RUNNER_TRIGGER_PCT"
RUNNER_KEEP_ENV = "MANUAL_STOP_RUNNER_KEEP_FRACTION"

OWN_PREFIX = "ms-"
# Client-id prefixes the app's bots use. On the live account only Sniper
# trades (``wb-``); the rest are listed so nothing a bot placed is ever adopted.
BOT_PREFIXES = ("wb-", "exp-", "mil-", "kot-", "rec-")
# Paper accounts are shared with every paper desk, so paper mode only protects
# positions bought with these test prefixes (a simulated manual buy).
PAPER_MANUAL_PREFIXES = ("mstest-", "manual-")
WORKING = {"SUBMITTED", "PARTIAL_FILLED", "PENDING", "WORKING", "NEW", "PENDING_SUBMIT", "QUEUED"}
DONE_FILLED = {"FILLED"}
SESSION_OPEN = dt_time(8, 30)
PLACE_CLOSE = dt_time(15, 0)  # last minute we place new protection (CT)
SESSION_CLOSE = dt_time(15, 15)  # ETF options trade to 3:15 PM CT
MIN_STOP = 0.02
# Equity and index options pay $100 per $1 of premium.
OPTION_MULTIPLIER = 100.0
HISTORY_DAYS = 45
ERROR_BACKOFF_SEC = 60.0
# After a cancel-then-place misses, retry the new stop before restoring the
# previous price. Three attempts, 1s then 2s then 4s: a cycle waits at most 7s.
PLACE_RETRY_BACKOFFS = (1.0, 2.0, 4.0)
_UNKNOWN_ORDERS = object()
_CONTINUE = object()
# Trailing profit stop. Armed only after the sellable price is +20% over cost.
# The stop then locks at least +10% and otherwise sits at 80% of the high.
TRAIL_ARM = 0.20
TRAIL_LOCK = 0.10
TRAIL_KEEP = 0.80
# Skip a modify unless the new stop is at least this much higher. "A few
# cents" covers cheap contracts; ~2% of the resting stop covers expensive ones.
TRAIL_MIN_CENTS = 0.05
TRAIL_MIN_PCT = 0.02
TRAIL_ALERT_GAP_SEC = 60.0
# After a replace, ignore a stale read of the old stop for this long so it
# is not mistaken for the owner editing the order.
TRAIL_REPLACE_SETTLE_SEC = 20.0

_TRUTHY = {"1", "true", "yes", "on", "live"}
_FALSY = {"0", "false", "no", "off"}


# ---------------------------------------------------------------- config
def _env(name: str, environ: Mapping[str, str] | None = None) -> str:
    return str((environ if environ is not None else os.environ).get(name) or "").strip()


def _env_float(name: str, default: float, environ: Mapping[str, str] | None = None) -> float:
    try:
        return float(_env(name, environ) or default)
    except ValueError:
        return default


def _env_int(name: str, default: int, environ: Mapping[str, str] | None = None) -> int:
    try:
        return int(float(_env(name, environ) or default))
    except ValueError:
        return default


def _env_bool(name: str, default: bool, environ: Mapping[str, str] | None = None) -> bool:
    raw = _env(name, environ).lower()
    if not raw:
        return default
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    return default


def resolve_mode(environ: Mapping[str, str] | None = None) -> str:
    """off | observe | live | paper. Live needs MANUAL_STOP_LIVE=1 exactly (kill switch)."""
    live = _env(LIVE_ENV, environ).lower()
    if live in _TRUTHY:
        return "live"
    if live == "observe":
        return "observe"
    if _env(PAPER_ENV, environ).lower() in _TRUTHY:
        return "paper"
    return "off"


def stop_pct(environ: Mapping[str, str] | None = None) -> float:
    pct = _env_float(PCT_ENV, 15.0, environ)
    return min(max(pct, 1.0), 90.0) / 100.0


def limit_gap(environ: Mapping[str, str] | None = None) -> float:
    gap = _env_float(GAP_ENV, 5.0, environ)
    return min(max(gap, 0.0), 50.0) / 100.0


def poll_sec(environ: Mapping[str, str] | None = None) -> float:
    return min(max(_env_float(POLL_ENV, 8.0, environ), 5.0), 10.0)


def lotto_max_cost(environ: Mapping[str, str] | None = None) -> float:
    return min(max(_env_float(LOTTO_MAX_COST_ENV, 0.50, environ), 0.01), 5.0)


def lotto_min_dte(environ: Mapping[str, str] | None = None) -> int:
    return min(max(_env_int(LOTTO_MIN_DTE_ENV, 2, environ), 0), 60)


def lotto_activate_pct(environ: Mapping[str, str] | None = None) -> float:
    return min(max(_env_float(LOTTO_ACTIVATE_ENV, 1.00, environ), 0.20), 5.0)


def lotto_trail_factor(environ: Mapping[str, str] | None = None) -> float:
    return min(max(_env_float(LOTTO_TRAIL_ENV, 0.75, environ), 0.50), 0.95)


def runner_enabled(environ: Mapping[str, str] | None = None) -> bool:
    return _env_bool(RUNNER_ENABLED_ENV, True, environ)


def runner_min_dte(environ: Mapping[str, str] | None = None) -> int:
    return min(max(_env_int(RUNNER_MIN_DTE_ENV, 2, environ), 0), 60)


def runner_trigger_pct(environ: Mapping[str, str] | None = None) -> float:
    return min(max(_env_float(RUNNER_TRIGGER_ENV, 1.00, environ), 0.20), 5.0)


def runner_keep_fraction(environ: Mapping[str, str] | None = None) -> float:
    return min(max(_env_float(RUNNER_KEEP_ENV, 0.25, environ), 0.05), 0.50)


def floor_tick(price: float) -> float:
    """Floor onto the legal option grid: $0.01 under $3.00, $0.05 at or above."""
    cents = int(float(price) * 100 + 1e-6)
    if cents >= 300:
        cents = (cents // 5) * 5
    return cents / 100.0


def limit_below(stop: float, gap: float) -> float | None:
    """Limit about ``gap`` under ``stop``, on the tick grid and strictly below it."""
    try:
        stop_f = float(stop)
    except (TypeError, ValueError):
        return None
    if stop_f <= 0:
        return None
    limit = floor_tick(stop_f * (1.0 - gap))
    if limit >= stop_f:
        limit = floor_tick(stop_f - (0.01 if stop_f <= 3.0 else 0.05))
    if limit <= 0 or limit >= stop_f:
        return None
    return limit


def stop_prices(cost: float, pct: float = 0.15, gap: float = 0.05) -> tuple[float, float] | None:
    """(stop, Limit) for a long bought at ``cost``. None when too cheap to stop.

    Both are floored onto the tick grid, so the stop is never above
    cost x (1 - pct) and the Limit is at least one tick under the stop.
    """
    try:
        cost_f = float(cost)
    except (TypeError, ValueError):
        return None
    if cost_f <= 0:
        return None
    stop = floor_tick(cost_f * (1.0 - pct))
    if stop < MIN_STOP or stop >= cost_f:
        return None
    limit = limit_below(stop, gap)
    if limit is None:
        return None
    return stop, limit


def _cents(price: float) -> int:
    return int(round(float(price) * 100 + 1e-9))


def _money(price: float) -> float:
    """Nearest cent, so 20 x 1.10 stays 22.00 before the tick floor."""
    return _cents(price) / 100.0


def trail_armed(cost: float, high_water: float, arm: float = TRAIL_ARM) -> bool:
    """True once the high-water mark has reached +20% over average cost."""
    try:
        cost_f = float(cost)
        hwm = float(high_water)
    except (TypeError, ValueError):
        return False
    if cost_f <= 0 or hwm <= 0:
        return False
    return _cents(hwm) >= _cents(cost_f * (1.0 + arm))


def trail_stop(
    cost: float,
    high_water: float,
    arm: float = TRAIL_ARM,
    keep: float = TRAIL_KEEP,
) -> float | None:
    """Armed stop: max(cost x 1.10, high-water x keep), floored to the tick.

    None until the high-water mark is ``arm`` over cost. At +20% the +10% lock
    is above 80% of the high (that is cost x 0.96). The 80% trail overtakes
    the lock once the high is about +37.5% over cost (1.10 / 0.80 - 1).
    """
    if not trail_armed(cost, high_water, arm):
        return None
    raw = max(_money(float(cost) * (1.0 + TRAIL_LOCK)), _money(float(high_water) * keep))
    stop = floor_tick(raw)
    if stop < MIN_STOP:
        return None
    return stop


def parse_expiry_date(expiry: str | None) -> date | None:
    if not expiry:
        return None
    try:
        return datetime.strptime(str(expiry).strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def option_dte(expiry: str | None, now: datetime | None = None) -> int | None:
    """Trading sessions from today CT through expiry.

    0 is expiration day. 1 is the next session, including Friday into Monday
    and the session after an NYSE holiday. Weekends and full-day closures
    are not counted.
    """
    exp = parse_expiry_date(expiry)
    if exp is None:
        return None
    today = ct_now(now).date()
    if exp <= today:
        return 0
    days = 0
    cursor = today
    while cursor < exp and days < 60:
        cursor += timedelta(days=1)
        if is_trading_day(cursor):
            days += 1
    return days


def round_half_up(value: float) -> int:
    """Nearest integer, with .5 rounding away from zero (not banker's round)."""
    return int(float(value) + 0.5) if value >= 0 else int(float(value) - 0.5)


def runner_keep_qty(qty: int, fraction: float = 0.25) -> int:
    """Contracts to keep as the house-money runner. 1 <= keep < qty when qty >= 2."""
    n = int(qty)
    if n < 2:
        return max(n, 0)
    keep = max(1, round_half_up(n * float(fraction)))
    return min(keep, n - 1)


def premium_reached(cost: float, high_water: float, pct: float) -> bool:
    """True once the high-water mark is ``pct`` over average cost."""
    return trail_armed(cost, high_water, pct)


def marketable_sell_limit(pos: Mapping[str, Any]) -> float | None:
    """Limit for a closing sell: the sellable bid/mark, floored onto the tick."""
    px = _sellable_premium(pos)
    if px is None or px <= 0:
        return None
    limit = floor_tick(px)
    if limit <= 0:
        return None
    return limit


def trail_raise_ok(resting: float, target: float) -> bool:
    """True when ``target`` is high enough above ``resting`` to bother the broker.

    The step is the larger of a few cents ($0.05) and about 2% of the resting
    stop. A target at or below the resting stop is never a raise.
    """
    try:
        old = float(resting)
        new = float(target)
    except (TypeError, ValueError):
        return False
    if new <= old + 1e-9:
        return False
    need = max(TRAIL_MIN_CENTS, old * TRAIL_MIN_PCT)
    return new + 1e-9 >= old + need


def _sellable_premium(pos: Mapping[str, Any]) -> float | None:
    """Price the trail follows. Bid when the row has one, else the mark.

    A parsed Webull position already stores a bid-first mark (bid, then mark,
    mid, then last). Prefer an explicit bid anyway so a last or ask printed
    above the bid cannot ratchet the stop through a premium we cannot sell.
    """
    bid = _f(pos.get("bid"))
    if bid is not None and bid > 0:
        return bid
    mark = _f(pos.get("mark"))
    if mark is not None and mark > 0:
        return mark
    return None


def _note_high_water(rec: dict[str, Any], premium: float | None) -> float:
    """Raise the stored high-water mark. Never lowers it. Returns the mark."""
    prev = _f(rec.get("high_water")) or 0.0
    px = _f(premium)
    if px is not None and px > prev + 1e-9:
        rec["high_water"] = px
        return px
    return prev


def nickel(price: float) -> float:
    """Floor onto a $0.05 grid (for names outside the penny program)."""
    cents = int(float(price) * 100 + 1e-6)
    return ((cents // 5) * 5) / 100.0


def ct_now(now: datetime | None = None) -> datetime:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(CT)


def session_state(now: datetime | None = None) -> str:
    """closed | place (protect) | late (watch fills only)."""
    local = ct_now(now)
    if local.weekday() >= 5:
        return "closed"
    t = local.time()
    if SESSION_OPEN <= t < PLACE_CLOSE:
        return "place"
    if PLACE_CLOSE <= t < SESSION_CLOSE:
        return "late"
    return "closed"


def new_client_id(now: datetime | None = None) -> str:
    return f"{OWN_PREFIX}{ct_now(now):%y%m%d}-{uuid.uuid4().hex[:10]}"


# ---------------------------------------------------------------- parsing
def _f(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None


def _positive_premium(value: Any) -> float | None:
    """Per-share option premium, or None when it is missing, not finite, or not positive."""
    px = _f(value)
    if px is None or px <= 0:
        return None
    return px


def format_realized_pnl(
    entry: Any,
    exit_price: Any,
    quantity: Any,
    *,
    multiplier: float = OPTION_MULTIPLIER,
) -> str | None:
    """Signed dollar and percent P&L for selling long option contracts.

    ``entry`` and ``exit_price`` are per-share premiums. Dollar P&L is
    ``(exit - entry) × quantity × multiplier`` (100 for equity and index
    options). The percent is the premium change, which matches the dollar
    change. Returns None when the entry is missing or not positive so the
    alert can omit P&L instead of printing zero or dividing by zero.
    """
    entry_f = _positive_premium(entry)
    exit_f = _f(exit_price)
    mult = _f(multiplier)
    try:
        qty = int(quantity)
    except (TypeError, ValueError):
        return None
    if entry_f is None or exit_f is None or mult is None or qty <= 0 or mult <= 0:
        return None
    if exit_f <= 0:
        return None
    entry_cents = _cents(entry_f)
    exit_cents = _cents(exit_f)
    if entry_cents <= 0 or exit_cents <= 0:
        return None
    mult_i = int(round(mult))
    if abs(mult - mult_i) > 1e-9 or mult_i <= 0:
        return None
    # Premium cents × contracts × multiplier = currency cents.
    currency_cents = (exit_cents - entry_cents) * qty * mult_i
    pct = (exit_cents - entry_cents) / entry_cents * 100.0
    pct_r = round(pct, 1)
    if abs(pct_r) < 0.05:
        pct_r = 0.0
    d_sign = "+" if currency_cents >= 0 else "-"
    p_sign = "+" if pct_r >= 0 else "-"
    cents = abs(currency_cents)
    return f"{d_sign}${cents // 100}.{cents % 100:02d} ({p_sign}{abs(pct_r):.1f}%)"


def stop_fill_entry(record: Mapping[str, Any] | None, position: Mapping[str, Any] | None = None) -> float | None:
    """Average premium for contracts a stop just sold.

    The stop record holds the average from the last place or replace, so an
    add that already produced a new stop is included. That value is what the
    state file reloads after a restart, and it is the only copy left once the
    position is gone from Webull. A partial fill whose record has no positive
    cost falls back to the average still on the open position.
    """
    stored = _positive_premium((record or {}).get("cost")) if record else None
    if stored is not None:
        return stored
    if position is not None:
        return _positive_premium(position.get("cost"))
    return None


def format_stop_filled(
    label: str,
    detail: Mapping[str, Any] | None,
    *,
    entry: Any = None,
    remaining: Any = None,
    fallback_qty: Any = None,
) -> str:
    """STOP FILLED body, without the channel tag or the clock.

    P&L is appended only when the fill price and a positive entry premium are
    both known. A missing fill price is not reported as $0.00.
    """
    row = detail or {}
    status = str(row.get("status") or "").upper()
    filled = _f(row.get("filled_quantity"))
    order_qty = _f(row.get("quantity"))
    sold = 0
    if filled is not None and filled > 0:
        sold = int(filled)
    elif status in DONE_FILLED:
        if order_qty is not None and order_qty > 0:
            sold = int(order_qty)
        else:
            fb = _f(fallback_qty)
            if fb is not None and fb > 0:
                sold = int(fb)
    px = _positive_premium(row.get("filled_price"))
    text = f"STOP FILLED {label}"
    if sold > 0 and px is not None:
        shown_px = _cents(px) / 100.0
        text += f": sold {sold} at ${shown_px:.2f}"
        pnl = format_realized_pnl(entry, shown_px, sold)
        shown = _positive_premium(entry)
        if pnl is not None and shown is not None:
            text += f" (entry ${_cents(shown) / 100:.2f}) {pnl}"
    elif sold > 0:
        text += f": sold {sold}"
    left = _f(remaining)
    if left is not None and left > 0:
        text += f"; {int(left)} left"
    return text


def flatten_orders(payload: Any) -> list[dict[str, Any]]:
    """One row per single-leg option order from an open-orders/detail payload."""
    groups: list[Any]
    if isinstance(payload, list):
        groups = payload
    elif isinstance(payload, dict):
        inner = payload.get("data") if isinstance(payload.get("data"), list) else None
        groups = inner if inner is not None else [payload]
    else:
        return []
    rows: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        orders = group.get("orders") if isinstance(group.get("orders"), list) else [group]
        for order in orders:
            if not isinstance(order, dict):
                continue
            legs = order.get("legs") if isinstance(order.get("legs"), list) else []
            leg = legs[0] if legs and isinstance(legs[0], dict) else {}
            symbol = str(leg.get("symbol") or order.get("symbol") or "").upper()
            contract = None
            parsed = parse_occ_contract(symbol)
            if parsed:
                contract = parsed["contract"]
            elif leg.get("option_type") and leg.get("strike_price") and leg.get("option_expire_date"):
                contract = format_occ_contract(
                    symbol, str(leg.get("option_expire_date")), str(leg.get("option_type")), _f(leg.get("strike_price")) or 0
                )
            rows.append(
                {
                    "client_order_id": str(order.get("client_order_id") or group.get("client_order_id") or ""),
                    "contract": contract,
                    "symbol": symbol,
                    "side": str(order.get("side") or leg.get("side") or "").upper(),
                    "status": str(order.get("status") or order.get("order_status") or "").upper(),
                    "order_type": str(order.get("order_type") or "").upper(),
                    "quantity": _f(order.get("total_quantity") or order.get("quantity") or leg.get("quantity")) or 0.0,
                    "filled_quantity": _f(order.get("filled_quantity")) or 0.0,
                    "limit_price": _f(order.get("limit_price")),
                    "stop_price": _f(order.get("stop_price")),
                    "filled_price": _f(order.get("filled_price")),
                    "legs": len(legs),
                }
            )
    return rows


def history_contract(row: dict[str, Any]) -> str | None:
    parsed = parse_occ_contract(str(row.get("symbol") or ""))
    if parsed:
        return parsed["contract"]
    if not (row.get("option_type") and row.get("strike") and row.get("expiry")):
        return None
    return format_occ_contract(str(row.get("symbol") or ""), str(row.get("expiry")), str(row.get("option_type")), _f(row.get("strike")) or 0)


def bot_net_from_history(rows: list[dict[str, Any]] | None, prefixes: tuple[str, ...] = BOT_PREFIXES) -> dict[str, float]:
    """Net filled quantity per contract whose client ids start with ``prefixes``."""
    net: dict[str, float] = {}
    for row in rows or []:
        cid = str(row.get("client_order_id") or "")
        if not cid.startswith(prefixes):
            continue
        contract = history_contract(row)
        if not contract:
            continue
        qty = _f(row.get("filled_quantity")) or 0.0
        if qty <= 0:
            continue
        side = str(row.get("side") or "").upper()
        net[contract] = net.get(contract, 0.0) + (qty if side == "BUY" else -qty)
    return {c: q for c, q in net.items() if q > 0}


def build_stop_body(
    *, client_order_id: str, position: dict[str, Any], quantity: int, stop: float | None, limit: float
) -> dict[str, Any]:
    """Single-leg SELL_TO_CLOSE body. STOP_LOSS_LIMIT when ``stop`` is set, else LIMIT."""
    right = "PUT" if str(position.get("right") or "").upper() in {"P", "PUT"} else "CALL"
    symbol = str(position["symbol"]).upper()
    qty = str(int(quantity))
    body: dict[str, Any] = {
        "client_order_id": client_order_id[:32],
        "combo_type": "NORMAL",
        "order_type": "STOP_LOSS_LIMIT" if stop is not None else "LIMIT",
        "quantity": qty,
        "limit_price": f"{float(limit):.2f}",
        "option_strategy": "SINGLE",
        "side": "SELL",
        "time_in_force": "DAY",  # Webull: single-leg option sells are DAY only
        "entrust_type": "QTY",
        "instrument_type": "OPTION",
        "market": "US",
        "symbol": symbol,
        "position_intent": "SELL_TO_CLOSE",
        "legs": [
            {
                "side": "SELL",
                "quantity": qty,
                "symbol": symbol,
                "strike_price": f"{float(position['strike']):.2f}",
                "option_expire_date": str(position["expiry"])[:10],
                "instrument_type": "OPTION",
                "option_type": right,
                "market": "US",
                "position_intent": "SELL_TO_CLOSE",
            }
        ],
    }
    if stop is not None:
        body["stop_price"] = f"{float(stop):.2f}"
    return body


# ---------------------------------------------------------------- gateway
class WebullGateway:
    """Thin wrapper over a WebullBroker (paper) or SniperLiveBroker (live) object.

    Uses the broker's host lock (sandbox for paper, production for live), its
    rate-limit budget, and its 2FA token directory. Never writes to any desk
    ledger: orders go straight to the SDK.
    """

    def __init__(self, broker: Any, *, live: bool, sniper_ledger: Path | None = None):
        self.broker = broker
        self.live = live
        self.account_id = str(broker.account_id or "")
        self.sniper_ledger = sniper_ledger
        self._sniper_reader: Any = None

    def _api(self) -> Any:
        return self.broker._trade_api()

    def _call(self, fn: Callable[[], Any], endpoint: str) -> Any:
        from odte_scanner.trading.webull import _response_body, _response_status, _response_text

        def _once() -> Any:
            res = fn()
            status = _response_status(res)
            if status is not None and status not in {200, 201}:
                raise RuntimeError(f"Webull HTTP {status}: {_response_text(res)[:400]}")
            return _response_body(res)

        return self.broker._call_with_backoff(_once, endpoint)

    def positions(self) -> list[dict[str, Any]] | None:
        from odte_scanner.trading.webull import parse_option_positions

        try:
            self._api()
            account = getattr(self.broker._trade, "account_v2", None) or self.broker._trade.account
            payload = self._call(lambda: account.get_account_position(self.account_id), "positions")
        except Exception as exc:  # noqa: BLE001
            logger.warning("manual stop: positions failed: %s", str(exc)[:200])
            return None
        return parse_option_positions(payload)

    def open_orders(self) -> list[dict[str, Any]] | None:
        try:
            payload = self._call(lambda: self._api().get_order_open(self.account_id, page_size=100), "open_orders")
        except Exception as exc:  # noqa: BLE001
            logger.warning("manual stop: open orders failed: %s", str(exc)[:200])
            return None
        return flatten_orders(payload)

    def order_detail(self, client_order_id: str) -> dict[str, Any] | None:
        try:
            payload = self._call(lambda: self._api().get_order_detail(self.account_id, client_order_id), "detail")
        except Exception as exc:  # noqa: BLE001
            logger.info("manual stop: detail %s failed: %s", client_order_id, str(exc)[:200])
            return None
        rows = flatten_orders(payload)
        return rows[0] if rows else None

    def place(self, body: dict[str, Any]) -> str:
        payload = self._call(lambda: self._api().place_option(self.account_id, [body]), "place")
        if isinstance(payload, dict) and payload.get("order_id"):
            return str(payload["order_id"])
        return str(body["client_order_id"])

    def cancel(self, client_order_id: str) -> None:
        self._call(lambda: self._api().cancel_option(self.account_id, client_order_id), "cancel")

    def replace(self, client_order_id: str, *, stop: float, limit: float, quantity: int) -> None:
        """Modify one resting option stop in place.

        On failure this raises and the previous order is left working. Callers
        must not place a second sell until they have seen this order leave
        the working set.
        """
        body = {
            "client_order_id": str(client_order_id)[:32],
            "quantity": str(int(quantity)),
            "stop_price": f"{float(stop):.2f}",
            "limit_price": f"{float(limit):.2f}",
            "time_in_force": "DAY",
        }
        api = self._api()
        meth = getattr(api, "replace_option", None)
        if not callable(meth):
            raise RuntimeError("replace_option unsupported")
        self._call(lambda: meth(self.account_id, [body]), "replace")

    def ownership(self) -> tuple[str, dict[str, float]] | None:
        """("bot", qty the bots own) on live; ("manual", test-buy qty) on paper. None = unknown."""
        from odte_scanner.trading.webull import WebullBroker

        end = ct_now().date()
        start = end - timedelta(days=HISTORY_DAYS if self.live else 10)
        rows = WebullBroker.order_history(self.broker, start.isoformat(), end.isoformat(), max_pages=20)
        if rows is None:
            return None
        if not self.live:
            return "manual", bot_net_from_history(rows, PAPER_MANUAL_PREFIXES)
        owned = bot_net_from_history(rows)
        if self.live and self.sniper_ledger is not None:
            try:
                from odte_scanner.trading.sniper_live import SniperLiveBroker

                if self._sniper_reader is None:
                    self._sniper_reader = SniperLiveBroker(
                        app_key=None, app_secret=None, account_id=None, ledger_path=self.sniper_ledger, enabled=False
                    )
                else:
                    self._sniper_reader.reload()
                for contract, qty in self._sniper_reader._own_net_qty().items():
                    owned[contract] = max(owned.get(contract, 0.0), float(qty))
            except Exception as exc:  # noqa: BLE001
                logger.warning("manual stop: sniper ledger unreadable: %s", exc)
                return None
        return "bot", owned


# ---------------------------------------------------------------- watcher
class ManualStopWatcher:
    def __init__(
        self,
        gateway: Any,
        *,
        mode: str,
        state_path: Path,
        notify: Callable[[str], Any] | None = None,
        pct: float = 0.15,
        gap: float = 0.05,
        style: str = "auto",
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], Any] | None = None,
        baseline_path: Path | None = None,
        lotto_max_cost: float = 0.50,
        lotto_min_dte: int = 2,
        lotto_activate_pct: float = 1.00,
        lotto_trail_factor: float = 0.75,
        runner_enabled: bool = True,
        runner_min_dte: int = 2,
        runner_trigger_pct: float = 1.00,
        runner_keep_fraction: float = 0.25,
    ):
        self.gw = gateway
        # Live/observe only: contracts held when live mode first started.
        if baseline_path is None and mode in {"live", "observe"}:
            baseline_path = OUTPUTS / BASELINE_NAME
        self.baseline_path = Path(baseline_path) if baseline_path else None
        self.baseline: set[str] | None = None
        self._baseline_alerted = False
        self.mode = mode
        self.state_path = Path(state_path)
        self.notify_fn = notify
        self.pct = pct
        self.gap = gap
        self.style = style if style in {"auto", "stop_limit", "watch"} else "auto"
        self.lotto_max_cost = float(lotto_max_cost)
        self.lotto_min_dte = int(lotto_min_dte)
        self.lotto_activate_pct = float(lotto_activate_pct)
        self.lotto_trail_factor = float(lotto_trail_factor)
        self.runner_enabled = bool(runner_enabled)
        self.runner_min_dte = int(runner_min_dte)
        self.runner_trigger_pct = float(runner_trigger_pct)
        self.runner_keep_fraction = float(runner_keep_fraction)
        self._clock = clock or time.time
        self._sleep = sleeper or time.sleep
        self.state = self._load()
        self._owned: dict[str, float] | None = None
        self._owned_sig: str | None = None
        self._owned_at = 0.0
        self.events: list[dict[str, Any]] = []

    # -- persistence
    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.state_path.read_text())
            if isinstance(data, dict):
                data.setdefault("stops", {})
                return data
        except Exception:  # noqa: BLE001
            pass
        return {"stops": {}, "style": None}

    def save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1, sort_keys=True))
        os.replace(tmp, self.state_path)

    @property
    def placing(self) -> bool:
        return self.mode in {"live", "paper"}

    def _alert(self, text: str, **event: Any) -> None:
        tag = {"live": "[MANUAL STOP]", "paper": "[MANUAL STOP · PAPER]", "observe": "[MANUAL STOP · OBSERVE]"}.get(
            self.mode, "[MANUAL STOP]"
        )
        stamp = ct_now().strftime("%-I:%M %p CT")
        line = f"{tag} {text} ({stamp})"
        self.events.append({"text": line, **event})
        logger.info("%s", line)
        if self.notify_fn:
            try:
                self.notify_fn(line)
            except Exception as exc:  # noqa: BLE001
                logger.info("manual stop alert not sent: %s", exc)

    def _alert_once(self, rec: dict[str, Any], key: str, text: str, **event: Any) -> None:
        seen = rec.setdefault("alerted", [])
        if key in seen:
            return
        seen.append(key)
        self._alert(text, **event)

    @staticmethod
    def _label(pos: dict[str, Any]) -> str:
        right = "C" if str(pos.get("right") or "").upper() in {"C", "CALL"} else "P"
        strike = float(pos.get("strike") or 0)
        strike_s = f"{strike:g}"
        exp = str(pos.get("expiry") or "")[5:10].replace("-", "/")
        return f"{pos.get('symbol')} {strike_s}{right} {exp}"

    def _style(self) -> str:
        if self.style != "auto":
            return self.style
        return self.state.get("style") or "stop_limit"

    # -- ownership
    def _owned_for(self, positions: dict[str, dict[str, Any]]) -> tuple[str, dict[str, float]] | None:
        sig = json.dumps(sorted((c, p["quantity"]) for c, p in positions.items()))
        if self._owned is not None and sig == self._owned_sig and self._clock() - self._owned_at < 600:
            return self._owned
        owned = self.gw.ownership()
        if owned is None:
            return None
        self._owned, self._owned_sig = owned, sig
        self._owned_at = self._clock()
        return owned

    # -- live baseline (new contracts only)
    @property
    def uses_baseline(self) -> bool:
        return self.mode in {"live", "observe"} and self.baseline_path is not None

    def _baseline_fail(self, why: str) -> bool:
        logger.warning("manual stop: live baseline unavailable (%s); placing nothing", why)
        if not self._baseline_alerted:
            self._baseline_alerted = True
            self._alert(
                f"Live baseline unavailable ({why}). No live stops will be placed or changed until it is fixed.",
                kind="baseline_missing",
            )
        return False

    def ensure_baseline(self) -> bool:
        """True when the live baseline is loaded. Creates it once if missing."""
        if not self.uses_baseline:
            return True
        if self.baseline is not None:
            return True
        path = self.baseline_path
        assert path is not None
        if path.exists():
            try:
                data = json.loads(path.read_text())
                contracts = data["contracts"]
                if not isinstance(contracts, list) or not all(isinstance(c, str) for c in contracts):
                    raise ValueError("contracts must be a list of symbols")
            except Exception as exc:  # noqa: BLE001
                return self._baseline_fail(f"baseline file unreadable: {type(exc).__name__}")
            self.baseline = set(contracts)
            self._baseline_alerted = False
            return True
        rows = self.gw.positions()
        if rows is None or not isinstance(rows, list):
            return self._baseline_fail("could not read live positions")
        contracts = sorted({str(r["contract"]) for r in rows if isinstance(r, dict) and r.get("contract") and float(r.get("quantity") or 0) > 0})
        payload = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "created_ct": ct_now().isoformat(),
            "note": "Option contracts held in the live account when live manual-stop mode first started. Never refreshed. These contracts never get a manual stop.",
            "contracts": contracts,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Exclusive create: never overwrite an existing baseline.
            with open(path, "x") as fh:
                fh.write(json.dumps(payload, indent=1, sort_keys=True))
        except FileExistsError:
            return self.ensure_baseline()
        except Exception as exc:  # noqa: BLE001
            return self._baseline_fail(f"could not write baseline: {type(exc).__name__}")
        self.baseline = set(contracts)
        self._baseline_alerted = False
        self._alert(
            f"Live baseline saved: {len(contracts)} contract(s) already held will never get a stop. Only contracts opened after this get the 15% stop.",
            kind="baseline_created",
        )
        return True

    # -- main tick
    def tick(self, now: datetime | None = None) -> dict[str, Any]:
        session = session_state(now)
        today = ct_now(now).date().isoformat()
        if self.uses_baseline and not self.ensure_baseline():
            return {"skipped": "live baseline unavailable"}
        if session == "closed":
            return {"skipped": "session closed"}
        rows = self.gw.positions()
        if rows is None:
            return {"skipped": "positions unavailable"}
        positions = {str(r["contract"]): r for r in rows if r.get("contract") and float(r.get("quantity") or 0) > 0}
        stops: dict[str, dict[str, Any]] = self.state["stops"]
        if not positions and not stops:
            return {"positions": 0}
        orders = self.gw.open_orders()
        if orders is None:
            return {"skipped": "open orders unavailable"}
        working = [o for o in orders if o["status"] in WORKING and o.get("contract")]
        owned = self._owned_for(positions) if positions else ("bot", {})
        if owned is None:
            return {"skipped": "bot ownership unknown"}
        summary: dict[str, Any] = {"positions": len(positions), "actions": []}
        baseline = self.baseline if self.uses_baseline else None
        if baseline:
            skipped = sorted(c for c in set(positions) | set(stops) if c in baseline)
            if skipped:
                summary["baseline_skipped"] = skipped
        for contract in sorted(set(positions) | set(stops)):
            if baseline is not None and contract in baseline:
                continue  # held before live mode started: never place, modify or cancel
            try:
                act = self._handle(contract, positions.get(contract), working, owned, session, today, now)
            except Exception as exc:  # noqa: BLE001
                logger.exception("manual stop %s failed: %s", contract, exc)
                act = f"error {type(exc).__name__}"
            if act:
                summary["actions"].append(f"{contract}: {act}")
        self.save()
        return summary

    def _ours(self, contract: str, working: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            o
            for o in working
            if o["contract"] == contract and o["side"] == "SELL" and o["client_order_id"].startswith(OWN_PREFIX)
        ]

    def _cancel(self, cid: str) -> bool:
        """Cancel one order. True only when open orders show it is not working.

        A failed or empty order-detail read is not proof the cancel landed.
        Callers that would place a replacement must not do so when this is false.
        """
        if not self.placing:
            return True
        try:
            self.gw.cancel(cid)
        except Exception as exc:  # noqa: BLE001
            logger.warning("manual stop cancel %s failed: %s", cid, str(exc)[:200])
            return False
        return self._await_gone(cid)

    def _handle(
        self,
        contract: str,
        pos: dict[str, Any] | None,
        working: list[dict[str, Any]],
        owned: tuple[str, dict[str, float]],
        session: str,
        today: str,
        now: datetime | None = None,
    ) -> str | None:
        stops = self.state["stops"]
        rec = stops.get(contract)
        ours = self._ours(contract, working)

        # 1. Position gone: cancel what is left, report a fill.
        if pos is None:
            if rec is None:
                return None
            label = rec.get("label") or contract
            for o in ours:
                self._cancel(o["client_order_id"])
            cid = rec.get("cid")
            detail = self.gw.order_detail(cid) if cid and not ours else None
            if detail and detail["status"] in DONE_FILLED:
                self._alert(
                    format_stop_filled(
                        label,
                        detail,
                        entry=stop_fill_entry(rec, None),
                        fallback_qty=rec.get("qty"),
                    ),
                    kind="filled",
                    contract=contract,
                    cid=cid,
                    filled_price=detail.get("filled_price"),
                )
            elif ours:
                self._alert(f"{label} closed by you. Stop cancelled ({ours[0]['client_order_id']}).", kind="cancelled", contract=contract, cid=ours[0]["client_order_id"])
            else:
                self._alert(f"{label} closed. No stop left to cancel.", kind="closed", contract=contract, cid=cid)
            stops.pop(contract, None)
            return "closed"

        held = float(pos.get("quantity") or 0)
        cost = _f(pos.get("cost"))
        label = self._label(pos)
        kind, table = owned
        if kind == "manual":
            manual = int(min(held, float(table.get(contract, 0.0))))
            bot_qty = held - manual
        else:
            bot_qty = float(table.get(contract, 0.0))
            manual = int(max(0.0, held - bot_qty))
        if rec is None:
            rec = stops[contract] = {"label": label, "first_seen": today}
        rec["label"] = label

        # 2. Our previous stop vanished while the position is still open.
        # Open orders for this tick were read successfully. If our id is not
        # in that list, the position has no resting stop, even when a cancel
        # we sent only showed up after the confirm window.
        cid = rec.get("cid")
        if cid and not any(o["client_order_id"] == cid for o in ours):
            detail = None
            try:
                detail = self.gw.order_detail(cid)
            except Exception as exc:  # noqa: BLE001
                logger.info("manual stop detail %s failed: %s", cid, str(exc)[:200])
            status = str((detail or {}).get("status") or "")
            our_cancel = bool(rec.get("we_cancelled"))
            if status in DONE_FILLED or (detail and (detail.get("filled_quantity") or 0) > 0):
                self._alert(
                    format_stop_filled(
                        label,
                        detail,
                        entry=stop_fill_entry(rec, pos),
                        remaining=held,
                        fallback_qty=rec.get("qty"),
                    ),
                    kind="filled",
                    contract=contract,
                    cid=cid,
                    filled_price=(detail or {}).get("filled_price"),
                )
            elif status and rec.get("placed_day") == today and not our_cancel:
                rec["user_cancelled"] = {"day": today, "qty": held}
                self._alert(
                    f"You cancelled the stop on {label}. I won't re-place it today unless the size changes.",
                    kind="user_cancel",
                    contract=contract,
                    cid=cid,
                )
            elif our_cancel:
                rec.pop("trail_retry_after", None)
                rec.pop("retry_after", None)
            rec["cid"] = None
            rec.pop("we_cancelled", None)

        if manual <= 0:
            for o in ours:  # bot-only contract: never ours to protect
                self._cancel(o["client_order_id"])
            if bot_qty > 0:
                rec["skip"] = "bot position"
            return None if not ours else "bot-owned, cancelled"
        if cost is None:
            self._alert_once(rec, "nocost", f"{label}: Webull shows no average cost, so no stop placed.")
            return None

        _note_high_water(rec, _sellable_premium(pos))
        self._flush_trail_alert(rec)
        dte = option_dte(str(pos.get("expiry") or ""), now)
        rec["dte"] = dte
        self._latch_lotto(rec, cost, dte)

        uc = rec.get("user_cancelled")
        if uc and uc.get("day") == today and float(uc.get("qty") or 0) == held:
            return None
        rec.pop("user_cancelled", None)

        others = [
            o
            for o in working
            if o["contract"] == contract and o["side"] == "SELL" and not o["client_order_id"].startswith(OWN_PREFIX)
        ]
        other_qty = sum(max(0.0, o["quantity"] - o["filled_quantity"]) for o in others)
        want = int(min(manual, held - other_qty))
        special = self._manage_lotto_and_runner(
            contract, pos, rec, ours, others, want, cost, dte, session, today, now
        )
        if special is not _CONTINUE:
            return special
        ours = [o for o in ours if not self._is_runner_sell(o, rec)]
        prices = stop_prices(cost, self.pct, self.gap)
        trail_only = bool(rec.get("lotto_trail"))
        if prices is None and not trail_only:
            self._alert_once(rec, f"cheap{cost}", f"{label}: avg ${cost:.2f} is too cheap for a 15% stop. No stop placed.", kind="skip_cheap")
            return None
        stop, limit = prices if prices is not None else (0.0, 0.0)

        if want <= 0:
            for o in ours:
                rec["we_cancelled"] = True
                self._cancel(o["client_order_id"])
            if others:
                self._alert_once(
                    rec,
                    f"own{held}",
                    f"{label}: you already have a sell order resting ({others[0]['order_type'] or 'order'}), so I didn't add a stop.",
                    kind="user_order",
                )
            return "covered by your order"

        style = self._style()
        # Keep exactly one of ours. Cancel extras (duplicates after a crash).
        keep = None
        for o in ours:
            if keep is None and (rec.get("cid") in (None, o["client_order_id"])):
                keep = o
            else:
                rec["we_cancelled"] = True
                self._cancel(o["client_order_id"])
        if keep is not None:
            rec["cid"] = keep["client_order_id"]
            same_qty = int(keep["quantity"] - keep["filled_quantity"]) == want
            same_cost = rec.get("cost") is not None and abs(float(rec["cost"]) - cost) < 0.005
            if rec.get("placed_stop") is None and keep.get("stop_price") is not None:
                # Adopted after a restart with no state: trust it when it matches.
                rec["placed_stop"], rec["placed_limit"] = keep["stop_price"], keep["limit_price"]
                rec["cost"] = cost if abs((keep["stop_price"] or 0) - stop) < 0.011 else rec.get("cost")
                same_cost = rec.get("cost") is not None and abs(float(rec["cost"]) - cost) < 0.005
            settled = self._settle_inflight(rec, keep)
            if settled == "wait":
                return None
            if settled == "stuck":
                # The replace was accepted and the stop is still the old price.
                # That is the broker ignoring stop_price, not the owner editing.
                self.state["stop_replace"] = "cancel"
                return self._maybe_raise_trail(contract, pos, rec, keep, want, cost, style, today)
            edited = (
                keep.get("stop_price") is not None
                and rec.get("placed_stop") is not None
                and abs(float(keep["stop_price"]) - float(rec["placed_stop"])) > 0.001
            )
            if settled == "retry":
                edited = False
            if same_qty and (same_cost or edited):
                if edited:
                    if not rec.get("edit_seen"):
                        rec["edit_seen"] = True
                        self._alert(f"You edited the stop on {label} to ${keep['stop_price']:.2f}. Keeping your edit.", kind="user_edit")
                    return None
                return self._maybe_raise_trail(contract, pos, rec, keep, want, cost, style, today)
            if session != "place":
                return None
            # Size or average changed: cancel, then place. Once the trail is
            # on, the new order keeps the higher stop instead of dropping to -15%.
            # Do not place until open orders show the old sell is gone. A failed
            # or empty status read is not that proof.
            quote = self._desired_protection(cost, rec, resting=_f(keep.get("stop_price")))
            if quote is None:
                return None
            q_stop, q_limit = quote[0], quote[1]
            old_cid = keep["client_order_id"]
            old_stop_px = _f(keep.get("stop_price"))
            old_limit_px = _f(keep.get("limit_price"))
            rec["we_cancelled"] = True
            if not self._cancel(old_cid):
                return "replace pending cancel"
            rec["cid"] = None
            rec.pop("edit_seen", None)
            rec.pop("trail_retry_after", None)
            if old_stop_px is None:
                return self._place(
                    contract, pos, rec, want, cost, q_stop, q_limit, style, today,
                    change=True, trail=bool(rec.get("trail_active")),
                )
            return self._place_or_restore(
                contract, pos, rec, want, cost, q_stop, q_limit, style, today,
                change=True, trail=bool(rec.get("trail_active")),
                previous_stop=old_stop_px, previous_limit=old_limit_px,
            )

        if session != "place":
            return None
        quote = self._desired_protection(cost, rec, resting=_f(rec.get("placed_stop")))
        if quote is None:
            return None
        q_stop, q_limit = quote[0], quote[1]
        if style == "watch":
            return self._watch(contract, pos, rec, want, cost, q_stop, q_limit, today)
        return self._place(
            contract, pos, rec, want, cost, q_stop, q_limit, style, today,
            change=False, trail=bool(rec.get("trail_active")),
        )

    def _desired_protection(
        self,
        cost: float,
        rec: dict[str, Any],
        *,
        resting: float | None,
    ) -> tuple[float, float, str] | None:
        """(stop, Limit, kind) for this cost and the stored high-water mark.

        kind is ``initial`` before +20%, ``trail`` when the quote is a raise
        worth sending, and ``hold`` when the trail is on but the stop should
        stay where it is. Before the trail arms, a new average cost can lower
        the 15% stop. After it arms, the result is never below the resting stop.
        """
        arm, keep_frac = self._trail_params(rec)
        trailed = trail_stop(cost, _f(rec.get("high_water")) or 0.0, arm=arm, keep=keep_frac)
        trail_only = bool(rec.get("lotto_trail"))
        base = stop_prices(cost, self.pct, self.gap)
        if trail_only:
            if trailed is None:
                return None
            lim = limit_below(trailed, self.gap)
            if lim is None:
                return None
            rec["trail_active"] = True
            stop, limit, kind = trailed, lim, "trail"
        else:
            if base is None:
                return None
            stop, limit = base
            kind = "initial"
            if trailed is not None:
                lim = limit_below(trailed, self.gap)
                if lim is not None and trailed + 1e-9 >= stop:
                    rec["trail_active"] = True
                    if trailed > stop + 1e-9:
                        stop, limit, kind = trailed, lim, "trail"
        if rec.get("trail_active"):
            floor = resting if resting is not None else (_f(rec.get("placed_stop")) or 0.0)
            if floor > stop + 1e-9:
                lim = limit_below(floor, self.gap)
                if lim is not None:
                    stop, limit, kind = floor, lim, "hold"
        if resting is not None and kind == "trail" and not trail_raise_ok(resting, stop):
            lim = limit_below(resting, self.gap)
            if lim is None:
                return stop, limit, "hold"
            return resting, lim, "hold"
        return stop, limit, kind

    def _trail_params(self, rec: dict[str, Any]) -> tuple[float, float]:
        if rec.get("lotto_trail"):
            return self.lotto_activate_pct, self.lotto_trail_factor
        return TRAIL_ARM, TRAIL_KEEP

    def _latch_lotto(self, rec: dict[str, Any], cost: float, dte: int | None) -> None:
        """Classify once. A cheap multi-day open stays a lotto as DTE falls."""
        if "lotto_mode" in rec:
            return
        rec["lotto_mode"] = bool(
            cost <= self.lotto_max_cost + 1e-9 and dte is not None and dte >= self.lotto_min_dte
        )

    @staticmethod
    def _is_runner_sell(order: dict[str, Any], rec: dict[str, Any]) -> bool:
        cid = str(order.get("client_order_id") or "")
        if cid and cid == str(rec.get("runner_cid") or ""):
            return True
        order_type = str(order.get("order_type") or "").upper()
        tagged = bool(rec.get("runner_intent") or rec.get("runner_taken") or rec.get("runner_mode"))
        return tagged and order_type == "LIMIT" and order.get("stop_price") in (None, 0, 0.0)

    def _stop_orders(self, ours: list[dict[str, Any]], rec: dict[str, Any]) -> list[dict[str, Any]]:
        return [o for o in ours if not self._is_runner_sell(o, rec)]

    def _manage_lotto_and_runner(
        self,
        contract: str,
        pos: dict[str, Any],
        rec: dict[str, Any],
        ours: list[dict[str, Any]],
        others: list[dict[str, Any]],
        want: int,
        cost: float,
        dte: int | None,
        session: str,
        today: str,
        now: datetime | None,
    ) -> Any:
        """Lotto skip, runner carve-out, and runner ride. ``_CONTINUE`` = normal stops."""
        stops = self._stop_orders(ours, rec)
        if rec.get("runner_intent") or rec.get("runner_cid"):
            progressed = self._continue_runner_take(contract, pos, rec, ours, want, cost, today)
            if progressed is not _CONTINUE:
                return progressed
        if rec.get("runner_mode"):
            if dte is None or dte > 0:
                return self._ride_runner(contract, rec, stops, want, cost)
            rec["expiry_trail"] = True
            rec.pop("lotto_trail", None)
            if not rec.get("expiry_trail_alerted"):
                rec["expiry_trail_alerted"] = True
                self._alert(
                    (
                        f"RUNNER EXPIRY {rec['label']}: expiration day. Trailing stop re-armed on "
                        f"{want} house-money contract(s) (avg ${cost:.2f})."
                    ),
                    kind="runner_expiry",
                    contract=contract,
                    qty=want,
                )
            return _CONTINUE

        high = _f(rec.get("high_water")) or 0.0
        doubled_runner = premium_reached(cost, high, self.runner_trigger_pct)
        doubled_lotto = premium_reached(cost, high, self.lotto_activate_pct)

        if rec.get("lotto_mode") and not rec.get("lotto_activated") and not doubled_lotto:
            return self._watch_lotto(contract, rec, stops, want, cost, dte)

        if rec.get("lotto_mode") and doubled_lotto:
            rec["lotto_activated"] = True

        take_runner = (
            self.runner_enabled
            and not rec.get("runner_taken")
            and not rec.get("runner_mode")
            and want >= 2
            and dte is not None
            and dte >= self.runner_min_dte
            and doubled_runner
        )
        if take_runner:
            if others:
                self._alert_once(
                    rec,
                    f"runner-own{want}",
                    (
                        f"{rec['label']}: house-money runner is ready, but you already have a sell "
                        f"order resting, so I didn't sell the extra contracts."
                    ),
                    kind="runner_blocked",
                )
                return "runner blocked by your order"
            return self._take_runner(contract, pos, rec, stops, want, cost, session, today)

        if rec.get("lotto_mode") and rec.get("lotto_activated") and want == 1:
            rec["lotto_trail"] = True
            return _CONTINUE
        if rec.get("lotto_mode") and rec.get("lotto_activated") and want >= 2 and not self.runner_enabled:
            rec["lotto_trail"] = True
            return _CONTINUE
        if rec.get("lotto_mode") and not rec.get("lotto_activated"):
            return self._watch_lotto(contract, rec, stops, want, cost, dte)
        return _CONTINUE

    def _watch_lotto(
        self,
        contract: str,
        rec: dict[str, Any],
        stops: list[dict[str, Any]],
        want: int,
        cost: float,
        dte: int | None,
    ) -> str:
        if not self._cancel_stops(rec, stops):
            return "lotto pending cancel"
        rec["qty"] = want
        rec["cost"] = cost
        rec["style"] = "lotto"
        dte_s = "?" if dte is None else str(dte)
        arm_px = cost * (1.0 + self.lotto_activate_pct)
        self._alert_once(
            rec,
            "lotto_watch",
            (
                f"LOTTO WATCH {rec['label']}: SELL {want} avg ${cost:.2f}, {dte_s} DTE. "
                f"No tight stop; entry cost is the risk cap. Profit protection arms at "
                f"${arm_px:.2f} (+{self.lotto_activate_pct * 100:.0f}%)."
            ),
            kind="lotto_watch",
            contract=contract,
            qty=want,
            cost=cost,
            dte=dte,
        )
        return "lotto watch"

    def _ride_runner(
        self,
        contract: str,
        rec: dict[str, Any],
        stops: list[dict[str, Any]],
        want: int,
        cost: float,
    ) -> str:
        if not self._cancel_stops(rec, stops):
            return "runner pending cancel"
        rec["qty"] = want
        rec["cost"] = cost
        rec["style"] = "runner"
        self._alert_once(
            rec,
            "runner_ride",
            (
                f"HOUSE MONEY {rec['label']}: riding {want} runner contract(s) with no tight stop "
                f"until expiration day (avg ${cost:.2f})."
            ),
            kind="runner_ride",
            contract=contract,
            qty=want,
        )
        return "runner ride"

    def _cancel_stops(self, rec: dict[str, Any], stops: list[dict[str, Any]]) -> bool:
        ok = True
        for order in stops:
            rec["we_cancelled"] = True
            if not self._cancel(order["client_order_id"]):
                ok = False
            elif rec.get("cid") == order["client_order_id"]:
                rec["cid"] = None
        return ok

    def _take_runner(
        self,
        contract: str,
        pos: dict[str, Any],
        rec: dict[str, Any],
        stops: list[dict[str, Any]],
        want: int,
        cost: float,
        session: str,
        today: str,
    ) -> str:
        keep = runner_keep_qty(want, self.runner_keep_fraction)
        sell_qty = want - keep
        if sell_qty < 1 or keep < 1:
            return None
        limit = marketable_sell_limit(pos)
        if limit is None:
            self._alert_once(
                rec,
                "runner_noquote",
                f"{rec['label']}: house-money runner is ready, but there is no sellable bid yet. Retrying.",
                kind="runner_wait",
            )
            return "runner wait quote"
        if not self.placing:
            self._alert_once(
                rec,
                f"obs-runner{want}",
                (
                    f"would take house-money runner on {rec['label']}: SELL {sell_qty} Limit ${limit:.2f}, "
                    f"keep {keep} (avg ${cost:.2f})"
                ),
                kind="observe",
            )
            return "observe runner"
        if session not in {"place", "late"}:
            return None
        if not self._cancel_stops(rec, stops):
            return "runner pending cancel"
        rec["runner_intent"] = {
            "qty": want,
            "sell_qty": sell_qty,
            "keep_qty": keep,
            "cost": cost,
            "limit": limit,
        }
        rec["runner_taken"] = True  # persist before the sell so a restart cannot fire twice
        return self._place_runner_sell(contract, pos, rec, sell_qty, keep, cost, limit, today)

    def _continue_runner_take(
        self,
        contract: str,
        pos: dict[str, Any],
        rec: dict[str, Any],
        ours: list[dict[str, Any]],
        want: int,
        cost: float,
        today: str,
    ) -> Any:
        intent = rec.get("runner_intent") if isinstance(rec.get("runner_intent"), dict) else {}
        keep = int(intent.get("keep_qty") or rec.get("runner_qty") or 0)
        cid = str(rec.get("runner_cid") or "")
        working = [o for o in ours if self._is_runner_sell(o, rec) or (cid and o["client_order_id"] == cid)]
        if keep <= 0 and rec.get("runner_taken") and want >= 2:
            keep = runner_keep_qty(want, self.runner_keep_fraction)
        if keep <= 0:
            rec.pop("runner_intent", None)
            rec.pop("runner_cid", None)
            return _CONTINUE
        if want <= keep:
            rec["runner_mode"] = True
            rec["runner_qty"] = want
            rec.pop("runner_intent", None)
            rec.pop("runner_cid", None)
            rec["cid"] = None
            return _CONTINUE
        if working:
            live = working[0]
            rec["runner_cid"] = live["client_order_id"]
            left = int(max(0.0, float(live.get("quantity") or 0) - float(live.get("filled_quantity") or 0)))
            if left > 0:
                return "runner sell working"
        detail = None
        if cid:
            try:
                detail = self.gw.order_detail(cid)
            except Exception as exc:  # noqa: BLE001
                logger.info("manual stop runner detail %s failed: %s", cid, str(exc)[:200])
                return "runner wait detail"
        status = str((detail or {}).get("status") or "")
        filled = float((detail or {}).get("filled_quantity") or 0)
        if status in DONE_FILLED or filled > 0:
            # Fill landed; wait for the position quantity to catch up before selling more.
            if want > keep:
                return "runner wait fill"
        # Sell left the book with contracts still above the runner size: retry the rest.
        sell_qty = want - keep
        limit = marketable_sell_limit(pos) or _f(intent.get("limit"))
        if limit is None:
            return "runner wait quote"
        if not self.placing:
            return "observe runner"
        return self._place_runner_sell(contract, pos, rec, sell_qty, keep, cost, float(limit), today)

    def _place_runner_sell(
        self,
        contract: str,
        pos: dict[str, Any],
        rec: dict[str, Any],
        sell_qty: int,
        keep: int,
        cost: float,
        limit: float,
        today: str,
    ) -> str:
        label = rec["label"]
        if self._clock() < float(rec.get("retry_after") or 0):
            return "backoff"
        found = self._working_ms_sell(contract)
        if found is _UNKNOWN_ORDERS:
            rec["retry_after"] = self._clock() + ERROR_BACKOFF_SEC
            return "runner wait orders"
        if isinstance(found, dict) and self._is_runner_sell(found, rec):
            rec["runner_cid"] = found["client_order_id"]
            return "runner sell working"
        if isinstance(found, dict) and not self._is_runner_sell(found, rec):
            # A stop is still working. Do not send the carve-out beside it.
            return "runner pending cancel"
        cid = new_client_id()
        body = build_stop_body(client_order_id=cid, position=pos, quantity=sell_qty, stop=None, limit=limit)
        try:
            order_id = self.gw.place(body)
        except Exception as exc:  # noqa: BLE001
            err = str(exc)[:300]
            if is_tick_reject(exc):
                limit = nickel(limit)
                if limit <= 0:
                    return self._place_failed(rec, label, err)
                cid = new_client_id()
                body = build_stop_body(client_order_id=cid, position=pos, quantity=sell_qty, stop=None, limit=limit)
                try:
                    order_id = self.gw.place(body)
                except Exception as exc2:  # noqa: BLE001
                    seen = self._keep_runner_if_working(contract, rec)
                    if seen:
                        return seen
                    return self._place_failed(rec, label, str(exc2)[:300])
            else:
                seen = self._keep_runner_if_working(contract, rec)
                if seen:
                    return seen
                return self._place_failed(rec, label, err)
        rec["runner_cid"] = cid
        rec["runner_order_id"] = order_id
        rec["placed_day"] = today
        rec.pop("retry_after", None)
        proceeds = sell_qty * float(limit) * 100.0
        cost_back = sell_qty * float(cost) * 100.0
        self._alert(
            (
                f"HOUSE MONEY {label}: sold {sell_qty} at Limit ${limit:.2f} "
                f"(~${proceeds:.0f} proceeds, ~${cost_back:.0f} cost recovered). "
                f"Kept {keep} as the house-money runner. No tight stop until expiration day."
            ),
            kind="runner_take",
            contract=contract,
            cid=cid,
            order_id=order_id,
            qty=sell_qty,
            keep=keep,
            limit=limit,
        )
        return "runner take"

    def _keep_runner_if_working(self, contract: str, rec: dict[str, Any]) -> str | None:
        found = self._working_ms_sell(contract)
        if found is _UNKNOWN_ORDERS:
            return "runner wait orders"
        if isinstance(found, dict):
            rec["runner_cid"] = found.get("client_order_id")
            rec["runner_taken"] = True
            self._alert_once(
                rec,
                f"runnerkept{found.get('client_order_id')}",
                (
                    f"HOUSE MONEY {rec['label']}: the runner sell call failed but "
                    f"{found.get('client_order_id')} is already working. Not placing another."
                ),
                kind="already_working",
            )
            return "runner sell working"
        return None

    def _settle_inflight(self, rec: dict[str, Any], keep: dict[str, Any]) -> str:
        """ok | wait | stuck. A replace we sent is not the owner editing the stop.

        'stuck' means the broker is still showing the stop we tried to raise
        away from. The caller cancels and replaces instead of freezing the trail.
        """
        inflight = rec.get("trail_inflight")
        if not isinstance(inflight, dict) or keep.get("stop_price") is None:
            return "ok"
        broker = float(keep["stop_price"])
        sent = float(inflight.get("stop") or 0)
        prior = float(inflight.get("from") or 0)
        if abs(broker - sent) <= 0.001:
            rec["placed_stop"] = broker
            if keep.get("limit_price") is not None:
                rec["placed_limit"] = float(keep["limit_price"])
            rec.pop("trail_inflight", None)
            self._announce_trail_move(rec, prior, broker)
            return "ok"
        if abs(broker - prior) <= 0.001:
            age = self._clock() - float(inflight.get("at") or 0)
            if age < TRAIL_REPLACE_SETTLE_SEC:
                return "wait"
            return "stuck"
        # Some other price: the owner edited. Do not keep fighting it.
        rec.pop("trail_inflight", None)
        return "ok"

    def _announce_trail(self, rec: dict[str, Any], text: str, *, activation: bool, stop: float) -> None:
        """Activation alerts go out immediately. Later raises are one per minute."""
        now = self._clock()
        last = float(rec.get("trail_alert_at") or 0.0)
        if not activation and last and now - last < TRAIL_ALERT_GAP_SEC:
            rec["trail_alert_pending"] = text
            return
        rec["trail_alert_at"] = now
        rec.pop("trail_alert_pending", None)
        self._alert(text, kind="trail_on" if activation else "trail_up", stop=stop)

    def _flush_trail_alert(self, rec: dict[str, Any]) -> None:
        text = rec.get("trail_alert_pending")
        if not text:
            return
        now = self._clock()
        last = float(rec.get("trail_alert_at") or 0.0)
        if last and now - last < TRAIL_ALERT_GAP_SEC:
            return
        rec["trail_alert_at"] = now
        rec.pop("trail_alert_pending", None)
        self._alert(str(text), kind="trail_up")

    def _maybe_raise_trail(
        self,
        contract: str,
        pos: dict[str, Any],
        rec: dict[str, Any],
        keep: dict[str, Any],
        qty: int,
        cost: float,
        style: str,
        today: str,
    ) -> str | None:
        """Raise the resting ms- stop, or leave it. Never adds a second sell."""
        if keep.get("stop_price") is None:
            return None
        if str(keep.get("order_type") or "STOP_LOSS_LIMIT").upper() not in {"STOP_LOSS_LIMIT", "STOP_LOSS", ""}:
            return None
        resting = float(keep["stop_price"])
        quote = self._desired_protection(cost, rec, resting=resting)
        if quote is None or quote[2] != "trail":
            return None
        new_stop, new_limit, _kind = quote
        if self._clock() < float(rec.get("trail_retry_after") or 0):
            return "trail backoff"
        if not self.placing:
            self._alert_once(
                rec,
                f"obs-trail{new_stop}",
                f"would raise stop on {rec['label']} to ${new_stop:.2f}, Limit ${new_limit:.2f} (high ${float(rec.get('high_water') or 0):.2f})",
                kind="observe",
            )
            return "observe trail"
        old_limit = float(keep.get("limit_price") or rec.get("placed_limit") or 0)
        if self.state.get("stop_replace") == "cancel":
            return self._swap_stop(
                contract, pos, rec, str(keep["client_order_id"]), qty, cost, new_stop, new_limit,
                resting, old_limit, style, today, not rec.get("trail_announced"),
            )
        return self._replace_stop(
            contract, pos, rec, keep, qty, cost, new_stop, new_limit, style, today, resting=resting
        )

    def _read_working_stop(self, client_order_id: str) -> tuple[str, float | None, float | None]:
        """('working'|'gone'|'unknown', stop, limit) for one ``ms-`` sell.

        'gone' only when a fresh open-orders read succeeded and this sell is
        not working. A failed call, or an empty order-detail, is 'unknown':
        the order is treated as still live. Detail is never asked to prove
        the order has left.
        """
        try:
            orders = self.gw.open_orders()
        except Exception:  # noqa: BLE001
            return "unknown", None, None
        if not isinstance(orders, list):
            return "unknown", None, None
        cid = str(client_order_id)
        for order in orders:
            if str(order.get("client_order_id") or "") != cid:
                continue
            if str(order.get("side") or "SELL").upper() != "SELL":
                continue
            if str(order.get("status") or "") not in WORKING:
                continue
            return "working", _f(order.get("stop_price")), _f(order.get("limit_price"))
        return "gone", None, None

    def _await_gone(self, client_order_id: str) -> bool:
        """True once open orders show the sell is not working.

        A failed read stops the wait. The caller must not place while this
        is false.
        """
        for _ in range(6):
            state, _stop, _limit = self._read_working_stop(client_order_id)
            if state == "gone":
                return True
            if state == "unknown":
                return False
            self._sleep(0.5)
        return False

    def _replace_stop(
        self,
        contract: str,
        pos: dict[str, Any],
        rec: dict[str, Any],
        keep: dict[str, Any],
        qty: int,
        cost: float,
        new_stop: float,
        new_limit: float,
        style: str,
        today: str,
        *,
        resting: float,
    ) -> str:
        label = rec["label"]
        cid = str(keep["client_order_id"])
        old_limit = float(keep.get("limit_price") or rec.get("placed_limit") or 0)
        hwm = float(rec.get("high_water") or 0)
        activation = not rec.get("trail_announced")
        replacer = getattr(self.gw, "replace", None)
        if not callable(replacer) or self.state.get("stop_replace") == "cancel":
            return self._swap_stop(
                contract, pos, rec, cid, qty, cost, new_stop, new_limit, resting, old_limit, style, today, activation
            )
        try:
            replacer(cid, stop=new_stop, limit=new_limit, quantity=qty)
        except Exception as exc:  # noqa: BLE001
            err = str(exc)[:300]
            logger.warning("manual stop replace %s failed: %s", cid, err[:200])
            if self._unsupported(err):
                state, _seen, _lim = self._read_working_stop(cid)
                # Unknown or still working: cancel-then-place will not send a
                # second sell unless open orders show the old one has left.
                if state != "gone":
                    self.state["stop_replace"] = "cancel"
                    return self._swap_stop(
                        contract, pos, rec, cid, qty, cost, new_stop, new_limit, resting, old_limit, style, today, activation
                    )
            return self._hold_or_restore(
                contract, pos, rec, cid, qty, cost, new_stop, resting, old_limit, style, today, err
            )
        state, seen, seen_limit = self._read_working_stop(cid)
        if state == "working" and seen is not None and seen + 1e-9 >= new_stop:
            # The live stop is already at or above the target. Record that price
            # so the next poll does not look like the owner edited it.
            return self._record_raised_stop(
                rec, cid, qty, cost, seen, seen_limit if seen_limit is not None else new_limit,
                resting, hwm, today, activation,
            )
        if state == "working" and seen is not None and seen + 1e-9 < new_stop:
            # Accepted, but the stop price did not move. Not a user edit.
            self.state["stop_replace"] = "cancel"
            rec["placed_stop"] = seen
            if seen_limit is not None:
                rec["placed_limit"] = seen_limit
            rec["trail_active"] = True
            rec.pop("trail_inflight", None)
            return self._swap_stop(
                contract, pos, rec, cid, qty, cost, new_stop, new_limit, seen, seen_limit or old_limit,
                style, today, activation,
                why=(
                    f"TRAIL ON {label}: Webull left the stop at ${seen:.2f} after the replace. "
                    f"Cancelled that order and placed stop ${new_stop:.2f}, Limit ${new_limit:.2f}."
                    if activation
                    else
                    f"TRAIL UP {label}: Webull left the stop at ${seen:.2f} after the replace. "
                    f"Cancelled that order and placed stop ${new_stop:.2f}, Limit ${new_limit:.2f}."
                ),
            )
        if state == "gone":
            # The replace removed the working sell. The position is naked; place
            # the higher stop. There is no second order beside this one. If that
            # place fails, retry it, then put the previous stop back.
            rec["cid"] = None
            rec.pop("trail_inflight", None)
            rec.pop("retry_after", None)
            restore_limit = self._fallback_limit(resting, old_limit)
            held = (
                f"TRAIL HOLD {label}: the replace removed {cid}, and the new stop at ${new_stop:.2f} did not land. "
                f"Placed the previous stop again at ${resting:.2f}, Limit ${restore_limit or old_limit:.2f}."
            )
            placed = self._place_or_restore(
                contract, pos, rec, qty, cost, new_stop, new_limit, style, today,
                change=True, trail=True,
                previous_stop=resting, previous_limit=restore_limit, restore_note=held,
            )
            if not self._stop_reached(rec, new_stop):
                rec["trail_retry_after"] = self._clock() + ERROR_BACKOFF_SEC
            return placed
        # Could not read the stop back. Do not record the new price, or the
        # next poll will look like the owner edited our order.
        rec["trail_active"] = True
        rec["trail_inflight"] = {"stop": new_stop, "limit": new_limit, "from": resting, "at": self._clock()}
        rec["placed_stop"] = resting
        rec["placed_limit"] = old_limit
        return "trail unverified"

    def _hold_or_restore(
        self,
        contract: str,
        pos: dict[str, Any],
        rec: dict[str, Any],
        cid: str,
        qty: int,
        cost: float,
        new_stop: float,
        resting: float,
        old_limit: float,
        style: str,
        today: str,
        err: str,
    ) -> str:
        """After a failed replace, re-place only if open orders show the sell is gone."""
        label = rec["label"]
        state, _seen, _lim = self._read_working_stop(cid)
        rec["trail_active"] = True
        rec["trail_retry_after"] = self._clock() + ERROR_BACKOFF_SEC
        if state != "gone":
            self._alert_once(
                rec,
                f"trailfail{err[:40]}",
                (
                    f"TRAIL HOLD {label}: could not raise the stop to ${new_stop:.2f} ({err[:120]}). "
                    f"Keeping the live stop at ${resting:.2f}."
                ),
                kind="trail_failed",
                contract=contract,
                cid=cid,
            )
            return "trail replace failed"
        rec["we_cancelled"] = True
        rec["cid"] = None
        rec.pop("trail_inflight", None)
        rec.pop("retry_after", None)
        note = (
            f"TRAIL HOLD {label}: replace failed ({err[:120]}) and open orders no longer show {cid}. "
            f"Placed the previous stop again at ${resting:.2f}, Limit ${old_limit:.2f}."
        )
        restored = self._place(
            contract, pos, rec, qty, cost, resting, old_limit, style, today,
            change=True, note=note, quiet_fail=True,
        )
        if restored == "place failed":
            seen = self._keep_if_working(contract, rec, cost, today)
            if seen == "already placed":
                restored = seen
            elif seen == "unknown":
                self._alert_unprotected(
                    rec,
                    (
                        f"{label} is unprotected: replace failed and open orders could not be read, "
                        f"so the previous stop was not sent again. Retrying next cycle."
                    ),
                )
            else:
                self._alert_unprotected(
                    rec,
                    (
                        f"{label} is unprotected: replace failed and the previous stop at ${resting:.2f} "
                        f"could not be placed. No working stop. Retrying next cycle."
                    ),
                )
        rec["trail_retry_after"] = self._clock() + ERROR_BACKOFF_SEC
        return f"trail replace failed, {restored}"

    def _record_raised_stop(
        self,
        rec: dict[str, Any],
        cid: str,
        qty: int,
        cost: float,
        new_stop: float,
        new_limit: float,
        resting: float,
        hwm: float,
        today: str,
        activation: bool,
    ) -> str:
        label = rec["label"]
        rec["trail_active"] = True
        rec.pop("trail_inflight", None)
        rec.update(
            cid=cid,
            qty=qty,
            cost=cost,
            placed_stop=new_stop,
            placed_limit=new_limit,
            placed_day=today,
            style="stop_limit",
        )
        rec.pop("trail_retry_after", None)
        alerted = rec.get("alerted")
        if isinstance(alerted, list):
            rec["alerted"] = [k for k in alerted if not str(k).startswith("trailfail")]
        self._announce_trail_move(rec, resting, new_stop, hwm=hwm, cost=cost, limit=new_limit, activation=activation)
        return "trail raised"

    def _announce_trail_move(
        self,
        rec: dict[str, Any],
        old_stop: float,
        new_stop: float,
        *,
        hwm: float | None = None,
        cost: float | None = None,
        limit: float | None = None,
        activation: bool | None = None,
    ) -> None:
        label = rec.get("label") or ""
        if activation is None:
            activation = not rec.get("trail_announced")
        if abs(float(new_stop) - float(old_stop)) <= 0.001:
            return
        hwm_v = float(hwm if hwm is not None else rec.get("high_water") or 0)
        cost_v = float(cost if cost is not None else rec.get("cost") or 0)
        limit_v = float(limit if limit is not None else rec.get("placed_limit") or 0)
        pct = ((hwm_v / cost_v) - 1.0) * 100.0 if cost_v else 0.0
        if activation:
            rec["trail_announced"] = True
            text = (
                f"TRAIL ON {label}: high ${hwm_v:.2f} is +{pct:.0f}% over avg ${cost_v:.2f}. "
                f"Stop raised to ${new_stop:.2f}, Limit ${limit_v:.2f} (was ${old_stop:.2f})."
            )
        else:
            text = (
                f"TRAIL UP {label}: stop raised to ${new_stop:.2f}, Limit ${limit_v:.2f} "
                f"(high ${hwm_v:.2f}, was ${old_stop:.2f})."
            )
        self._announce_trail(rec, text, activation=activation, stop=new_stop)

    def _swap_stop(
        self,
        contract: str,
        pos: dict[str, Any],
        rec: dict[str, Any],
        cid: str,
        qty: int,
        cost: float,
        new_stop: float,
        new_limit: float,
        old_stop: float,
        old_limit: float,
        style: str,
        today: str,
        activation: bool,
        why: str | None = None,
    ) -> str:
        """Cancel, confirm it left the open orders, then place.

        The new sell is not sent until a fresh open-orders read shows the old
        one is gone. If that place fails, it is retried (1s, 2s, 4s) and each
        retry re-reads open orders so a sell that actually landed is not
        duplicated. If the new stop still does not land, the previous stop is
        placed again immediately. If the cancel cannot be confirmed, nothing
        is placed.
        """
        label = rec["label"]
        if self._clock() < float(rec.get("retry_after") or 0):
            return "backoff"
        try:
            self.gw.cancel(cid)
        except Exception as exc:  # noqa: BLE001
            logger.warning("manual stop cancel %s failed: %s", cid, str(exc)[:200])
            rec["trail_retry_after"] = self._clock() + ERROR_BACKOFF_SEC
            self._alert_once(
                rec,
                f"trailcancel{cid}",
                f"TRAIL HOLD {label}: could not cancel {cid} to raise the stop. It is still the working order at ${old_stop:.2f}.",
                kind="trail_failed",
                contract=contract,
                cid=cid,
            )
            return "trail replace pending cancel"
        rec["we_cancelled"] = True
        if not self._await_gone(cid):
            rec["trail_retry_after"] = self._clock() + ERROR_BACKOFF_SEC
            self._alert_once(
                rec,
                f"trailcancel{cid}",
                (
                    f"TRAIL HOLD {label}: cancel of {cid} was sent but open orders still show it. "
                    f"Not placing another sell this poll."
                ),
                kind="trail_failed",
                contract=contract,
                cid=cid,
            )
            return "trail replace pending cancel"
        rec["cid"] = None
        rec.pop("trail_inflight", None)
        restore_limit = self._fallback_limit(old_stop, old_limit)
        held = (
            f"TRAIL HOLD {label}: open orders showed {cid} was gone, and the new stop at ${new_stop:.2f} did not land. "
            f"Placed the previous stop again at ${old_stop:.2f}, Limit ${restore_limit or old_limit:.2f}."
        )
        placed = self._place_or_restore(
            contract, pos, rec, qty, cost, new_stop, new_limit, style, today,
            change=True, trail=why is None, note=why,
            previous_stop=old_stop, previous_limit=restore_limit, restore_note=held,
        )
        if not self._stop_reached(rec, new_stop):
            rec["trail_retry_after"] = self._clock() + ERROR_BACKOFF_SEC
            return f"trail replace failed, {placed}"
        rec.pop("trail_retry_after", None)
        if activation or why:
            rec["trail_announced"] = True
        return "trail raised" if placed != "backoff" else placed

    @staticmethod
    def _stop_reached(rec: dict[str, Any], target: float) -> bool:
        got = _f(rec.get("placed_stop"))
        return got is not None and got + 1e-9 >= float(target)

    def _fallback_limit(self, stop: float, previous_limit: float | None) -> float | None:
        """Limit for a restored stop: the previous Limit when it still sits under the stop, else 5% below."""
        if previous_limit is not None and 0 < float(previous_limit) < float(stop) - 1e-9:
            return float(previous_limit)
        return limit_below(stop, self.gap)

    def _working_ms_sell(self, contract: str) -> Any:
        """A working ``ms-`` sell for ``contract``, None if confirmed absent, or ``_UNKNOWN_ORDERS``."""
        try:
            orders = self.gw.open_orders()
        except Exception as exc:  # noqa: BLE001
            logger.warning("manual stop open orders failed: %s", str(exc)[:200])
            return _UNKNOWN_ORDERS
        if not isinstance(orders, list):
            return _UNKNOWN_ORDERS
        for order in orders:
            if str(order.get("contract") or "") != contract:
                continue
            if str(order.get("side") or "").upper() != "SELL":
                continue
            cid = str(order.get("client_order_id") or "")
            if not cid.startswith(OWN_PREFIX):
                continue
            if str(order.get("status") or "") not in WORKING:
                continue
            return order
        return None

    def _adopt_working_stop(self, rec: dict[str, Any], order: dict[str, Any], cost: float, today: str) -> str:
        """Record a sell that is already working so a retry does not place a second one."""
        cid = str(order.get("client_order_id") or "")
        stop = _f(order.get("stop_price"))
        limit = _f(order.get("limit_price"))
        qty = int(max(0.0, float(order.get("quantity") or 0) - float(order.get("filled_quantity") or 0)))
        label = rec.get("label") or ""
        rec.update(
            cid=cid,
            order_id=str(order.get("order_id") or cid),
            qty=qty,
            cost=cost,
            placed_stop=stop,
            placed_limit=limit,
            placed_day=today,
            style="stop_limit",
        )
        rec.pop("alerted", None)
        rec.pop("we_cancelled", None)
        rec.pop("retry_after", None)
        rec.pop("trail_inflight", None)
        stop_s = f"${stop:.2f}" if stop is not None else "n/a"
        limit_s = f"${limit:.2f}" if limit is not None else "n/a"
        self._alert(
            (
                f"STOP KEPT {label}: a place call failed but SELL {qty} stop {stop_s}, Limit {limit_s} "
                f"({cid}) is already working. Not placing another."
            ),
            kind="already_working",
            contract=order.get("contract"),
            cid=cid,
            stop=stop,
            limit=limit,
            qty=qty,
        )
        return "already placed"

    def _keep_if_working(self, contract: str, rec: dict[str, Any], cost: float, today: str) -> str | None:
        """'already placed' if a live ms- sell was adopted, 'unknown' if the read failed, else None."""
        found = self._working_ms_sell(contract)
        if found is _UNKNOWN_ORDERS:
            return "unknown"
        if not isinstance(found, dict):
            return None
        return self._adopt_working_stop(rec, found, cost, today)

    def _alert_unprotected(self, rec: dict[str, Any], text: str) -> None:
        self._alert_once(rec, "unprotected", text, kind="unprotected")

    def _place_or_restore(
        self,
        contract: str,
        pos: dict[str, Any],
        rec: dict[str, Any],
        qty: int,
        cost: float,
        stop: float,
        limit: float,
        style: str,
        today: str,
        *,
        change: bool,
        trail: bool = False,
        note: str | None = None,
        previous_stop: float,
        previous_limit: float | None = None,
        restore_note: str | None = None,
    ) -> str:
        """Place after a confirmed cancel. Retry, then restore the previous stop.

        The first place plus up to three retries (1s, 2s, 4s). Before every
        retry, open orders are read again. A working ``ms-`` sell is adopted
        and no second order is sent. If the new stop never lands, the previous
        stop price is placed for ``qty``. If that fails too, ``retry_after``
        stays on the normal one-minute backoff and an alert says the position
        is unprotected.
        """
        # The previous sell is already cancelled. A stale retry_after must not
        # skip this place and leave the position naked for the rest of the minute.
        rec.pop("retry_after", None)
        result = self._place(
            contract, pos, rec, qty, cost, stop, limit, style, today,
            change=change, trail=trail, note=note, quiet_fail=True,
        )
        if result != "place failed":
            return result
        label = rec["label"]
        for delay in PLACE_RETRY_BACKOFFS:
            if self._keep_if_working(contract, rec, cost, today) == "already placed":
                return "already placed"
            self._sleep(delay)
            seen = self._keep_if_working(contract, rec, cost, today)
            if seen == "already placed":
                return seen
            if seen == "unknown":
                continue
            rec.pop("retry_after", None)
            result = self._place(
                contract, pos, rec, qty, cost, stop, limit, style, today,
                change=change, trail=trail, note=note, quiet_fail=True,
            )
            if result != "place failed":
                return result
        seen = self._keep_if_working(contract, rec, cost, today)
        if seen == "already placed":
            return seen
        if seen == "unknown":
            rec["retry_after"] = self._clock() + ERROR_BACKOFF_SEC
            self._alert_unprotected(
                rec,
                (
                    f"{label} is unprotected: the new stop failed and open orders could not be read, "
                    f"so no other sell was sent. Retrying next cycle."
                ),
            )
            return "place failed"
        restore_limit = self._fallback_limit(previous_stop, previous_limit)
        if restore_limit is None:
            rec["retry_after"] = self._clock() + ERROR_BACKOFF_SEC
            self._alert_unprotected(
                rec,
                (
                    f"{label} is unprotected: the new stop failed and the previous stop ${previous_stop:.2f} "
                    f"has no legal Limit. Retrying next cycle."
                ),
            )
            return "place failed"
        if restore_note is None:
            restore_note = (
                f"STOP HELD {label}: the new stop at ${stop:.2f} did not land. "
                f"Placed the previous stop again at ${previous_stop:.2f}, Limit ${restore_limit:.2f}, SELL {qty}."
            )
        rec.pop("retry_after", None)
        restored = self._place(
            contract, pos, rec, qty, cost, previous_stop, restore_limit, style, today,
            change=True, note=restore_note, quiet_fail=True,
        )
        if restored != "place failed":
            return "restored"
        seen = self._keep_if_working(contract, rec, cost, today)
        if seen == "already placed":
            return seen
        rec["retry_after"] = self._clock() + ERROR_BACKOFF_SEC
        if seen == "unknown":
            detail = (
                f"{label} is unprotected: the previous stop at ${previous_stop:.2f} failed and open orders "
                f"could not be read, so it was not sent again. Retrying next cycle."
            )
        else:
            detail = (
                f"{label} is unprotected: the new stop at ${stop:.2f} failed and the previous stop "
                f"at ${previous_stop:.2f} could not be placed. No working stop. Retrying next cycle."
            )
        self._alert_unprotected(rec, detail)
        return "place failed"

    def _place(
        self,
        contract: str,
        pos: dict[str, Any],
        rec: dict[str, Any],
        qty: int,
        cost: float,
        stop: float,
        limit: float,
        style: str,
        today: str,
        *,
        change: bool,
        trail: bool = False,
        note: str | None = None,
        quiet_fail: bool = False,
    ) -> str:
        label = rec["label"]
        if self._clock() < float(rec.get("retry_after") or 0):
            return "backoff"
        verb = "CHANGED" if change else "PLACED"
        if not self.placing:
            self._alert_once(
                rec,
                f"obs{qty}{cost}",
                f"would place stop on {label}: SELL {qty} stop ${stop:.2f}, Limit ${limit:.2f} (avg ${cost:.2f})",
                kind="observe",
            )
            return "observe"
        if style == "watch":
            return self._watch(contract, pos, rec, qty, cost, stop, limit, today)
        cid = new_client_id()
        body = build_stop_body(client_order_id=cid, position=pos, quantity=qty, stop=stop, limit=limit)
        try:
            order_id = self.gw.place(body)
        except Exception as exc:  # noqa: BLE001
            err = str(exc)[:300]
            if is_tick_reject(exc):
                stop = nickel(stop)
                limit = nickel(stop * (1.0 - self.gap))
                if limit >= stop:
                    limit = round(stop - 0.05, 2)
                if limit <= 0:
                    return self._place_failed(rec, label, err, quiet=quiet_fail)
                cid = new_client_id()
                body = build_stop_body(client_order_id=cid, position=pos, quantity=qty, stop=stop, limit=limit)
                try:
                    order_id = self.gw.place(body)
                except Exception as exc2:  # noqa: BLE001
                    return self._place_failed(rec, label, str(exc2)[:300], quiet=quiet_fail)
            elif self._unsupported(err) and self.style == "auto":
                self.state["style"] = "watch"
                self._alert(
                    f"Webull refused a stop-limit on options ({err[:120]}). Switching to price watch: Limit sell when the price hits the stop.",
                    kind="fallback",
                )
                return self._watch(contract, pos, rec, qty, cost, stop, limit, today)
            else:
                return self._place_failed(rec, label, err, quiet=quiet_fail)
        rec.update(
            cid=cid,
            order_id=order_id,
            qty=qty,
            cost=cost,
            placed_stop=stop,
            placed_limit=limit,
            placed_day=today,
            style="stop_limit",
        )
        rec.pop("alerted", None)
        rec.pop("we_cancelled", None)
        rec.pop("retry_after", None)
        if note:
            text = note
            kind = "trail_hold"
        elif trail and not rec.get("trail_announced"):
            rec["trail_announced"] = True
            hwm = float(rec.get("high_water") or 0)
            text = (
                f"TRAIL ON {label}: high ${hwm:.2f} vs avg ${cost:.2f}. "
                f"SELL {qty} stop ${stop:.2f}, Limit ${limit:.2f}."
            )
            kind = "trail_on"
        elif trail:
            hwm = float(rec.get("high_water") or 0)
            text = (
                f"STOP {verb} {label}: SELL {qty} stop ${stop:.2f}, Limit ${limit:.2f} "
                f"(avg ${cost:.2f}, trail, high ${hwm:.2f})"
            )
            kind = "changed" if change else "placed"
        else:
            text = f"STOP {verb} {label}: SELL {qty} stop ${stop:.2f}, Limit ${limit:.2f} (avg ${cost:.2f}, -{self.pct*100:.0f}%)"
            kind = "changed" if change else "placed"
        self._alert(
            text,
            kind=kind,
            contract=contract,
            cid=cid,
            order_id=order_id,
            stop=stop,
            limit=limit,
            qty=qty,
        )
        return verb.lower()

    @staticmethod
    def _unsupported(err: str) -> bool:
        text = err.lower()
        return any(
            k in text
            for k in ("order_type", "order type", "not support", "unsupported", "stop_loss", "invalid_order_type")
        ) and not any(k in text for k in ("position", "quantity", "insufficient"))

    def _place_failed(self, rec: dict[str, Any], label: str, err: str, *, quiet: bool = False) -> str:
        rec["retry_after"] = self._clock() + ERROR_BACKOFF_SEC
        if not quiet:
            self._alert_once(
                rec, f"err{err[:40]}", f"Could not place stop on {label}: {err[:160]}. Retrying every minute.", kind="error"
            )
        return "place failed"

    def _watch(
        self,
        contract: str,
        pos: dict[str, Any],
        rec: dict[str, Any],
        qty: int,
        cost: float,
        stop: float,
        limit: float,
        today: str,
    ) -> str | None:
        """Fallback: Limit sell when the position's price is at or under the stop."""
        label = rec["label"]
        prev = _f(rec.get("placed_stop"))
        if rec.get("trail_active") and prev is not None and prev > stop + 1e-9:
            stop = prev
            kept = limit_below(stop, self.gap)
            if kept is not None:
                limit = kept
        mark = _sellable_premium(pos)
        if rec.get("trail_active") and not rec.get("trail_announced") and (prev is None or stop > (prev or 0) + 1e-9):
            rec["trail_announced"] = True
            hwm = float(rec.get("high_water") or 0)
            self._announce_trail(
                rec,
                f"TRAIL ON {label}: high ${hwm:.2f} vs avg ${cost:.2f}. Watching for a sell if price ≤ ${stop:.2f}.",
                activation=True,
                stop=stop,
            )
        rec.update(qty=qty, cost=cost, placed_stop=stop, placed_limit=limit, style="watch")
        self._alert_once(rec, f"watch{qty}{cost}", f"WATCHING {label}: Limit sell {qty} if price ≤ ${stop:.2f} (avg ${cost:.2f})", kind="watch")
        if mark is None or mark > stop or not self.placing:
            return None
        px = floor_tick(min(mark, stop) * (1.0 - self.gap))
        cid = new_client_id()
        body = build_stop_body(client_order_id=cid, position=pos, quantity=qty, stop=None, limit=px)
        try:
            self.gw.place(body)
        except Exception as exc:  # noqa: BLE001
            return self._place_failed(rec, label, str(exc)[:300])
        rec.update(cid=cid, placed_day=today, placed_stop=None, placed_limit=px)
        self._alert(f"STOP HIT {label}: price ${mark:.2f} ≤ ${stop:.2f}. SELL {qty} Limit ${px:.2f}", kind="watch_sell", cid=cid)
        return "watch sell"


# ---------------------------------------------------------------- wiring
def build_gateway(mode: str, environ: Mapping[str, str] | None = None) -> WebullGateway | None:
    env = environ if environ is not None else os.environ
    if mode in {"live", "observe"}:
        from odte_scanner.trading.sniper_live import (
            ACCOUNT_ENV,
            DEFAULT_LEDGER,
            KEY_ENV,
            SECRET_ENV,
            SniperLiveBroker,
        )

        key, secret, acct = _env(KEY_ENV, env), _env(SECRET_ENV, env), _env(ACCOUNT_ENV, env)
        if not (key and secret and acct):
            logger.warning("manual stop: live creds missing; watcher off")
            return None
        broker = SniperLiveBroker(
            app_key=key,
            app_secret=secret,
            account_id=acct,
            ledger_path=OUTPUTS / "manual_stops_live_unused.json",
            enabled=True,
        )
        return WebullGateway(broker, live=True, sniper_ledger=DEFAULT_LEDGER)
    if mode == "paper":
        from odte_scanner.trading.webull import WebullBroker

        acct = _env(PAPER_ACCOUNT_ENV, env) or _env("WEBULL_ACCOUNT_ID", env)
        broker = WebullBroker(
            enabled=True,
            dry_run=False,
            account_id=acct,
            ledger_path=OUTPUTS / "manual_stops_paper_unused.json",
        )
        if not (broker.app_key and broker.app_secret and acct):
            logger.warning("manual stop: paper creds missing; watcher off")
            return None
        return WebullGateway(broker, live=False)
    return None


def _telegram(text: str) -> None:
    from odte_scanner.alerts.telegram import send_telegram_text

    send_telegram_text(text)


def build_watcher(environ: Mapping[str, str] | None = None) -> ManualStopWatcher | None:
    mode = resolve_mode(environ)
    if mode == "off":
        return None
    gw = build_gateway(mode, environ)
    if gw is None:
        return None
    state_name = "manual_stops_paper.json" if mode == "paper" else "manual_stops_live.json"
    baseline_path = None
    if mode in {"live", "observe"}:
        override = _env(BASELINE_PATH_ENV, environ)
        baseline_path = Path(override) if override else OUTPUTS / BASELINE_NAME
    return ManualStopWatcher(
        gw,
        mode=mode,
        state_path=OUTPUTS / state_name,
        notify=_telegram,
        pct=stop_pct(environ),
        gap=limit_gap(environ),
        style=_env(STYLE_ENV, environ).lower() or "auto",
        baseline_path=baseline_path,
        lotto_max_cost=lotto_max_cost(environ),
        lotto_min_dte=lotto_min_dte(environ),
        lotto_activate_pct=lotto_activate_pct(environ),
        lotto_trail_factor=lotto_trail_factor(environ),
        runner_enabled=runner_enabled(environ),
        runner_min_dte=runner_min_dte(environ),
        runner_trigger_pct=runner_trigger_pct(environ),
        runner_keep_fraction=runner_keep_fraction(environ),
    )


_started = False
_start_lock = threading.Lock()
_status: dict[str, Any] = {"mode": "off"}


def status() -> dict[str, Any]:
    return dict(_status)


def _loop() -> None:
    watcher = None
    while True:
        try:
            if watcher is None:
                watcher = build_watcher()
                if watcher is None:
                    _status.update(mode="off", note="not configured")
                    return
                _status.update(mode=watcher.mode)
                logger.info("Manual stop watcher started mode=%s pct=%s", watcher.mode, watcher.pct)
            res = watcher.tick()
            _status.update(last=res, at=datetime.now(timezone.utc).isoformat())
        except Exception as exc:  # noqa: BLE001
            logger.exception("manual stop tick failed: %s", exc)
            watcher = None
        time.sleep(poll_sec() if session_state() != "closed" else 30.0)


def start_manual_stop_worker() -> bool:
    """Start once per process. Does nothing unless MANUAL_STOP_LIVE or MANUAL_STOP_PAPER is on."""
    global _started
    if resolve_mode() == "off":
        return False
    with _start_lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, name="manual-stop-watcher", daemon=True).start()
    return True
