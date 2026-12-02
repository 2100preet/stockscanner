"""Which of the 27 S2 names report AFTER the close on a given day.

Sources (union, so one outage doesn't hide a report):
1. Nasdaq earnings calendar ``api.nasdaq.com/api/calendar/earnings?date=D``:
   one request per day, rows tagged ``time-after-hours``.
2. Yahoo ``get_earnings_dates`` (the source the S2 backtest used): a release
   stamped 16:00 ET or later counts as after the close. Only asked when
   Nasdaq failed or tagged one of our names ``time-not-supplied``.

The result is cached per day in ``outputs/ah_earnings_calendar.json``. One
fetch a day; failures fail open (we keep the last good cache and record
the error, the app never crashes).
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Callable

import requests

from odte_scanner.ext_hours.common import ET, JsonLedger, resolve_path

logger = logging.getLogger(__name__)

S2_UNIVERSE = (
    "NVDA TSLA AAPL META AMZN MSFT GOOGL AMD AVGO NFLX ORCL MU PLTR COIN CRM ADBE "
    "SMCI MSTR PANW SNOW LULU DELL MRVL UBER SHOP NKE INTC"
).split()

NASDAQ_URL = "https://api.nasdaq.com/api/calendar/earnings"
_HEADERS = {"User-Agent": "Mozilla/5.0 (stockscanner shadow desk)", "Accept": "application/json"}


def fetch_nasdaq_day(day: date, *, timeout: float = 12.0) -> dict[str, str]:
    """{SYMBOL: time-tag} for every company Nasdaq lists on ``day``."""
    r = requests.get(NASDAQ_URL, params={"date": day.isoformat()}, headers=_HEADERS, timeout=timeout)
    r.raise_for_status()
    rows = ((r.json() or {}).get("data") or {}).get("rows") or []
    return {str(x.get("symbol") or "").upper(): str(x.get("time") or "") for x in rows if x.get("symbol")}


def fetch_yahoo_amc(symbols: list[str], day: date) -> set[str]:
    """Names whose Yahoo earnings timestamp is ``day`` at/after 16:00 ET."""
    import yfinance as yf

    out: set[str] = set()
    for sym in symbols:
        try:
            df = yf.Ticker(sym).get_earnings_dates(limit=8)
        except Exception:  # noqa: BLE001
            continue
        if df is None or len(df) == 0:
            continue
        for ts in df.index:
            try:
                t = ts.tz_convert(ET) if ts.tzinfo else ts.tz_localize(ET)
            except Exception:  # noqa: BLE001
                continue
            if t.date() == day and t.hour >= 16:
                out.add(sym)
    return out


class EarningsCalendar:
    def __init__(
        self,
        *,
        path=None,
        nasdaq: Callable[[date], dict[str, str]] | None = None,
        yahoo: Callable[[list[str], date], set[str]] | None = None,
        universe: list[str] | None = None,
    ) -> None:
        self.ledger = JsonLedger(path or resolve_path("AH_EARNINGS_CALENDAR_PATH", "outputs/ah_earnings_calendar.json"), {"days": {}})
        self.nasdaq = nasdaq or fetch_nasdaq_day
        self.yahoo = yahoo or fetch_yahoo_amc
        self.universe = list(universe or S2_UNIVERSE)

    def amc_names(self, day: date, *, refresh: bool = False) -> dict[str, Any]:
        """Cached once per day. Returns {'names': [...], 'sources': {...}, 'errors': [...]}."""
        data = self.ledger.load()
        days = data.setdefault("days", {})
        key = day.isoformat()
        cached = days.get(key)
        if cached and not refresh and cached.get("complete"):
            return cached
        names: set[str] = set()
        sources: dict[str, str] = {}
        errors: list[str] = []
        need_yahoo: list[str] = []
        try:
            tags = self.nasdaq(day)
            for sym in self.universe:
                tag = tags.get(sym)
                if tag == "time-after-hours":
                    names.add(sym)
                    sources[sym] = "nasdaq"
                elif tag is not None and tag not in ("time-pre-market",):
                    need_yahoo.append(sym)  # listed, time not supplied
            nasdaq_ok = True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"nasdaq: {type(exc).__name__}")
            need_yahoo = list(self.universe)
            nasdaq_ok = False
        yahoo_ok = True
        if need_yahoo:
            try:
                for sym in self.yahoo(need_yahoo, day):
                    names.add(sym)
                    sources.setdefault(sym, "yahoo")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"yahoo: {type(exc).__name__}")
                yahoo_ok = False
        complete = nasdaq_ok or yahoo_ok
        if not complete and cached:
            cached = dict(cached)
            cached["errors"] = errors
            return cached  # fail open: keep the last good answer
        entry = {
            "date": key,
            "names": sorted(names),
            "sources": sources,
            "errors": errors,
            "complete": complete,
            "fetched_at": datetime.now(ET).isoformat(timespec="seconds"),
        }
        days[key] = entry
        for old in sorted(days)[:-30]:
            days.pop(old, None)
        self.ledger.save(data)
        return entry


# ---------------------------------------------------------------------------
# Nasdaq calendar window: the source of truth for "who reported when".
#
# One request per calendar day, cached in ``outputs/nasdaq_earnings_window.json``.
# Past days are fetched once; today and future days are refreshed at most every
# ``WINDOW_TTL_H`` hours. Readers (earnings board, pre-earnings label) only read
# the cache file and never hit the network.
# ---------------------------------------------------------------------------
WINDOW_TTL_H = 4.0
_ROW_KEYS = ("symbol", "name", "time", "marketCap", "eps", "epsForecast", "surprise")


def fetch_nasdaq_rows(day: date, *, timeout: float = 12.0) -> list[dict[str, str]]:
    """Every company Nasdaq lists on ``day`` (trimmed to the fields we use)."""
    r = requests.get(NASDAQ_URL, params={"date": day.isoformat()}, headers=_HEADERS, timeout=timeout)
    r.raise_for_status()
    rows = ((r.json() or {}).get("data") or {}).get("rows") or []
    out = []
    for x in rows:
        sym = str(x.get("symbol") or "").upper().strip()
        if sym:
            row = {k: str(x.get(k) or "") for k in _ROW_KEYS}
            row["symbol"] = sym
            out.append(row)
    return out


def window_path():
    return resolve_path("NASDAQ_EARNINGS_WINDOW_PATH", "outputs/nasdaq_earnings_window.json")


_WINDOW_MEMO: dict[str, Any] = {"key": None, "data": None}


def load_window(path=None) -> dict[str, Any]:
    """Cached by (path, mtime) so per-symbol lookups don't re-read the file."""
    from pathlib import Path

    p = Path(path) if path else window_path()
    try:
        key = (str(p), p.stat().st_mtime)
    except (FileNotFoundError, OSError):
        return {"days": {}}
    if _WINDOW_MEMO["key"] == key and _WINDOW_MEMO["data"] is not None:
        return _WINDOW_MEMO["data"]
    data = JsonLedger(p, {"days": {}}).load()
    _WINDOW_MEMO.update(key=key, data=data)
    return data


