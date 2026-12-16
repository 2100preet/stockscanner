"""ANT (Anthropic) is on the paper boards and never a live Webull order.

IPO Nov 19 2026, Nasdaq, Friday-only option expiries. Paper desks that
already take a single-stock ticker from the focus list see it. Sniper and
Diamond keep their own universe, and every live send path refuses ANT.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from odte_scanner.calendars import (
    expiry_tags,
    has_weekday_expiry,
    mon_wed_priority_symbols,
    resolve_universe,
)
from odte_scanner.challenge.odte_1k import resolve_odte_1k_symbols
from odte_scanner.config import load_config
from odte_scanner.data.universe import FOCUS_DEFAULT, liquid_universe, market_cap_tier
from odte_scanner.desks.sp100 import in_oversold_universe, in_sp100
from odte_scanner.signals.afternoon_puts import SYMBOLS as AFTERNOON_SYMBOLS
from odte_scanner.signals.diamond import UNIVERSE as DIAMOND_UNIVERSE
from odte_scanner.signals.lottery_v2 import lottery_v2_universe
from odte_scanner.signals.lunch_credit import SYMBOLS as LUNCH_SYMBOLS
from odte_scanner.signals.power_hour import resolve_power_hour_symbols
from odte_scanner.signals.rip_radar import MEGA_RIP_SYMBOLS
from odte_scanner.signals.sniper import UNIVERSE as SNIPER_UNIVERSE
from odte_scanner.trading.sniper_live import (
    ACCOUNT_ENV,
    ANT_LIVE_REFUSAL,
    ENABLED_ENV,
    KEY_ENV,
    SECRET_ENV,
    SniperLiveBroker,
    build_sniper_live_broker,
    mirror_paper_entry,
    reset_singletons,
)
from odte_scanner.trading.webull import (
    LIVE_ACCOUNT_NUMBER,
    PRODUCTION_TRADE_HOST,
    SANDBOX_TRADE_HOST,
    WebullBroker,
    WebullOrderIntent,
    ant_live_send_refusal,
)

CT = ZoneInfo("America/Chicago")
WINDOW_NOW = datetime(2026, 11, 18, 9, 0, tzinfo=CT)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    reset_singletons()
    monkeypatch.delenv(ENABLED_ENV, raising=False)
    monkeypatch.delenv(KEY_ENV, raising=False)
    monkeypatch.delenv(SECRET_ENV, raising=False)
    monkeypatch.delenv(ACCOUNT_ENV, raising=False)
    yield
    reset_singletons()


def _cfg():
    return load_config()


def test_ant_is_on_the_paper_focus_lists():
    cfg = _cfg()
    tickers = resolve_universe(cfg)
    assert "ANT" in tickers
    assert "ANT" in cfg["tickers"]
    assert "ANT" in (cfg.get("expiry_calendars") or {}).get("friday_weeklies")
    assert "ANT" in FOCUS_DEFAULT
    assert "ANT" in liquid_universe()
    assert market_cap_tier("ANT") == "mega_large"
    # Friday-only weeklies. Mon–Thu do not list an expiry for ANT.
    assert expiry_tags("ANT", cfg) == ["Fri-weekly"]
    assert has_weekday_expiry("ANT", 4, cfg) is True
    for weekday in (0, 1, 2, 3):
        assert has_weekday_expiry("ANT", weekday, cfg) is False
    assert "ANT" in mon_wed_priority_symbols(cfg, weekday=4)
    assert "ANT" not in mon_wed_priority_symbols(cfg, weekday=1)
    # Other names keep the calendars they already had.
    assert has_weekday_expiry("NFLX", 1, cfg) is False
    assert has_weekday_expiry("SPY", 1, cfg) is True
    assert "Fri-weekly" in expiry_tags("NFLX", cfg)


def test_ant_is_on_focus_fed_paper_boards_and_rip():
    cfg = _cfg()
    assert "ANT" in resolve_odte_1k_symbols(config=cfg)
    assert "ANT" in resolve_power_hour_symbols(config=cfg)
    assert "ANT" in MEGA_RIP_SYMBOLS
    assert "ANT" in lottery_v2_universe()
    # A focus-fed lottery v2 pass still includes it, and does not drop QQQ.
    names = lottery_v2_universe(resolve_universe(cfg))
    assert "ANT" in names and "QQQ" in names


def test_ant_stays_out_of_fixed_strategy_universes():
    """Sniper/Diamond share one list. Index desks and S&P 100 stay as they are."""
    assert "ANT" not in DIAMOND_UNIVERSE
    assert "ANT" not in SNIPER_UNIVERSE
    assert DIAMOND_UNIVERSE is SNIPER_UNIVERSE or tuple(DIAMOND_UNIVERSE) == tuple(SNIPER_UNIVERSE)
    assert "QQQ" in SNIPER_UNIVERSE and "SPX" in SNIPER_UNIVERSE
    assert in_sp100("ANT") is False
    assert in_oversold_universe("ANT") is False
    assert in_sp100("AAPL") is True
    assert "ANT" not in AFTERNOON_SYMBOLS
    assert "ANT" not in LUNCH_SYMBOLS


def _paper_buy(*, desk="sniper", symbol="ANT", contract="ANT261218C00150000", oid="paper-ant") -> WebullOrderIntent:
    return WebullOrderIntent(
        id=oid,
        desk=desk,
        action="BUY",
        symbol=symbol,
        right="C",
        contract=contract,
        expiry="2026-12-18",
        strike=150.0,
        quantity=2,
        limit_price=1.50,
        status="submitted",
        reason="test",
        created_at="2026-11-18T15:00:00+00:00",
        updated_at="2026-11-18T15:00:00+00:00",
        meta={"golden_kind": "sniper" if desk == "sniper" else desk},
    )


def _armed_live(tmp_path: Path, monkeypatch) -> SniperLiveBroker:
    monkeypatch.setenv(ENABLED_ENV, "1")
    monkeypatch.setenv(KEY_ENV, "live-key")
    monkeypatch.setenv(SECRET_ENV, "live-secret")
    monkeypatch.setenv(ACCOUNT_ENV, "LIVE-ACCT")
    broker = build_sniper_live_broker(
        environ=__import__("os").environ,
        ledger_path=tmp_path / "sniper_live_orders.json",
        enabled=True,
        dry_run=False,
    )
    broker._session_now = WINDOW_NOW

    def _boom(intent):
        raise AssertionError(f"live HTTP was called for {intent.symbol}")

    broker._place_via_openapi = _boom
    return broker


def test_ant_paper_sniper_buy_is_not_mirrored(tmp_path, monkeypatch):
    broker = _armed_live(tmp_path, monkeypatch)
    out = mirror_paper_entry(
        _paper_buy(),
        now=WINDOW_NOW,
        environ=__import__("os").environ,
        broker=broker,
        state_path=tmp_path / "day.json",
        send_alerts=False,
    )
    assert out["ok"] is False
    assert out["reason"] == ANT_LIVE_REFUSAL
    assert all(o.status != "submitted" for o in broker.orders)


@pytest.mark.parametrize(
    "desk",
    ["lottery", "odte", "weekly", "swing", "challenge", "rip", "kotegawa", "million", "sure_winner", "diamond"],
)
def test_ant_paper_buy_from_any_desk_is_not_mirrored(tmp_path, monkeypatch, desk):
    broker = _armed_live(tmp_path, monkeypatch)
    out = mirror_paper_entry(
        _paper_buy(desk=desk, oid=f"paper-{desk}"),
        now=WINDOW_NOW,
        environ=__import__("os").environ,
        broker=broker,
        state_path=tmp_path / "day.json",
        send_alerts=False,
    )
    assert out["ok"] is False
    assert "ANT" in out["reason"]
    assert broker.orders == [] or all(o.status != "submitted" for o in broker.orders)


def test_live_stage_and_submit_refuse_ant_for_every_desk(tmp_path, monkeypatch):
    broker = _armed_live(tmp_path, monkeypatch)
    for desk in ("sniper", "lottery", "challenge", "kotegawa", "diamond"):
        staged = broker.stage(
            desk=desk,
            action="BUY",
            symbol="ANT",
            right="C",
            contract="ANT261218C00150000",
            expiry="2026-12-18",
            strike=150.0,
            quantity=5,
            limit_price=1.50,
            meta={"golden_kind": desk},
        )
        assert staged.status == "skipped"
        assert staged.error == ANT_LIVE_REFUSAL
        submitted = broker.submit(staged)
        assert submitted.status == "skipped"
        assert submitted.error == ANT_LIVE_REFUSAL
    # A contract whose OCC root is ANT is refused even if the symbol field is wrong.
    disguised = broker.stage(
        desk="sniper",
        action="BUY",
        symbol="QQQ",
        right="C",
        contract="ANT261218C00150000",
        expiry="2026-12-18",
        strike=150.0,
        quantity=1,
        limit_price=1.50,
        meta={"golden_kind": "sniper"},
    )
    assert disguised.status == "skipped"
    assert disguised.error == ANT_LIVE_REFUSAL
    sell = broker.stage(
        desk="sniper",
        action="SELL",
        symbol="ANT",
        right="C",
        contract="ANT261218C00150000",
        expiry="2026-12-18",
        strike=150.0,
        quantity=1,
        limit_price=1.20,
        meta={"golden_kind": "sniper"},
    )
    assert sell.status == "skipped"
    assert broker.submit(sell).status == "skipped"
    assert all(o.status != "submitted" for o in broker.orders)


def _option_intent(symbol="ANT", contract="ANT261218C00150000") -> WebullOrderIntent:
    return WebullOrderIntent(
        id="wb-ant-1",
        desk="lottery",
        action="BUY",
        symbol=symbol,
        right="C",
        contract=contract,
        expiry="2026-12-18",
        strike=150.0,
        quantity=1,
        limit_price=1.50,
        status="staged",
        created_at="2026-12-18T15:00:00+00:00",
        updated_at="2026-12-18T15:00:00+00:00",
        meta={},
    )


def _stub_trade_api(calls: list):
    class _Api:
        def place_option(self, account_id, orders):
            calls.append(("option", account_id, orders))
            return {"order_id": "PAPER-1"}

        def place_order(self, account_id, orders):
            calls.append(("equity", account_id, orders))
            return {"order_id": "PAPER-EQ"}

    return _Api()


def test_live_http_refuses_ant_before_the_order_is_posted(tmp_path, monkeypatch):
    broker = _armed_live(tmp_path, monkeypatch)
    calls: list = []
    broker._trade_api = lambda: _stub_trade_api(calls)
    with pytest.raises(RuntimeError, match="ANT is paper-only"):
        broker._post_option(_option_intent())
    equity = _option_intent()
    equity.meta = {"instrument": "EQUITY"}
    equity.contract = None
    with pytest.raises(RuntimeError, match="ANT is paper-only"):
        broker._post_equity(equity)
    assert calls == []
    # The live account number is refused even on the sandbox host.
    assert (
        ant_live_send_refusal("ANT", host=SANDBOX_TRADE_HOST, account_id=LIVE_ACCOUNT_NUMBER)
        == ANT_LIVE_REFUSAL
    )
    assert ant_live_send_refusal("ANT", host=PRODUCTION_TRADE_HOST, account_id="internal-id") == ANT_LIVE_REFUSAL
    # A normal paper account on the sandbox host is not this refusal.
    assert ant_live_send_refusal("ANT", host=SANDBOX_TRADE_HOST, account_id="paper-acct") is None
    assert ant_live_send_refusal("QQQ", host=PRODUCTION_TRADE_HOST, account_id=LIVE_ACCOUNT_NUMBER) is None


def test_paper_broker_can_send_ant_and_refuses_the_live_account(tmp_path):
    calls: list = []
    paper = WebullBroker(
        enabled=True,
        dry_run=False,
        sandbox=True,
        paper=True,
        account_id="paper-acct",
        app_key="paper-key",
        app_secret="paper-secret",
        ledger_path=tmp_path / "paper.json",
    )
    paper._trade_api = lambda: _stub_trade_api(calls)
    sent = paper._post_option(_option_intent())
    assert sent == "PAPER-1"
    assert calls and calls[0][0] == "option"
    assert calls[0][1] == "paper-acct"
    assert paper._api_host() == SANDBOX_TRADE_HOST

    live_id = WebullBroker(
        enabled=True,
        dry_run=False,
        account_id=LIVE_ACCOUNT_NUMBER,
        app_key="paper-key",
        app_secret="paper-secret",
        ledger_path=tmp_path / "live-id.json",
    )
    leaked: list = []
    live_id._trade_api = lambda: _stub_trade_api(leaked)
    with pytest.raises(RuntimeError, match="ANT is paper-only"):
        live_id._post_option(_option_intent())
    assert leaked == []

    preview = WebullBroker(enabled=False, dry_run=True, ledger_path=tmp_path / "preview.json")
    staged = preview.stage(
        desk="lottery",
        action="BUY",
        symbol="ANT",
        right="C",
        contract="ANT261218C00150000",
        expiry="2026-12-18",
        strike=150.0,
        quantity=1,
        limit_price=1.50,
    )
    done = preview.submit(staged)
    assert done.status == "dry_run"
    assert done.symbol == "ANT"
    assert "paper-only" not in (done.error or "")
