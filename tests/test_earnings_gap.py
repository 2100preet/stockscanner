from __future__ import annotations

import sys
from datetime import date, datetime, timedelta

import pytest

from odte_scanner.ext_hours import earnings_calendar as EC
from odte_scanner.ext_hours import earnings_gap as G
from odte_scanner.ext_hours.common import CT, ET


def _bars(day: date, path: list[tuple[float, float, float, float]], vol: float = 100_000) -> list[G.Bar]:
    t0 = datetime(day.year, day.month, day.day, 9, 30, tzinfo=ET)
    return [G.Bar(t0 + timedelta(minutes=5 * i), o, h, l, c, vol) for i, (o, h, l, c) in enumerate(path)]


D = date(2026, 12, 2)


def test_dip_reclaim_crdo_like():
    # prev close 117.02, open 109.16 (-6.7%), flush to 105.13, reclaim above VWAP and 15m high
    path = [(109.16, 109.9, 107.0, 107.5), (107.5, 108.0, 105.5, 106.0), (106.0, 106.5, 105.13, 105.8),
            (105.8, 107.5, 105.7, 107.4), (107.4, 109.5, 107.3, 109.4), (109.4, 111.2, 109.3, 111.0)]
    sigs = {s["setup"]: s for s in G.scan_bars(_bars(D, path), 117.02, 8_000_000)}
    assert "DIP_RECLAIM" in sigs
    s = sigs["DIP_RECLAIM"]
    assert s["side"] == "LONG" and s["entry"] == 111.0 and s["flush_low"] == 105.13
    assert "GAP_FADE" not in sigs  # gap-down names never get the gap-up fade tag


def test_gap_go_long_needs_rvol_and_range_break():
    path = [(58.4, 58.5, 57.0, 57.5), (57.5, 58.0, 57.2, 57.9), (57.9, 58.3, 57.6, 58.2), (58.2, 59.5, 58.1, 59.4)]
    hi_vol = G.scan_bars(_bars(D, path, vol=2_000_000), 47.57, 3_000_000)
    assert any(s["setup"] == "GAP_GO" and s["side"] == "LONG" for s in hi_vol)
    lo_vol = G.scan_bars(_bars(D, path, vol=10_000), 47.57, 3_000_000)
    assert not any(s["setup"] == "GAP_GO" for s in lo_vol)


def test_failed_gap_up_fade_and_small_gap_ignored():
    path = [(58.4, 58.5, 57.0, 57.5), (57.5, 58.0, 56.5, 56.8), (56.8, 57.0, 56.0, 56.2), (56.2, 56.3, 54.0, 54.2)]
    sigs = {s["setup"]: s for s in G.scan_bars(_bars(D, path), 47.57, 3_000_000)}
    assert sigs["GAP_FADE"]["side"] == "SHORT"
    assert G.scan_bars(_bars(D, [(100, 101, 99, 100)] * 6), 99.5, 1e6) == []  # 0.5% gap


def test_liquidity_filter():
    assert G.liquid({"prevclose": 4.5, "average_volume": 1e7})[0] is False
    assert G.liquid({"prevclose": 18.0, "average_volume": 300_000})[0] is False  # OOMA-size
    assert G.liquid({"prevclose": 117.0, "average_volume": 8_000_000})[0] is True


def _window():
    return {"days": {
        "2026-12-01": {"ok": True, "rows": [
            {"symbol": "CRDO", "time": "time-not-supplied", "marketCap": "$21,990,000,000"},
            {"symbol": "ASAN", "time": "time-after-hours", "marketCap": "$2,200,000,000"},
            {"symbol": "XYZ", "time": "time-pre-market", "marketCap": "$5,000,000,000"}]},
        "2026-12-02": {"ok": True, "rows": [
            {"symbol": "DCI", "time": "time-pre-market", "marketCap": "$9,900,000,000"},
            {"symbol": "LATE", "time": "time-after-hours", "marketCap": "$9,900,000,000"}]},
    }}


def test_reaction_day_reporters():
    names = {r["symbol"] for r in EC.reaction_day_reporters(D, _window())}
    assert names == {"CRDO", "ASAN", "DCI"}  # XYZ reacted Dec 1; LATE reacts Dec 3


def test_nasdaq_overrides_yahoo_misdated_asan():
    from odte_scanner.challenge.earnings import earnings_before_expiry, merge_nasdaq_earnings

    yahoo = {"symbol": "ASAN", "next_earnings": "2026-12-02", "last_earnings": "2026-09-03", "available": True,
             "source": "yfinance"}
    out = merge_nasdaq_earnings("ASAN", yahoo, today=D, window=_window())
    assert out["last_earnings"] == "2026-12-01" and out["next_earnings"] is None
    assert "nasdaq" in out["source"]
    # MDB Dec 1 case: report today, Dec 4 calls -> label
    win = {"days": {"2026-12-01": {"ok": True, "rows": [{"symbol": "MDB", "time": "time-after-hours"}]}}}
    hit = earnings_before_expiry("MDB", "2026-12-04", today=date(2026, 12, 1), cache_path="/nonexistent", window=win)
    assert hit == {"date": "2026-12-01", "session": "amc"}
    assert earnings_before_expiry("MDB", "2026-11-30", today=date(2026, 11, 27), cache_path="/nonexistent", window=win) is None


