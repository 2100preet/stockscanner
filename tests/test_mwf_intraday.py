"""MWF Intraday desk (rules A–E). Hermetic: fake market, fake sender, fixed clock, temp ledgers."""
from __future__ import annotations

import ast
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from odte_scanner.desks import routing, webull_desk
from odte_scanner.ext_hours.common import CT
from odte_scanner.signals import mwf_intraday as mi

MOD = Path(mi.__file__)
MON = date(2026, 12, 7)
THU = date(2026, 12, 3)  # START_DAY, a Thursday (1DTE into Friday weekly)
FRI = date(2026, 12, 11)



@pytest.fixture(autouse=True)
def _paper_mechanics_not_demoted(monkeypatch):
    # These tests cover the paper-order mechanics. The shipped config demotes the desk to alerts-only
    # (tests/test_alerts_only_desks.py covers that), so switch the demotion off here.
    monkeypatch.setenv("ALERTS_ONLY_DESKS", "none")


def ct(d, h, m):
    return datetime(d.year, d.month, d.day, h, m, tzinfo=CT)


def mk(d, closes, highs=None, lows=None, opens=None):
    out = []
    for i, c in enumerate(closes):
        o = opens[i] if opens else (closes[i - 1] if i else c)
        h = highs[i] if highs else max(o, c) + 0.05
        lo = lows[i] if lows else min(o, c) - 0.05
        out.append({"t": ct(d, 8, 30) + timedelta(minutes=5 * i), "o": o, "h": h, "l": lo, "c": c, "v": 1000.0})
    return out


def early_low_session(d=MON):
    # 8:30-8:50 slide to 98, base, reclaim VWAP at 9:15, drift up.
    closes = [99.5, 99.0, 98.5, 98.2, 98.1, 98.3, 98.4, 98.5, 98.6] + [100.5 + 0.05 * k for k in range(69)]
    return mk(d, closes)


def early_high_session(d=FRI):
    # pop to 102 by 8:50, fade under VWAP at 9:20.
    closes = [100.5, 101.2, 101.8, 102.0, 101.7, 101.3, 101.0, 100.9, 100.3] + [99.8 - 0.05 * k for k in range(69)]
    return mk(d, closes)


def down_by_11_session(d=MON):
    # open 100, grind to 98.6 by 11:00, hold a tiny range 11:00-11:10, break at 11:15.
    closes = [100 - 0.05 * k for k in range(30)]  # 8:30..10:55 -> 98.55
    closes += [98.55, 98.6, 98.58, 98.2] + [98.1 - 0.02 * k for k in range(44)]
    return mk(d, closes, opens=[100.0] + closes[:-1])


def test_rule_a_detects_first_reclaim_after_early_low():
    bars = early_low_session()
    sig = mi.detect_a(bars, {b["t"].strftime("%H:%M"): True for b in bars}, "TSLA")
    assert sig and sig["stop_dir"] == "below"
    assert datetime.fromisoformat(sig["signal_bar"]).strftime("%H:%M") == "09:10"


def test_rule_a_needs_spy_above_vwap():
    assert mi.detect_a(early_low_session(), {}, "TSLA") is None
    bars = early_low_session()
    assert mi.detect_a(bars, {}, "SPY") is not None  # SPY's own reclaim satisfies the filter


def test_rule_b_detects_first_vwap_loss_after_first_hour_high():
    sig = mi.detect_b(early_high_session())
    assert sig and sig["stop_dir"] == "above" and abs(sig["level"] - 102.05) < 1e-9


def test_rule_c_requires_down_1pct_at_11_and_breaks_range():
    bars = down_by_11_session()
    sig = mi.detect_c(bars, bars[0]["o"])
    assert sig and datetime.fromisoformat(sig["signal_bar"]).strftime("%H:%M") == "11:15"
    flat = mk(MON, [100.0] * 78)
    assert mi.detect_c(flat, 100.0) is None


def test_rule_d_noon_vwap_rejection():
    closes = [100 - 0.05 * k for k in range(30)] + [98.4, 98.3, 98.35, 98.2] + [98.1] * 44
    bars = mk(MON, closes)
    bars[33]["h"] = 99.9  # 11:15 tags VWAP from below and closes under it
    sig = mi.detect_d(bars)
    assert sig and datetime.fromisoformat(sig["signal_bar"]).strftime("%H:%M") == "11:15"