def refresh_window(
    today: date,
    *,
    back: int = 6,
    fwd: int = 10,
    path=None,
    fetch: Callable[[date], list[dict[str, str]]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Fill the cache for [today-back, today+fwd]. Fails soft per day."""
    from datetime import timedelta

    ledger = JsonLedger(path or window_path(), {"days": {}})
    data = ledger.load()
    days = data.setdefault("days", {})
    fetch = fetch or fetch_nasdaq_rows
    now = now or datetime.now(ET)
    errors: list[str] = []
    changed = False
    for off in range(-back, fwd + 1):
        d = today + timedelta(days=off)
        if d.weekday() >= 5:
            continue
        key = d.isoformat()
        hit = days.get(key)
        if hit and d < today and hit.get("ok"):
            continue
        if hit and hit.get("ok"):
            try:
                age_h = (now - datetime.fromisoformat(hit["fetched_at"])).total_seconds() / 3600
                if age_h < WINDOW_TTL_H:
                    continue
            except Exception:  # noqa: BLE001
                pass
        try:
            rows = fetch(d)
            days[key] = {"ok": True, "rows": rows, "fetched_at": now.isoformat(timespec="seconds")}
            changed = True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{key}: {type(exc).__name__}")
    keep = sorted(days)[-40:]
    for old in list(days):
        if old not in keep:
            days.pop(old, None)
            changed = True
    data["errors"] = errors
    if changed or errors:
        ledger.save(data)
    return data


def session_of_tag(tag: str | None) -> str | None:
    t = str(tag or "")
    if t == "time-after-hours":
        return "amc"
    if t == "time-pre-market":
        return "bmo"
    return None


def nasdaq_events(symbol: str, window: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """[{date, session, tag, ...}] for ``symbol`` in the cached window (oldest first)."""
    window = window if window is not None else load_window()
    sym = str(symbol or "").upper().replace("-", ".")
    alt = sym.replace(".", "-")
    out = []
    for key in sorted((window.get("days") or {})):
        for row in (window["days"][key] or {}).get("rows") or []:
            if row.get("symbol") in (sym, alt):
                out.append({"date": key, "session": session_of_tag(row.get("time")), **row})
    return out


def _mcap(row: dict[str, Any]) -> float:
    try:
        return float(str(row.get("marketCap") or "0").replace("$", "").replace(",", "") or 0)
    except ValueError:
        return 0.0


def reaction_day_reporters(day: date, window: dict[str, Any] | None = None, *, min_mcap: float = 0.0) -> list[dict[str, Any]]:
    """Names whose earnings reaction trades on ``day``.

    = previous trading day's after-close (or time-not-supplied) reporters
    + ``day``'s pre-market (or time-not-supplied) reporters.
    A not-supplied name that actually reports after today's close simply
    won't gap, so the gap filter drops it.
    """
    from odte_scanner.ext_hours.common import prev_trading_day

    window = window if window is not None else load_window()
    days = window.get("days") or {}
    prev = prev_trading_day(day).isoformat()
    out: dict[str, dict[str, Any]] = {}
    for row in (days.get(prev) or {}).get("rows") or []:
        if row.get("time") != "time-pre-market" and _mcap(row) >= min_mcap:
            out.setdefault(row["symbol"], {**row, "report_date": prev, "session": session_of_tag(row.get("time")) or "amc?"})
    for row in (days.get(day.isoformat()) or {}).get("rows") or []:
        if row.get("time") != "time-after-hours" and _mcap(row) >= min_mcap:
            out.setdefault(row["symbol"], {**row, "report_date": day.isoformat(), "session": session_of_tag(row.get("time")) or "bmo?"})
    return list(out.values())