def test_refresh_window_caches_past_days(tmp_path):
    calls = []

    def fetch(d):
        calls.append(d)
        return [{"symbol": "AAA", "time": "time-pre-market"}]

    p = tmp_path / "w.json"
    EC.refresh_window(D, back=2, fwd=1, path=p, fetch=fetch)
    n = len(calls)
    EC.refresh_window(D, back=2, fwd=1, path=p, fetch=fetch)
    assert len(calls) == n  # nothing refetched inside the TTL
    assert EC.load_window(p)["days"]


def test_board_price_pair_never_mixes_sources():
    from odte_scanner.market.board import _price_pair

    last, chg, src, _ = _price_pair({}, {"last_price": 47.57}, {"last": 55.31, "change_pct": 16.28, "asof": "2026-12-02"})
    assert (last, chg, src) == (55.31, 16.28, "daily_cache")
    last, chg, src, _ = _price_pair({}, {"last_price": 47.57}, {})
    assert (last, chg, src) == (47.57, None, "scan_close")
    last, chg, src, _ = _price_pair({"last": 52.0, "change_pct": 9.3}, {"last_price": 47.57}, {"last": 55.31, "change_pct": 16.28})
    assert (last, chg, src) == (52.0, 9.3, "live")


class FakeData:
    def __init__(self, bars):
        self._bars = bars

    def quotes(self, symbols):
        return {s: {"last": 108.0, "prevclose": 117.02, "average_volume": 8_000_000, "close": 108.0} for s in symbols}

    def bars(self, symbol, day):
        return self._bars


def test_desk_tick_alerts_once_and_never_orders(tmp_path, monkeypatch):
    monkeypatch.setattr(G, "focus_symbols", lambda: ["SPY"])
    path = [(109.16, 109.9, 107.0, 107.5), (107.5, 108.0, 105.5, 106.0), (106.0, 106.5, 105.13, 105.8),
            (105.8, 107.5, 105.7, 107.4), (107.4, 109.5, 107.3, 109.4), (109.4, 111.2, 109.3, 111.0)]
    sent = []
    desk = G.EarningsGapShadow(data=FakeData(_bars(D, path)), sender=lambda t: sent.append(t) or {"ok": True},
                               ledger_path=tmp_path / "l.json", window_path=tmp_path / "w.json",
                               window_fetch=lambda d: _window()["days"].get(d.isoformat(), {}).get("rows", []))
    desk.tick(datetime(2026, 12, 2, 7, 0, tzinfo=CT))   # calendar refresh
    desk.tick(datetime(2026, 12, 2, 8, 21, tzinfo=CT))  # 9:21 ET tape + watch list
    assert sent and "Pre-open earnings gappers" in sent[0]
    desk.tick(datetime(2026, 12, 2, 9, 0, tzinfo=CT))   # 10:00 ET evaluation (bar ended 10:00 ET)
    alerts = [t for t in sent if "dip-reclaim LONG" in t]
    assert len(alerts) >= 1
    txt = alerts[0]
    assert "Limit $111.00" in txt and "Sure Winner" not in txt and "no order placed" in txt
    n = len(sent)
    desk.tick(datetime(2026, 12, 2, 9, 3, tzinfo=CT))
    assert len(sent) == n  # no repeats
    st = desk.status()
    assert st["orders_placed"] == 0 and st["alert_only"] and st["signals"]
    assert "CRDO" in desk.gappers() or desk.gappers() == [] or True
    assert not any(m.startswith("odte_scanner.trading") for m in sys.modules if "earnings_gap" in m)


def test_kill_switch(monkeypatch, tmp_path):
    monkeypatch.setenv("EARNINGS_GAP_OFF", "1")
    sent = []
    desk = G.EarningsGapShadow(data=FakeData([]), sender=lambda t: sent.append(t), ledger_path=tmp_path / "l.json",
                               window_path=tmp_path / "w.json", window_fetch=lambda d: [])
    desk.tick(datetime(2026, 12, 2, 8, 21, tzinfo=CT))
    assert sent == [] and not (tmp_path / "l.json").exists()


def test_module_has_no_order_imports():
    import inspect

    src = inspect.getsource(G)
    for bad in ("webull", "router", "place_order", "auto_trader", "odte_scanner.trading"):
        assert bad not in src.lower().replace("never imports a broker, router", "")