def test_put_strike_is_first_at_or_below_spot():
    assert mi.pick_strike([95, 97.5, 100, 102.5], 99.9, "P") == 97.5
    assert mi.pick_strike([95, 97.5, 100, 102.5], 99.9, "C") == 100


def test_cheap_strike_prefers_highest_strike_in_band():
    ks = [100.0, 102.5, 105.0, 107.5]
    mids = {100.0: 1.20, 102.5: 0.45, 105.0: 0.32, 107.5: 0.18}
    assert mi.pick_cheap_strike(ks, mids, 99.9) == 105.0  # both 102.5 and 105 in band; highest K
    assert mi.pick_cheap_strike(ks, {100.0: 0.22, 102.5: 0.18}, 99.9) == 100.0  # nearest mid below 0.50
    assert mi.pick_cheap_strike(ks, {100.0: 1.20, 102.5: 0.80}, 99.9) is None


def _flush_reclaim_session(d):
    """Early flush under the 08:30 OR low, first VWAP reclaim within 3 bars."""
    # 08:30 open 100, OR low 99.40; 08:40 makes the running low 98.80; 08:50 first reclaim.
    closes = [99.70, 99.20, 98.90, 99.10, 100.40] + [100.50] * 73
    opens = [100.00, 99.70, 99.20, 98.90, 99.10] + [100.40] + [100.50] * 72
    lows = [99.40, 99.00, 98.80, 98.95, 99.10] + [100.30] * 73
    highs = [100.10, 99.70, 99.20, 99.30, 100.50] + [100.70] * 73
    return mk(d, closes, highs=highs, lows=lows, opens=opens)


def test_rule_e_detects_first_reclaim_after_flush():
    bars = _flush_reclaim_session(MON)
    spy = {b["t"].strftime("%H:%M"): True for b in bars}
    sig = mi.detect_e(bars, spy, "IWM")
    assert sig and sig["stop_dir"] == "below"
    assert datetime.fromisoformat(sig["signal_bar"]).strftime("%H:%M") == "08:50"
    assert abs(sig["level"] - 98.80) < 1e-9


def test_rule_e_needs_flush_and_spy():
    # Small dip, not a flush (must stay at/above the 08:30 OR low and within 0.25% of the open).
    closes = [100.0, 99.95, 99.97, 100.2] + [100.3] * 74
    opens = [100.0, 100.0, 99.95, 99.97] + [100.2] + [100.3] * 73
    lows = [99.90, 99.92, 99.94, 99.97] + [100.2] * 74  # OR low 99.90; later bars do not undercut it
    highs = [100.1, 100.0, 100.0, 100.3] + [100.4] * 74
    bars = mk(MON, closes, highs=highs, lows=lows, opens=opens)
    spy = {b["t"].strftime("%H:%M"): True for b in bars}
    assert mi.detect_e(bars, spy, "IWM") is None
    bars = _flush_reclaim_session(MON)
    assert mi.detect_e(bars, {}, "IWM") is None
    assert mi.detect_e(bars, {}, "SPY") is not None


def test_only_b_and_c_passed():
    assert {k for k, r in mi.RULES.items() if r["passed"]} == {"B", "C"}
    assert mi.RULES["E"]["passed"] is False
    assert mi.SUBSET["E"] == "V-Reversal"
    assert 3 in mi.RULES["E"]["days"] and "IWM" in mi.RULES["E"]["tickers"]


class Market:
    def __init__(self, bars, quotes, exps=None):
        self.bars, self.book, self.exps = bars, quotes, exps

    def expirations(self, t):
        if self.exps is None:
            return [MON.isoformat(), FRI.isoformat()]
        if isinstance(self.exps, dict):
            return list(self.exps.get(t, self.exps.get("*", [])))
        return list(self.exps)

    def bars5(self, t, s, e):
        return list(self.bars.get(t, []))

    def strikes(self, t, exp, side):
        return [95.0, 97.5, 100.0, 102.5, 105.0]

    def quotes(self, occs):
        return {o: self.book[o] for o in occs if o in self.book}


class Sent(list):
    def __call__(self, text):
        self.append(text)
        return {"ok": True}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in (mi.KILL_ENV, mi.PAPER_KILL_ENV, "MWF_INTRADAY_ACCOUNT_ID"):
        monkeypatch.delenv(k, raising=False)


