"""Dec 11 demotion: alerts-only desks send the signal, place no paper order."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from odte_scanner.desks.million import run_million
from odte_scanner.trading import auto_trader as at
from odte_scanner.trading.alerts_only import alerts_only_desks, is_alerts_only
from odte_scanner.trading.auto_trader import AutoTrader, paper_risk_kwargs
from odte_scanner.trading.webull import WebullBroker
from tests.test_isolated_webull import CHAIN, CT, LIVE, ROUTE_ENV, TAPE, _mil_section

GOLD = {
    "symbol": "DOCU", "right": "C", "sure_winner": True, "confidence_tier": "HIGH",
    "ask": 1.1, "bid": 1.0, "contract": "DOCU261016C00076000", "expiry": "2026-10-16", "strike": 76,
}
CHAL = {
    "symbol": "JPM", "right": "C", "action": "ENTRY", "ask": 0.5, "bid": 0.48,
    "contract": "JPM261016C00345000", "expiry": "2026-10-16", "strike": 345,
}


def _broker(tmp_path: Path) -> WebullBroker:
    return WebullBroker(enabled=True, dry_run=True, ledger_path=tmp_path / "wb.json",
                        account_id="margin-1", account_id_2="cash-2", submit_interval_sec=0)


def test_config_ships_the_demoted_desks_and_keeps_the_others_on_paper(monkeypatch):
    from odte_scanner.config import load_config

    monkeypatch.delenv("ALERTS_ONLY_DESKS", raising=False)
    names = alerts_only_desks(load_config()["live_trading"])
    assert names == {"sure_winner", "golden_flow", "challenge", "million", "mwf_intraday"}
    for kept in ("sniper", "diamond", "afternoon_puts", "lunch_credit"):
        assert kept not in names
    assert paper_risk_kwargs(load_config()["live_trading"])["alerts_only_desks"] == sorted(names)


def test_env_overrides_config_and_none_turns_it_off(monkeypatch):
    lt = {"alerts_only_desks": ["challenge"]}
    monkeypatch.delenv("ALERTS_ONLY_DESKS", raising=False)
    assert is_alerts_only("challenge", lt)
    monkeypatch.setenv("ALERTS_ONLY_DESKS", "none")
    assert not is_alerts_only("challenge", lt)
    monkeypatch.setenv("ALERTS_ONLY_DESKS", "Gold Setup, million")
    assert alerts_only_desks(lt) == {"sure_winner", "million"}


def test_gold_and_challenge_place_no_order_but_other_desks_still_do(tmp_path: Path):
    both = AutoTrader(_broker(tmp_path), golden_only=True, second_desk="challenge", challenge_paper=True,
                      alerts_only_desks={"sure_winner", "challenge"})
    out = both.sync(sure_winners={"winners": [dict(GOLD)]}, challenge={"entry": [dict(CHAL)], "exit": [], "tickets": []})
    assert out["submitted_n"] == 0 and out["skipped_n"] == 0
    assert any("alerts-only" in row["reason"] for row in out["filtered"])
    # control: the same signals still trade when the desk is not demoted
    other = tmp_path / "control"
    other.mkdir()
    on = AutoTrader(_broker(other), golden_only=True, second_desk="challenge", challenge_paper=True)
    out = on.sync(sure_winners={"winners": [dict(GOLD)]}, challenge={"entry": [dict(CHAL)], "exit": [], "tickets": []})
    assert {r["symbol"] for r in out["submitted"]} == {"DOCU", "JPM"}


def test_gold_setup_alert_says_no_paper_order(monkeypatch):
    from odte_scanner.alerts.dispatcher import _paper_skipped_line

    monkeypatch.delenv("ALERTS_ONLY_DESKS", raising=False)
    line = _paper_skipped_line(dict(GOLD), "Gold Setup")
    assert line and "alerts only" in line
    monkeypatch.setenv("ALERTS_ONLY_DESKS", "none")
    assert "alerts only" not in (_paper_skipped_line(dict(GOLD), "Gold Setup") or "")


def test_sniper_live_trader_does_not_read_alerts_only(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ALERTS_ONLY_DESKS", "sniper,diamond,afternoon_puts,sure_winner")
    trader = AutoTrader(_broker(tmp_path), golden_only=True)  # the Sniper LIVE constructor passes no alerts_only_desks
    assert trader.alerts_only_desks == frozenset()


def test_gold_limit_fails_closed_but_other_desks_keep_old_behavior(tmp_path: Path, monkeypatch):
    from odte_scanner.trading import risk_controls as rc

    def boom(*_a, **_k):
        raise RuntimeError("tally broke")

    monkeypatch.setattr(rc, "daily_tally", boom)
    trader = AutoTrader(_broker(tmp_path), golden_only=True)
    block = trader._entry_limit("sure_winner", dict(GOLD))
    assert block and block["scope"] == "gold" and "fail closed" in block["reason"]
    assert trader._entry_limit("diamond", {}) is None
    assert trader._entry_limit("afternoon_puts", {}) is None


def test_million_alerts_only_sends_alert_and_places_no_order(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("WEBULL_PAPER_SUBMIT", "1")
    path = tmp_path / "million.json"
    placed: list = []
    monkeypatch.setattr(WebullBroker, "submit", lambda self, intent: placed.append(intent) or intent)
    lt = {**LIVE, "alerts_only_desks": ["million"]}
    view = run_million(_mil_section(path), chains=CHAIN, intraday=TAPE, now=datetime(2026, 11, 16, 9, 40, tzinfo=CT),
                       path=path, live_trading=lt, environ=ROUTE_ENV)
    book = json.loads(path.read_text())
    assert placed == []
    assert book["trades"] == [] and float(book["cash"]) == 1000.0
    assert book["alerts_only"] is True
    msgs = [a["message"] for a in view.get("cycle_alerts") or []]
    assert msgs and all("[MILLION]" in m and "ALERT ONLY" in m for m in msgs)
    assert book["log_only"], "the hypothetical ticket is still tracked"


def test_mwf_paper_is_off_when_demoted(monkeypatch):
    from odte_scanner.signals import mwf_intraday as mw

    monkeypatch.delenv("MWF_INTRADAY_PAPER_OFF", raising=False)
    monkeypatch.setenv("ALERTS_ONLY_DESKS", "mwf_intraday")
    assert mw.paper_off() is True
    monkeypatch.setenv("ALERTS_ONLY_DESKS", "none")
    assert mw.paper_off() is False
