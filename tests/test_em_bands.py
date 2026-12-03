"""Display-only expected-move band levels (SC-24). Hermetic: fake quote fetcher, no network."""
from __future__ import annotations

from datetime import datetime, timedelta

from odte_scanner.ext_hours.common import CT
from odte_scanner.signals import em_bands as eb
from odte_scanner.signals import mwf_intraday as mi

NOW = datetime(2026, 12, 3, 10, 5, tzinfo=CT)
Q = {"VIX1D": {"prevclose": 13.39}, "VIX": {"prevclose": 18.38},
     "SPY": {"prevclose": 738.86}, "QQQ": {"prevclose": 666.26}, "SPX": {"prevclose": 7401.26}}


def test_compute_bands_matches_dec3_card():
    b = eb.compute_bands(666.26, 13.39, 18.38)
    assert b["vix1d_upper"] == 671.88 and b["vix_upper"] == 673.97
    s = eb.compute_bands(7401.26, 13.39, 20.1)  # card used live VIX 20.1 -> ±94 pts
    assert round(s["vix_upper"] - 7401.26) == 94


def test_one_fetch_per_day_and_retry_backoff():
    calls = []

    def fetch(syms):
        calls.append(list(syms))
        return Q

    bands = eb.EmBands(fetch=fetch)
    assert bands.for_ticker("QQQ", NOW)["vix1d_upper"] == 671.88
    bands.for_ticker("SPY", NOW + timedelta(hours=1))
    assert len(calls) == 1
    assert bands.for_ticker("AAPL", NOW) is None  # single names skipped
    bands.for_ticker("SPY", NOW + timedelta(days=1))
    assert len(calls) == 2

    bad = eb.EmBands(fetch=lambda s: {"SPY": {"prevclose": 1}})
    assert bad.levels(NOW) == {} and bad.last_error == "missing_vol_prevclose"


def test_fetch_error_never_raises():
    def boom(_s):
        raise RuntimeError("down")

    assert eb.EmBands(fetch=boom).levels(NOW) == {}


def test_target_line_call_and_put():
    b = eb.compute_bands(666.26, 13.39, 18.38)
    c = eb.target_line(b, "C")
    assert "display only" in c and "$671.88" in c and "$673.97" in c
    p = eb.target_line(b, "P")
    assert "$660.64" in p and "$658.55" in p
    assert eb.target_line(None, "C") is None


def _trade(right="C", bands=None):
    t = {"rule": "E", "ticker": "QQQ", "right": right, "stop_dir": "below", "expiry": "2026-12-03", "strike": 674.0,
         "dte": 0, "why": "test", "signal_bar": NOW.isoformat(), "entry_ask": 1.0, "entry_at": NOW.isoformat(),
         "target_bid": 2.0, "level": 660.0}
    if bands:
        t["em_bands"] = bands
    return t


def test_alert_text_adds_line_only_when_bands_present():
    plain = mi.build_alert_text(_trade())
    withb = mi.build_alert_text(_trade(bands=eb.compute_bands(666.26, 13.39, 18.38)))
    assert "Band targets" not in plain
    assert "Band targets (upside, display only, not an exit rule)" in withb
    # Entry / target / stop lines are unchanged: display only.
    assert [x for x in withb.splitlines() if not x.startswith("Band targets")] == plain.splitlines()
    assert "sure winner" not in withb.lower()


def test_desk_default_bands_are_hermetic_without_tradier_market():
    desk = mi.MwfIntraday(market=object(), sender=lambda _t: {"ok": False})
    assert desk.bands.levels(NOW) == {}