def _desk(tmp_path, bars, quotes, exps=None):
    sent = Sent()
    paper = mi.PaperRouter(path=tmp_path / "paper.json", environ={})
    d = mi.MwfIntraday(market=Market(bars, quotes, exps=exps), sender=sent, path=tmp_path / "led.json", paper=paper)
    return d, sent, paper


def test_failing_rule_a_alerts_only_never_paper(tmp_path):
    bars = {"TSLA": early_low_session(), "SPY": early_low_session()}
    k = "TSLA261207C00100000"
    d, sent, paper = _desk(tmp_path, bars, {k: {"bid": 1.0, "ask": 1.1}, "SPY261207C00100000": {"bid": 1.0, "ask": 1.1}})
    d.tick(ct(MON, 9, 20))
    d.tick(ct(MON, 9, 21))
    trades = d.ledger.load()["trades"]
    a = [t for t in trades if t["rule"] == "A" and t["ticker"] == "TSLA"][0]
    assert a["status"] == "open" and not a.get("paper_mode")
    assert paper.summary()["trades"] == 0
    txt = [s for s in sent if "TSLA" in s][0]
    assert "alert only, no order placed" in txt and mi.FAIL_LINE in txt and "Limit $1.10" in txt
    assert "V-Reversal" in txt and "High-to-Low" not in txt
    assert "sure winner" not in txt.lower()


def test_passing_rule_b_paper_internal_when_no_account(tmp_path):
    bars = {"NVDA": early_high_session()}
    k = "NVDA261211P00100000"
    q = {k: {"bid": 1.0, "ask": 1.1}}
    d, sent, paper = _desk(tmp_path, bars, q)
    d.tick(ct(FRI, 9, 1))
    d.tick(ct(FRI, 9, 2))
    t = [x for x in d.ledger.load()["trades"] if x["ticker"] == "NVDA"][0]
    assert t["rule"] == "B" and t["paper_mode"] == "internal_paper" and t["contract"] == k
    row = paper.book.load()["trades"][0]
    assert row["contracts"] == 1 and row["route"] == "internal" and row["status"] == "open"
    q[k] = {"bid": 2.5, "ask": 2.6}
    d.tick(ct(FRI, 9, 10))
    row = paper.book.load()["trades"][0]
    assert row["status"] == "closed" and row["exit_reason"] == "take_profit" and row["pnl"] > 0
    assert any("PAPER order" in s and "no live money" in s for s in sent)
    assert any("High-to-Low" in s and "Rule B" in s for s in sent)
    assert any("V-Reversal" in s for s in sent) is False


def test_paper_kill_switch(tmp_path, monkeypatch):
    monkeypatch.setenv(mi.PAPER_KILL_ENV, "1")
    d, sent, paper = _desk(tmp_path, {"NVDA": early_high_session()}, {"NVDA261211P00100000": {"bid": 1.0, "ask": 1.1}})
    d.tick(ct(FRI, 9, 1))
    d.tick(ct(FRI, 9, 2))
    assert paper.summary()["trades"] == 0
    assert d.ledger.load()["trades"][0]["status"] == "open"


def test_desk_kill_switch(tmp_path, monkeypatch):
    monkeypatch.setenv(mi.KILL_ENV, "1")
    d, sent, _ = _desk(tmp_path, {"NVDA": early_high_session()}, {})
    d.tick(ct(FRI, 9, 1))
    assert d.ledger.load()["trades"] == [] and sent == []


def test_paper_caps(tmp_path):
    p = mi.PaperRouter(path=tmp_path / "p.json", environ={})
    day = FRI.isoformat()
    for i, (rule, tk) in enumerate([("B", "NVDA"), ("B", "META"), ("B", "TSLA"), ("C", "MU"), ("C", "AMD")]):
        t = {"id": f"{day}:{tk}:{rule}", "rule": rule, "date": day, "ticker": tk, "right": "P",
             "contract": f"{tk}X", "expiry": day, "strike": 100.0}
        p.open(t, 1.0, 1.1, ct(FRI, 9, 30 + i), lambda _x: {"ok": True})
    rows = p.book.load()["trades"]
    assert [r["ticker"] for r in rows] == ["NVDA", "META", "MU"]  # 2 per rule, 3 per day


def test_failing_rule_cannot_paper_even_if_called(tmp_path):
    p = mi.PaperRouter(path=tmp_path / "p.json", environ={})
    t = {"id": "x", "rule": "D", "date": MON.isoformat(), "ticker": "MU", "right": "P", "contract": "MUX",
         "expiry": MON.isoformat(), "strike": 100.0}
    assert p.open(t, 1.0, 1.1, ct(MON, 11, 30), lambda _x: {"ok": True}) is None
    assert p.book.load()["trades"] == []


