"""MWF Reversal 0DTE shadow desk. Hermetic: fake market, fake sender, fixed clock."""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from odte_scanner.ext_hours.common import CT
from odte_scanner.signals import mwf_reversal_shadow as mw

MOD = Path(mw.__file__)
ROOT = MOD.parents[2]
DAY = date(2026, 12, 7)  # Monday


def ct(h, m, s=0, d=DAY):
    return datetime(d.year, d.month, d.day, h, m, s, tzinfo=CT)


def daily_hist(close=100.0, low=99.0, rng=2.0, n=30, day=DAY):
    out = []
    for i in range(n, 0, -1):
        d = day - timedelta(days=i)
        out.append({"date": d.isoformat(), "open": close, "high": close + rng / 2, "low": close - rng / 2, "close": close})
    out[-1]["low"] = low
    return out


def session(open_px=98.5, low_px=97.5, reclaim=True, day=DAY, rising=False):
    """Gap-down session (prior close 100, ATR 2): slide to `low_px` by 8:45, base, then a VWAP reclaim at 9:00."""
    bars = []
    t0 = ct(8, 30, d=day)
    for i in range(78):
        t = t0 + timedelta(minutes=5 * i)
        if rising:
            o = open_px + 0.05 * i
            c = o + 0.05
        elif i <= 3:  # 8:30-8:45 slide
            o = open_px - (open_px - low_px) * i / 4
            c = open_px - (open_px - low_px) * (i + 1) / 4
        elif i < 6:  # 8:50, 8:55 base just above the low
            o = c = low_px + 0.1
        elif i == 6:  # 9:00 reclaim bar
            o = low_px + 0.1
            c = (open_px + 0.2) if reclaim else low_px + 0.15
        else:
            o = c = (open_px + 0.2) if reclaim else low_px + 0.15
        hi, lo = max(o, c) + 0.02, min(o, c) - 0.02
        if not rising and i == 3:
            lo = low_px
        bars.append({"t": t, "o": o, "h": hi, "l": lo, "c": c, "v": 1000.0})
    return bars


def hist5():
    out, t0 = [], ct(8, 30, d=DAY - timedelta(days=3))
    for i in range(78):
        out.append({"t": t0 + timedelta(minutes=5 * i), "o": 100.0, "h": 100.1, "l": 99.9, "c": 100.0 + (0.05 if i % 2 else -0.05), "v": 1000.0})
    return out


class FakeMarket:
    def __init__(self):
        self.today_bars = {"SPY": session(open_px=600.0, rising=True)}
        self.book = {}
        self.calls = []
        self.exps = [DAY.isoformat(), "2026-12-09", "2026-12-11"]

    def daily(self, ticker, start, end):
        self.calls.append(("daily", ticker))
        return daily_hist()

    def bars5(self, ticker, start, end):
        self.calls.append(("bars5", ticker))
        if start == end:
            return list(self.today_bars.get(ticker, []))
        return hist5()

    def expirations(self, ticker):
        return list(self.exps)

    def strikes(self, ticker, expiry, side):
        return [float(k) for k in range(80, 121)]

    def quotes(self, occs):
        self.calls.append(("quotes", tuple(occs)))
        return {o: self.book[o] for o in occs if o in self.book}


class Sent(list):
    def __call__(self, text):
        self.append(text)
        return {"ok": True}


@pytest.fixture()
def desk(tmp_path, monkeypatch):
    monkeypatch.delenv("MWF_REVERSAL_SHADOW_OFF", raising=False)
    m, sent = FakeMarket(), Sent()
    return mw.MwfReversalShadow(market=m, sender=sent, path=tmp_path / "mw.json"), m, sent


SPY_OK = {f"{h:02d}:{m:02d}": True for h in range(8, 15) for m in range(0, 60, 5)}
PREV = {"close": 100.0, "low": 99.0}


# ------------------------------------------------------------------ rule
def test_detects_gap_down_vwap_reclaim():
    sig = mw.detect(session(), [b["c"] for b in hist5()], 2.0, PREV, SPY_OK, "AMD")
    assert sig and sig["trigger"] == "VWAP reclaim"
    assert datetime.fromisoformat(sig["signal_bar"]).strftime("%H:%M") == "09:00"
    assert sig["swept_prior_low"] is True and sig["session_low"] == 97.5 and sig["gap_atr"] == -0.75


@pytest.mark.parametrize("kw,prev,spy", [
    ({"open_px": 99.5, "low_px": 98.5}, PREV, SPY_OK),                       # gap only -0.25 ATR
    ({"open_px": 98.5, "low_px": 96.0}, PREV, SPY_OK),                       # low > 1 ATR below the open
    ({"reclaim": False}, PREV, SPY_OK),                                      # no trigger
    ({}, PREV, {}),                                                          # SPY below VWAP
])
def test_rejections(kw, prev, spy):
    hist = [b["c"] for b in hist5()]
    assert mw.detect(session(**kw), hist, 2.0, prev, spy, "AMD") is None