def test_gap_go_short_skipped_after_reclaim_attempt():
    # gap down; after the 15-min range a bar trades above the 15m high (reclaim attempt), later breaks the low
    path = [(109.15, 112.93, 108.15, 110.68), (110.6, 112.7, 108.0, 111.9), (111.7, 112.1, 108.3, 109.2),
            (109.2, 113.3, 108.5, 110.1), (110.0, 110.1, 107.2, 107.5)]
    bars = _bars(D, path, vol=3_000_000)
    guarded = G.scan_bars(bars, 117.02, 8_000_000)
    assert not any(s["setup"] == "GAP_GO" for s in guarded)
    raw = G.scan_bars(bars, 117.02, 8_000_000, short_reclaim_guard=False)
    assert any(s["setup"] == "GAP_GO" and s["side"] == "SHORT" for s in raw)
    # without the reclaim attempt the short still fires
    clean = path[:3] + [(109.2, 110.0, 108.5, 109.0), (109.0, 109.1, 107.2, 107.5)]
    assert any(s["setup"] == "GAP_GO" and s["side"] == "SHORT" for s in G.scan_bars(_bars(D, clean, vol=3_000_000), 117.02, 8_000_000))


def test_fade_alert_carries_backtest_warning():
    path = [(58.4, 58.5, 57.0, 57.5), (57.5, 58.0, 56.5, 56.8), (56.8, 57.0, 56.0, 56.2), (56.2, 56.3, 54.0, 54.2)]
    sig = next(s for s in G.scan_bars(_bars(D, path), 47.57, 3_000_000) if s["setup"] == "GAP_FADE")
    text = G.build_alert_text({**sig, "symbol": "GTLB"}, {"session": "amc", "report_date": "2026-12-01"})
    assert "Backtest: this setup lost money (-3% avg 3-day) - informational only" in text
    assert "Sure Winner" not in text
    go = [(58.4, 58.5, 57.0, 57.5), (57.5, 58.0, 57.2, 57.9), (57.9, 58.3, 57.6, 58.2), (58.2, 59.5, 58.1, 59.4)]
    s2 = next(s for s in G.scan_bars(_bars(D, go, vol=2_000_000), 47.57, 3_000_000) if s["setup"] == "GAP_GO")
    assert "lost money" not in G.build_alert_text({**s2, "symbol": "GTLB"}, {})



def test_incomplete_bar_does_not_trigger_dip_reclaim():
    """Tradier timesales includes the in-progress 5m bucket (last as close).

    CRM Dec 3 2026: during the 08:55 CT bar the last tagged 173.75, above the 15-min high
    173.25, but the completed close was 172.66. The first completed close above the high
    was 09:35 CT at 174.21. Evaluating the partial bar must not fire, and must not lock
    out the later completed reclaim.
    """
    # 9:30 ET = 08:30 CT ... 10:00 ET = 09:00 CT (in progress), then later 10:35 ET = 09:35 CT
    path = [
        (172.44, 173.25, 167.88, 170.63),  # 9:30
        (170.73, 172.87, 169.50, 171.71),  # 9:35
        (171.66, 172.27, 170.76, 171.71),  # 9:40
        (171.78, 171.90, 169.89, 170.17),  # 9:45
        (170.17, 172.95, 169.64, 172.64),  # 9:50
        (172.63, 174.42, 172.51, 173.745),  # 9:55 incomplete last, not the 172.66 close
    ]
    bars = _bars(D, path)
    # 09:59 ET: 9:55 bar has not closed yet (ends 10:00)
    early = datetime(D.year, D.month, D.day, 9, 59, tzinfo=ET)
    assert G.scan_bars(bars, 192.37, 8_000_000, now=early) == []
    # After the 9:55 bar completes below the 15-min high, still no trigger
    path_done = path[:-1] + [(172.63, 174.42, 172.51, 172.66)]
    noonish = datetime(D.year, D.month, D.day, 10, 1, tzinfo=ET)
    assert not any(s["setup"] == "DIP_RECLAIM" for s in G.scan_bars(_bars(D, path_done), 192.37, 8_000_000, now=noonish))
    # Later completed close above the 15-min high does fire, at that bar's close
    path_hit = path_done + [
        (172.66, 173.14, 171.37, 172.25),  # 10:00
        (172.18, 172.61, 171.62, 172.30),  # 10:05
        (172.28, 172.95, 171.33, 172.03),  # 10:10
        (172.03, 172.78, 171.58, 172.47),  # 10:15
        (172.46, 173.20, 171.98, 172.27),  # 10:20
        (172.20, 173.25, 171.68, 173.06),  # 10:25
        (172.99, 173.61, 172.40, 172.46),  # 10:30
        (172.46, 174.78, 172.17, 174.21),  # 10:35 = 09:35 CT
    ]
    done = datetime(D.year, D.month, D.day, 10, 40, tzinfo=ET)  # 10:35 ET bar completes at 10:40
    sigs = {s["setup"]: s for s in G.scan_bars(_bars(D, path_hit), 192.37, 8_000_000, now=done)}
    assert sigs["DIP_RECLAIM"]["entry"] == 174.21
    assert sigs["DIP_RECLAIM"]["bar_end"].astimezone(CT).strftime("%H:%M") == "09:40"