def test_routing_uses_only_dedicated_account():
    assert routing.dedicated_account_id("mwf_intraday", {"WEBULL_ACCOUNT_ID": "SHARED"}) == ""
    r = routing.resolve_route("mwf_intraday", live_trading={"sandbox": True, "paper": True},
                              environ={"MWF_INTRADAY_ACCOUNT_ID": "MWI-1", "WEBULL_ACCOUNT_ID": "SHARED"})
    assert r["mode"] == "sandbox" and r["account_id"] == "MWI-1" and r["host"] == "api.sandbox.webull.com"
    assert webull_desk.PREFIX["mwf_intraday"] == "mwi"


def test_webull_sandbox_path_uses_desk_tagged_paper_orders(tmp_path, monkeypatch):
    monkeypatch.setenv("WEBULL_LOCAL_RATE_LIMIT", "0")
    from odte_scanner.trading.webull import WebullBroker

    class Api:
        def __init__(self):
            self.placed = []

        def place_option(self, account, orders):
            self.placed.append((account, dict(orders[0])))
            return {"client_order_id": orders[0]["client_order_id"]}

        def get_order_detail(self, account, cid):
            return {"order_status": "SUBMITTED", "filled_quantity": "0", "total_quantity": 1, "avg_filled_price": None}

    broker = WebullBroker(enabled=True, dry_run=False, sandbox=True, paper=True, account_id="MWI-1",
                          app_key="k", app_secret="s", ledger_path=tmp_path / "wb.json", submit_interval_sec=0)
    api = Api()
    broker._order_api = api  # noqa: SLF001
    broker._session_now = ct(FRI, 9, 2)  # noqa: SLF001
    p = mi.PaperRouter(path=tmp_path / "p.json", broker=broker, environ={})
    t = {"id": "d:NVDA:B", "rule": "B", "date": FRI.isoformat(), "ticker": "NVDA", "right": "P",
         "contract": "NVDA261211P00100000", "expiry": FRI.isoformat(), "strike": 100.0}
    mode = p.open(t, 1.0, 1.1, ct(FRI, 9, 2), lambda _x: {"ok": True})
    assert mode == "webull_sandbox"
    row = p.book.load()["trades"][0]
    assert row["route"] == "webull" and row["orders"][0]["id"].startswith("mwi-") and row["target_qty"] == 1
    assert row["account_id"] == "MWI-1"
    assert broker.sandbox is True
    assert len(api.placed) == 1 and api.placed[0][0] == "MWI-1"
    assert api.placed[0][1]["client_order_id"].startswith("mwi-")


def test_isolated_holdings_includes_mwf_paper_book(tmp_path):
    import json

    path = tmp_path / "p.json"
    path.write_text(json.dumps({"trades": [{"route": "webull", "contract": "NVDA261211P00100000", "status": "open",
                                             "contracts": 1, "account_id": "ACCT-CASH", "orders": []}]}))
    assert webull_desk.isolated_holdings({"mwf_intraday": path}) == {"NVDA261211P00100000": 1.0}
    lots = webull_desk.isolated_lots({"mwf_intraday": path})
    assert lots == [{"contract": "NVDA261211P00100000", "quantity": 1.0, "account_id": "ACCT-CASH"}]


def test_subtract_isolated_hides_mwf_lots_only_on_the_cash_account():
    """Challenge (cash) must not see MWF lots; Gold must not lose a same-OCC lot."""
    lots = [
        {"contract": "NVDA261211P00100000", "quantity": 1.0, "account_id": "ACCT-CASH"},
        {"contract": "SPY261116C00100000", "quantity": 1.0},
    ]
    held = {"NVDA261211P00100000": 1.0, "SPY261116C00100000": 1.0}
    rows = [
        {"contract": "SPY261116C00100000", "quantity": 3.0, "account_id": "ACCT-MARGIN"},
        {"contract": "NVDA261211P00100000", "quantity": 1.0, "account_id": "ACCT-MARGIN"},
        {"contract": "NVDA261211P00100000", "quantity": 1.0, "account_id": "ACCT-CASH"},
        {"contract": "AAPL261211P00100000", "quantity": 2.0, "account_id": "ACCT-CASH"},
    ]
    out = webull_desk.subtract_isolated(rows, held, "ACCT-MARGIN", lots=lots)
    by = {(r["contract"], r["account_id"]): r["quantity"] for r in out}
    assert by[("SPY261116C00100000", "ACCT-MARGIN")] == 2.0
    assert by[("NVDA261211P00100000", "ACCT-MARGIN")] == 1.0
    assert ("NVDA261211P00100000", "ACCT-CASH") not in by
    assert by[("AAPL261211P00100000", "ACCT-CASH")] == 2.0