def test_confluence_required(monkeypatch):
    hist = [b["c"] for b in hist5()]
    no_sweep = {"close": 100.0, "low": 90.0}
    sig = mw.detect(session(), hist, 2.0, no_sweep, SPY_OK, "AMD")
    assert sig and sig["swept_prior_low"] is False and sig["rsi_at_low"] <= mw.RSI_MAX  # RSI leg alone
    monkeypatch.setattr(mw, "RSI_MAX", 5.0)
    assert mw.detect(session(), hist, 2.0, no_sweep, SPY_OK, "AMD") is None            # neither leg
    assert mw.detect(session(), hist, 2.0, PREV, SPY_OK, "AMD") is not None            # sweep leg alone


def test_late_signal_ignored():
    bars = session()
    shifted = [{**b, "t": b["t"] + timedelta(minutes=40)} for b in bars]  # reclaim at 9:40
    assert mw.detect(shifted, [], 2.0, PREV, {k: True for k in SPY_OK} | {"09:40": True}, "AMD") is None


def test_rsi_and_vwap_helpers():
    r = mw.rsi_series([10, 9, 8, 7, 6, 5, 4, 3])
    assert r[0] is None and r[-1] == 0.0
    assert mw.pick_strikes([95, 97.5, 100, 102.5], 98.6) == (100.0, 102.5)


def test_signal_alert_target_exit(desk):
    d, m, sent = desk
    m.today_bars["AMD"] = session()
    d.tick(ct(9, 6))
    tr = [t for t in d.ledger.load()["trades"] if t["ticker"] == "AMD"]
    assert len(tr) == 1 and tr[0]["status"] == "signal" and tr[0]["contract"] == "AMD261207C00099000"
    assert tr[0]["otm1_contract"] == "AMD261207C00100000" and tr[0]["size"] == 1.0
    m.book["AMD261207C00099000"] = {"bid": 0.95, "ask": 1.0}
    d.tick(ct(9, 7))
    t = [t for t in d.ledger.load()["trades"] if t["ticker"] == "AMD"][0]
    assert t["status"] == "open" and t["entry_ask"] == 1.0 and t["target_bid"] == 2.01
    txt = sent[-1]
    assert "MWF Reversal (shadow)" in txt and "Limit $1.00" in txt and "no order placed" in txt
    assert "Sure Winner" not in txt and "sure winner" not in txt.lower()
    m.book["AMD261207C00099000"] = {"bid": 2.1, "ask": 2.2}
    d.tick(ct(9, 30))
    t = [t for t in d.ledger.load()["trades"] if t["ticker"] == "AMD"][0]
    assert t["status"] == "closed" and t["exit_reason"] == "target" and t["ret"] > 1.0
    assert "Limit exit $2.10" in sent[-1]
    assert d.ledger.load()["orders_placed"] == 0


def test_stop_and_time_stop(desk):
    d, m, sent = desk
    m.today_bars["AMD"] = session()
    d.tick(ct(9, 6))
    m.book["AMD261207C00099000"] = {"bid": 0.95, "ask": 1.0}
    d.tick(ct(9, 7))
    # stop: a completed bar closes below the 97.5 low
    bars = session()
    bars[10] = {**bars[10], "c": 97.0, "l": 96.9}
    m.today_bars["AMD"] = bars
    d._last_fetch.clear()
    m.book["AMD261207C00099000"] = {"bid": 0.30, "ask": 0.35}
    d.tick(ct(9, 30))
    t = [t for t in d.ledger.load()["trades"] if t["ticker"] == "AMD"][0]
    assert t["status"] == "closed" and t["exit_reason"] == "stop"


def test_time_stop(desk):
    d, m, sent = desk
    m.today_bars["AMD"] = session()
    d.tick(ct(9, 6))
    m.book["AMD261207C00099000"] = {"bid": 0.95, "ask": 1.0}
    d.tick(ct(9, 7))
    m.book["AMD261207C00099000"] = {"bid": 1.2, "ask": 1.3}
    d.tick(ct(12, 59))
    assert [t for t in d.ledger.load()["trades"] if t["ticker"] == "AMD"][0]["status"] == "open"
    d.tick(ct(13, 0, 5))
    t = [t for t in d.ledger.load()["trades"] if t["ticker"] == "AMD"][0]
    assert t["status"] == "closed" and t["exit_reason"] == "time"


def test_no_same_day_expiry_and_friday_size(desk, tmp_path):
    d, m, sent = desk
    m.exps = ["2026-12-11"]
    m.today_bars["AMD"] = session()
    d.tick(ct(9, 6))
    assert d.ledger.load()["trades"] == []
    fri = date(2026, 12, 11)
    m2, s2 = FakeMarket(), Sent()
    m2.exps = [fri.isoformat()]
    m2.today_bars = {"SPY": session(open_px=600.0, rising=True, day=fri), "AMD": session(day=fri)}
    d2 = mw.MwfReversalShadow(market=m2, sender=s2, path=tmp_path / "f.json")
    d2.tick(ct(9, 6, d=fri))
    tr = [t for t in d2.ledger.load()["trades"] if t["ticker"] == "AMD"]
    assert tr and tr[0]["size"] == 0.5


