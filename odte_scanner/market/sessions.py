"""Trading-session clocks for intraday bar lookbacks.

Sniper and Diamond stitch a continuous EMA across prior sessions. A lookback
that counts calendar days from the Eastern wall clock shrinks when midnight
ET rolls, or when a holiday sits inside the window. The history for a given
session then changes after the close, and the rebuilt board can invent
signals that never printed in the entry window.

Lookbacks here count NYSE sessions and stay pinned to that session until the
next cash open.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from odte_scanner.ext_hours.common import is_trading_day, prev_trading_day
from odte_scanner.time_cst import CT

ET = ZoneInfo("America/New_York")
CASH_OPEN_CT = time(8, 30)
# Regular equity close is 3:00 PM CT. Exit alerts get a short grace after that.
CASH_CLOSE_CT = time(15, 0)
EXIT_ALERT_GRACE = timedelta(minutes=15)


def _as_ct(now: datetime | None = None) -> datetime:
    moment = now or datetime.now(CT)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=CT)
    return moment.astimezone(CT)


def signal_session_day(now: datetime | None = None) -> date:
    """Session whose signals are still live for lookback purposes.

    After the cash open on a trading day, that CT date is the session. Before
    the open, and on weekends or full-day holidays, the prior session stays
    current so a midnight ET roll cannot drop the oldest bars.
    """
    local = _as_ct(now)
    day = local.date()
    if is_trading_day(day) and local.time() >= CASH_OPEN_CT:
        return day
    if is_trading_day(day):
        return prev_trading_day(day)
    cursor = day
    while not is_trading_day(cursor):
        cursor -= timedelta(days=1)
    return cursor


def session_lookback_start(session_day: date, sessions: int) -> date:
    """First session date in a lookback of ``sessions`` trading days, inclusive."""
    count = max(1, int(sessions or 1))
    start = session_day
    left = count - 1
    while left > 0:
        start = prev_trading_day(start)
        left -= 1
    return start


def lookback_start_for(now: datetime | None = None, sessions: int = 5) -> date:
    """Lookback start for the session that ``now`` still belongs to."""
    return session_lookback_start(signal_session_day(now), sessions)


def exit_alert_session_open(now: datetime | None = None) -> bool:
    """True during the cash session plus a short grace after 3:00 PM CT."""
    local = _as_ct(now)
    if not is_trading_day(local.date()):
        return False
    close = datetime.combine(local.date(), CASH_CLOSE_CT, tzinfo=CT) + EXIT_ALERT_GRACE
    open_at = datetime.combine(local.date(), CASH_OPEN_CT, tzinfo=CT)
    return open_at <= local <= close