def test_autotrader_hides_mwf_lots_on_challenge_cash_account(monkeypatch):
    from odte_scanner.trading.auto_trader import AutoTrader

    class Broker:
        account_id = "ACCT-MARGIN"
        account_id_2 = "ACCT-CASH"

        def list_option_positions(self, account_id=None):
            if account_id == "ACCT-CASH":
                return [{"contract": "NVDA261211P00100000", "quantity": 1.0},
                        {"contract": "AAPL261211P00100000", "quantity": 2.0}]
            return [{"contract": "SPY261116C00100000", "quantity": 3.0}]

    lots = [
        {"contract": "NVDA261211P00100000", "quantity": 1.0, "account_id": "ACCT-CASH"},
        {"contract": "SPY261116C00100000", "quantity": 1.0},
    ]
    monkeypatch.setattr("odte_scanner.desks.webull_desk.isolated_lots", lambda paths=None: lots)
    monkeypatch.setattr(
        "odte_scanner.desks.webull_desk.isolated_holdings",
        lambda paths=None: {"NVDA261211P00100000": 1.0, "SPY261116C00100000": 1.0},
    )
    rows = AutoTrader(Broker())._managed_positions()
    by = {(r["contract"], r["account_id"]): r["quantity"] for r in rows}
    assert by[("SPY261116C00100000", "ACCT-MARGIN")] == 2.0
    assert ("NVDA261211P00100000", "ACCT-CASH") not in by
    assert by[("AAPL261211P00100000", "ACCT-CASH")] == 2.0


