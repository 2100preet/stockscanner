"""Expected-move band levels for alert text and the portal. DISPLAY ONLY.

Bands come from the prior close (prior-close anchor, same as the morning expected-move card):
  VIX1D edge = prior close ± prior close * (VIX1D prior close / 100) / sqrt(252)
  VIX edge   = prior close ± prior close * (VIX prior close / 100) / sqrt(252)

These levels never change entries, exits, stops, targets or muting on any desk. They are printed as
reference levels only. SC-24 (docs/mwf_intraday/em_bands/) tested trading them as entries and nothing
passed, so they are labelled "display only, not an exit rule".

Data: one read-only Tradier quotes call per CT day for VIX, VIX1D and the underlyings (``prevclose``).
No Polygon, no Bullflow. Single names are skipped (no free implied-vol index for them).
"""
from __future__ import annotations

import math
import threading
from datetime import date, datetime, timedelta
from typing import Any, Callable

EM_TICKERS = ("SPY", "QQQ", "SPX")
VOL_SYMBOLS = ("VIX1D", "VIX")
RETRY_AFTER = timedelta(minutes=5)
SQRT_252 = math.sqrt(252)


def compute_bands(prev_close: float, vix1d: float, vix: float) -> dict[str, float]:
    e1 = prev_close * (vix1d / 100.0) / SQRT_252
    eo = prev_close * (vix / 100.0) / SQRT_252
    return {
        "prev_close": round(prev_close, 2), "vix1d": round(vix1d, 2), "vix": round(vix, 2),
        "vix1d_pct": round(vix1d / SQRT_252, 2), "vix_pct": round(vix / SQRT_252, 2),
        "vix1d_upper": round(prev_close + e1, 2), "vix1d_lower": round(prev_close - e1, 2),
        "vix_upper": round(prev_close + eo, 2), "vix_lower": round(prev_close - eo, 2),
    }


def _num(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v > 0 and math.isfinite(v) else None


def _default_fetch(symbols: list[str]) -> dict[str, dict[str, Any]]:
    from odte_scanner.data import tradier

    res = tradier.fetch_quotes(symbols)
    return {str(k).upper(): dict(v) for k, v in (res.get("quotes") or {}).items() if isinstance(v, dict)}


class EmBands:
    """Per-day cache of band levels. ``fetch`` takes a symbol list and returns {SYMBOL: quote} with prevclose."""

    def __init__(self, fetch: Callable[[list[str]], dict[str, dict[str, Any]]] | None = None) -> None:
        self._fetch = fetch or _default_fetch
        self._lock = threading.Lock()
        self._day: date | None = None
        self._levels: dict[str, dict[str, float]] = {}
        self._last_try: datetime | None = None
        self.last_error: str | None = None

    def levels(self, now: datetime) -> dict[str, dict[str, float]]:
        with self._lock:
            today = now.date()
            if self._day != today:
                self._day, self._levels, self._last_try = today, {}, None
            if self._levels or (self._last_try is not None and now - self._last_try < RETRY_AFTER):
                return dict(self._levels)
            self._last_try = now
            try:
                q = self._fetch(list(VOL_SYMBOLS) + list(EM_TICKERS)) or {}
            except Exception as exc:  # noqa: BLE001
                self.last_error = type(exc).__name__
                return {}
            v1 = _num((q.get("VIX1D") or {}).get("prevclose"))
            vx = _num((q.get("VIX") or {}).get("prevclose"))
            if v1 is None or vx is None:
                self.last_error = "missing_vol_prevclose"
                return {}
            out = {}
            for t in EM_TICKERS:
                pc = _num((q.get(t) or {}).get("prevclose"))
                if pc is not None:
                    out[t] = compute_bands(pc, v1, vx)
            self._levels = out
            self.last_error = None
            return dict(out)

    def for_ticker(self, ticker: str, now: datetime) -> dict[str, float] | None:
        if ticker.upper() not in EM_TICKERS:
            return None
        return self.levels(now).get(ticker.upper())


def target_line(b: dict[str, float] | None, right: str) -> str | None:
    """One alert line. Calls show the upper edges, puts the lower edges."""
    if not b:
        return None
    if right == "C":
        e1, eo, word = b["vix1d_upper"], b["vix_upper"], "upside"
    else:
        e1, eo, word = b["vix1d_lower"], b["vix_lower"], "downside"
    return (f"Band targets ({word}, display only, not an exit rule): VIX1D edge ${e1:,.2f} · VIX edge ${eo:,.2f} "
            f"(prior close ${b['prev_close']:,.2f}; VIX1D {b['vix1d']:g} → ±{b['vix1d_pct']:.2f}%, VIX {b['vix']:g} → ±{b['vix_pct']:.2f}%)")