def test_tuesday_and_kill_switch(desk, monkeypatch):
    d, m, sent = desk
    tue = date(2026, 12, 8)
    m.exps = [tue.isoformat()]
    m.today_bars = {"SPY": session(open_px=600.0, rising=True, day=tue), "AMD": session(day=tue)}
    d.tick(ct(9, 6, d=tue))
    assert d.ledger.load()["trades"] == []
    monkeypatch.setenv("MWF_REVERSAL_SHADOW_OFF", "1")
    m.today_bars["AMD"] = session()
    d.tick(ct(9, 6))
    assert d.ledger.load()["trades"] == []
    assert mw.start_mwf_reversal_shadow() is False


def test_gate_math():
    tl = mw.tally([])
    g = mw.gate(tl, DAY)
    assert g["verdict"] == "collecting" and g["auto_promote"] is False and g["min_t"] == 2.0


# ---------------------------------------------------- no orders / no SSE
def test_module_imports_no_broker_router_order_or_stream():
    banned = ("odte_scanner.trading", "router", "webull", "sniper", "auto_trader", "paper", "bullflow", "polygon")
    tree = ast.parse(MOD.read_text())
    for node in ast.walk(tree):
        mods = [a.name for a in node.names] if isinstance(node, ast.Import) else (
            [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
        for mname in mods:
            assert not any(b in mname.lower() for b in banned), mname
    src = MOD.read_text()
    for bad in ("place_order", "/trading/orders", "/accounts/", "streaming", "text/event-stream", "requests.",
                ".post(", "event-stream", "EventSource", "Sure Winner"):
        assert bad not in src, bad


def test_full_cycle_no_orders_no_network(tmp_path):
    code = f"""
import sys, json, threading, requests
calls = []
def boom(*a, **k):
    calls.append(str(a[0] if a else k.get('url')))
    raise AssertionError('network')
requests.post = requests.get = requests.request = boom
requests.Session.request = lambda self, *a, **k: boom(*a, **k)
sys.path.insert(0, {str(ROOT)!r})
from tests.test_mwf_reversal_shadow import FakeMarket, Sent, session, ct
from odte_scanner.signals import mwf_reversal_shadow as mw
from pathlib import Path
m, sent = FakeMarket(), Sent()
d = mw.MwfReversalShadow(market=m, sender=sent, path=Path({str(tmp_path)!r}) / "r.json")
m.today_bars["AMD"] = session(); m.today_bars["NVDA"] = session()
d.tick(ct(9, 6))
for t in d.ledger.load()["trades"]:
    if t.get("contract"): m.book[t["contract"]] = {{"bid": 1.0, "ask": 1.1}}
d.tick(ct(9, 7))
for k in list(m.book): m.book[k] = {{"bid": 1.2, "ask": 1.3}}
d.tick(ct(13, 1))
bad = sorted(x for x in sys.modules if x.startswith('odte_scanner.trading') or 'router' in x or x.startswith('webull')
             or x.endswith('signals.bullflow') or x.endswith('data.polygon'))
st = d.status()
print(json.dumps({{"bad": bad, "net": calls, "orders": st["orders_placed"], "enabled": st["orders_enabled"],
                  "closed": sorted(t["exit_reason"] for t in st["closed"] if t["ticker"] in ("AMD", "NVDA"))}}))
"""
    env = {**os.environ, "MWF_REVERSAL_SHADOW_OFF": "", "SIGNAL_DESK_OFFLINE": "", "BULLFLOW_API_KEY": ""}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    res = json.loads(out.stdout.strip().splitlines()[-1])
    assert res == {"bad": [], "net": [], "orders": 0, "enabled": False, "closed": ["time", "time"]}


# ------------------------------------------------------------------- API
def test_api_endpoint(monkeypatch, tmp_path):
    import odte_scanner.trading.auto_trader as at
    from odte_scanner.ui import create_app

    monkeypatch.setenv("MWF_REVERSAL_SHADOW_PATH", str(tmp_path / "none.json"))
    monkeypatch.setattr(at, "_maybe_import_history", lambda *a, **k: {})
    monkeypatch.setattr(at, "_maybe_close_expired", lambda *a, **k: {})
    c = create_app().test_client()
    r = c.get("/api/mwf_reversal_shadow")
    assert r.status_code == 200
    b = r.get_json()
    assert b["shadow_only"] is True and b["orders_enabled"] is False and b["orders_placed"] == 0
    assert b["kill_switch"] == "MWF_REVERSAL_SHADOW_OFF" and b["label"] == "MWF Reversal (shadow)"
    assert b["tally"]["trades"] == 0 and b["gate"]["auto_promote"] is False
    assert c.get("/api/reversal_shadow").status_code == 200