def test_module_has_no_live_or_order_router_imports():
    tree = ast.parse(MOD.read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
        elif isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
    banned = {"odte_scanner.trading.sniper_live", "odte_scanner.trading.auto_trader", "odte_scanner.trading.router",
              "odte_scanner.signals.bullflow", "requests"}
    assert not (names & banned)
    src = MOD.read_text()
    code = src.replace(ast.get_docstring(tree) or "", "").lower()
    assert "api.webull.com" not in code and "webull_live" not in code
    assert "polygon" not in code.replace("no polygon", "")


def test_block_shape_offline():
    out = mi.block()
    assert out["live_orders"] is False and out["label"] == "MWF Intraday (shadow)"
    assert out["rules"]["A"]["mode"] == "alert only" and "Webull PAPER auto-trade" in out["rules"]["B"]["mode"]
    assert out["rules"]["D"]["warning"] == mi.FAIL_LINE
    assert out["rules"]["A"]["subset"] == "V-Reversal"
    assert out["rules"]["B"]["subset"] == out["rules"]["C"]["subset"] == "High-to-Low"
    assert out["rules"]["D"]["subset"] == "High-to-Low"
    assert out["rules"]["E"]["subset"] == "V-Reversal"
    assert out["rules"]["E"]["mode"] == "alert only" and out["rules"]["E"]["passed_backtest"] is False
    assert "Thu" in out["rules"]["E"]["days"] and "IWM" in out["rules"]["E"]["tickers"]
    assert out["rules"]["E"]["warning"] == mi.FAIL_LINE
    assert out["rules"]["B"]["paper_tickers"] == ["NVDA", "GOOGL", "META", "SPCX", "TSLA"]
    assert out["rules"]["B"]["forward_tickers"] == ["NFLX", "ORCL", "CRM", "UBER", "INTC"]
    assert out["rules"]["B"]["forward_mode"] == "forward shadow, alert only"
    assert "forward-test names alert only" in out["rules"]["B"]["mode"]
    assert out["rules"]["C"]["forward_tickers"] == [] and out["rules"]["C"]["paper_tickers"] == ["MU", "AMD", "TQQQ", "SPCX", "NVDA", "AVGO"]


def test_rule_e_thursday_iwm_0dte_alerts_only(tmp_path):
    from odte_scanner.signals.reversal_shadow import occ
    bars = {"IWM": _flush_reclaim_session(THU), "SPY": _flush_reclaim_session(THU),
            "AAPL": early_low_session(THU)}
    iwm_k = occ("IWM", THU.isoformat(), "C", 105.0)  # cheap in-band 105 mid 0.32
    spy_k = occ("SPY", THU.isoformat(), "C", 105.0)
    quotes = {
        iwm_k: {"bid": 0.30, "ask": 0.34},
        occ("IWM", THU.isoformat(), "C", 100.0): {"bid": 1.10, "ask": 1.30},
        occ("IWM", THU.isoformat(), "C", 102.5): {"bid": 0.42, "ask": 0.48},
        occ("IWM", THU.isoformat(), "C", 107.5): {"bid": 0.16, "ask": 0.20},
        spy_k: {"bid": 0.30, "ask": 0.34},
        occ("SPY", THU.isoformat(), "C", 100.0): {"bid": 1.10, "ask": 1.30},
        occ("SPY", THU.isoformat(), "C", 102.5): {"bid": 0.42, "ask": 0.48},
        occ("SPY", THU.isoformat(), "C", 107.5): {"bid": 0.16, "ask": 0.20},
    }
    exps = {"IWM": [THU.isoformat(), FRI.isoformat()], "SPY": [THU.isoformat(), FRI.isoformat()],
            "AAPL": [FRI.isoformat()], "*": [FRI.isoformat()]}
    d, sent, paper = _desk(tmp_path, bars, quotes, exps=exps)
    d.tick(ct(THU, 8, 55))
    d.tick(ct(THU, 8, 56))
    trades = d.ledger.load()["trades"]
    e_iwm = [t for t in trades if t["rule"] == "E" and t["ticker"] == "IWM"]
    assert e_iwm and e_iwm[0]["status"] == "open" and not e_iwm[0].get("paper_mode")
    assert e_iwm[0]["dte"] == 0 and e_iwm[0]["expiry"] == THU.isoformat()
    assert e_iwm[0]["strike"] == 105.0
    assert paper.summary()["trades"] == 0
    txt = [s for s in sent if "IWM" in s][0]
    assert "V-Reversal" in txt and "Rule E" in txt and "alert only, no order placed" in txt
    assert mi.FAIL_LINE in txt and "0DTE" in txt
    assert "sure winner" not in txt.lower()
    # A–D must not fire on Thursday
    assert all(t["rule"] == "E" for t in trades)


def test_rule_e_thursday_aapl_1dte_alerts_only(tmp_path):
    from odte_scanner.signals.reversal_shadow import occ
    nxt = date(2026, 12, 4)  # Friday after THU Dec 3 — 1DTE, not the following weekly
    bars = {"AAPL": _flush_reclaim_session(THU), "SPY": _flush_reclaim_session(THU)}
    k = occ("AAPL", nxt.isoformat(), "C", 105.0)
    quotes = {
        k: {"bid": 0.30, "ask": 0.34},
        occ("AAPL", nxt.isoformat(), "C", 100.0): {"bid": 1.10, "ask": 1.30},
        occ("AAPL", nxt.isoformat(), "C", 102.5): {"bid": 0.42, "ask": 0.48},
        occ("AAPL", nxt.isoformat(), "C", 107.5): {"bid": 0.16, "ask": 0.20},
        occ("SPY", nxt.isoformat(), "C", 105.0): {"bid": 0.30, "ask": 0.34},
        occ("SPY", nxt.isoformat(), "C", 100.0): {"bid": 1.10, "ask": 1.30},
        occ("SPY", nxt.isoformat(), "C", 102.5): {"bid": 0.42, "ask": 0.48},
    }
    exps = {"AAPL": [nxt.isoformat()], "SPY": [THU.isoformat(), nxt.isoformat()], "*": [nxt.isoformat()]}
    d, sent, paper = _desk(tmp_path, bars, quotes, exps=exps)
    d.tick(ct(THU, 8, 55))
    d.tick(ct(THU, 8, 56))
    trades = d.ledger.load()["trades"]
    e = [t for t in trades if t["rule"] == "E" and t["ticker"] == "AAPL"][0]
    assert e["status"] == "open" and not e.get("paper_mode")
    assert e["dte"] == 1 and e["expiry"] == nxt.isoformat()
    assert e["strike"] == 105.0
    assert paper.summary()["trades"] == 0
    txt = [s for s in sent if "AAPL" in s][0]
    assert "V-Reversal" in txt and "1DTE" in txt and "alert only, no order placed" in txt
    assert mi.FAIL_LINE in txt
    # SPY has 0DTE Thursday and the same flush, so it may also alert; still no paper
    assert all(not t.get("paper_mode") for t in trades)


# ---------------------------------------------------------------- Dec 3 universe expansion + stale-alert guard
def test_expansion_adds_alert_only_names_never_paper_rules():
    assert set(mi.EXPANSION) == {"PLTR", "COIN", "MSTR", "SMCI", "HOOD", "SHOP", "ARM", "SOFI", "NFLX", "ORCL", "CRM", "UBER", "INTC"}
    for rk in ("A", "D", "E"):
        assert not mi.RULES[rk]["passed"]
        assert all(x in mi.RULES[rk]["tickers"] for x in mi.EXPANSION)
        assert all(mi.is_added(rk, x) for x in mi.EXPANSION) and mi.EXPANSION_NOTE[rk]
    # C (paper) is still not widened
    assert mi.RULES["C"]["passed"]
    assert not (set(mi.EXPANSION) & set(mi.RULES["C"]["tickers"]))
    # B paper universe is unchanged; G2 is a forward shadow only
    assert mi.RULES["B"]["passed"]
    assert mi.RULES["B"]["base_tickers"] == ("NVDA", "GOOGL", "META", "SPCX", "TSLA")
    assert mi.RULES["B"]["forward_tickers"] == mi.FORWARD_B == mi.EXP_G2
    assert all(mi.is_forward("B", x) and mi.is_added("B", x) for x in mi.FORWARD_B)
    assert not any(mi.is_forward("B", x) or mi.is_added("B", x) for x in mi.RULES["B"]["base_tickers"])
    assert not (set(mi.EXP_G1) & set(mi.RULES["B"]["tickers"]))
    assert not mi.is_added("A", "TSLA") and not mi.is_added("E", "IWM")


def test_added_name_uses_nearest_weekly_and_never_places_paper(tmp_path):
    from odte_scanner.signals.reversal_shadow import occ
    wed = date(2026, 12, 9)
    fri = date(2026, 12, 11)
    bars = {"PLTR": early_low_session(wed), "SPY": early_low_session(wed)}
    k = occ("PLTR", fri.isoformat(), "C", 100.0)
    quotes = {k: {"bid": 1.0, "ask": 1.1}, occ("SPY", wed.isoformat(), "C", 100.0): {"bid": 1.0, "ask": 1.1}}
    exps = {"PLTR": [fri.isoformat(), "2026-12-18"], "SPY": [wed.isoformat(), fri.isoformat()], "*": [fri.isoformat()]}
    d, sent, paper = _desk(tmp_path, bars, quotes, exps=exps)
    d.tick(ct(wed, 9, 20))
    d.tick(ct(wed, 9, 21))
    a = [t for t in d.ledger.load()["trades"] if t["rule"] == "A" and t["ticker"] == "PLTR"][0]
    assert a["status"] == "open" and a["dte"] == 2 and a["expiry"] == fri.isoformat() and not a.get("paper_mode")
    assert paper.summary()["trades"] == 0
    txt = [s for s in sent if "PLTR" in s][0]
    assert "2DTE" in txt and "Added name" in txt and mi.FAIL_LINE in txt and "V-Reversal" in txt
    assert "sure winner" not in txt.lower()


def test_original_names_still_need_same_day_expiry_for_rules_a_to_d(tmp_path):
    bars = {"TSLA": early_low_session(), "SPY": early_low_session()}
    # TSLA only lists Friday: Rule A (0DTE-only for its original names) must not fire on Monday
    d, sent, _ = _desk(tmp_path, bars, {}, exps={"TSLA": [FRI.isoformat()], "SPY": [MON.isoformat()], "*": [FRI.isoformat()]})
    d.tick(ct(MON, 9, 20))
    assert not [t for t in d.ledger.load()["trades"] if t["ticker"] == "TSLA" and t["rule"] == "A"]


def test_stale_signal_is_suppressed_after_restart(tmp_path):
    k = "TSLA261207C00100000"
    bars = {"TSLA": early_low_session(), "SPY": early_low_session()}
    quotes = {k: {"bid": 1.0, "ask": 1.1}, "SPY261207C00100000": {"bid": 1.0, "ask": 1.1}}
    d, sent, paper = _desk(tmp_path, bars, quotes)
    # first tick after a restart at 10:05; the 09:10 signal bar closed 55 minutes ago
    d.tick(ct(MON, 10, 5))
    trades = d.ledger.load()["trades"]
    a = [t for t in trades if t["rule"] == "A" and t["ticker"] == "TSLA"][0]
    assert a["status"] == "stale_suppressed" and a["stale_lag_sec"] > 300
    assert not sent and paper.summary()["trades"] == 0
    d.tick(ct(MON, 10, 6))
    assert len([t for t in d.ledger.load()["trades"] if t["id"] == a["id"]]) == 1  # not re-detected
    assert not sent
    assert d.status()["stale_suppressed"] >= 1


def test_fresh_signal_within_one_bar_still_alerts(tmp_path):
    k = "TSLA261207C00100000"
    bars = {"TSLA": early_low_session(), "SPY": early_low_session()}
    quotes = {k: {"bid": 1.0, "ask": 1.1}, "SPY261207C00100000": {"bid": 1.0, "ask": 1.1}}
    d, sent, _ = _desk(tmp_path, bars, quotes)
    d.tick(ct(MON, 9, 20))  # 09:10 bar closed 09:15; detected 5 min later is NOT stale (limit is more than one bar)
    d.tick(ct(MON, 9, 21))
    a = [t for t in d.ledger.load()["trades"] if t["rule"] == "A" and t["ticker"] == "TSLA"][0]
    assert a["status"] == "open" and any("TSLA" in s for s in sent)


def test_rule_b_forward_g2_alerts_only_never_paper(tmp_path):
    from odte_scanner.signals.reversal_shadow import occ
    k = occ("NFLX", FRI.isoformat(), "P", 100.0)
    bars = {"NFLX": early_high_session(), "NVDA": early_high_session()}
    quotes = {
        k: {"bid": 1.0, "ask": 1.1},
        occ("NVDA", FRI.isoformat(), "P", 100.0): {"bid": 1.0, "ask": 1.1},
    }
    d, sent, paper = _desk(tmp_path, bars, quotes)
    d.tick(ct(FRI, 9, 1))
    d.tick(ct(FRI, 9, 2))
    trades = d.ledger.load()["trades"]
    fwd = [t for t in trades if t["ticker"] == "NFLX" and t["rule"] == "B"][0]
    pap = [t for t in trades if t["ticker"] == "NVDA" and t["rule"] == "B"][0]
    assert fwd["status"] == "open" and not fwd.get("paper_mode") and fwd["forward_test"] is True
    assert pap["status"] == "open" and pap["paper_mode"] == "internal_paper" and not pap.get("forward_test")
    assert paper.summary()["trades"] == 1 and paper.book.load()["trades"][0]["ticker"] == "NVDA"
    txt = [s for s in sent if "NFLX" in s][0]
    assert "High-to-Low · Forward test (alert-only)" in txt
    assert "alert only, no order placed" in txt and mi.FORWARD_LINE in txt
    assert "+25.7%" in txt and "t 1.66" in txt and "did not pass" in txt
    assert "Limit $1.10" in txt and "Limit $2.21" in txt  # entry ask and +100% target
    assert "sure winner" not in txt.lower()
    assert "Webull PAPER" not in txt
    nvda = [s for s in sent if "NVDA" in s and "PAPER order" in s][0]
    assert "High-to-Low · Forward test" not in nvda and "High-to-Low" in nvda
    st = d.status()
    assert st["rules"]["B"]["forward_tickers"] == ["NFLX", "ORCL", "CRM", "UBER", "INTC"]
    assert st["rules"]["B"]["paper_tickers"] == ["NVDA", "GOOGL", "META", "SPCX", "TSLA"]
    assert st["rules"]["B"]["forward_mode"] == "forward shadow, alert only"
    assert st["live_orders"] is False


def test_rule_b_forward_stale_is_still_suppressed(tmp_path):
    from odte_scanner.signals.reversal_shadow import occ
    k = occ("ORCL", FRI.isoformat(), "P", 100.0)
    d, sent, paper = _desk(tmp_path, {"ORCL": early_high_session()}, {k: {"bid": 1.0, "ask": 1.1}})
    # 08:55 signal bar closed 09:00; a 10:05 restart is stale
    d.tick(ct(FRI, 10, 5))
    t = d.ledger.load()["trades"][0]
    assert t["status"] == "stale_suppressed" and t["forward_test"] is True and t["ticker"] == "ORCL"
    assert not sent and paper.summary()["trades"] == 0
