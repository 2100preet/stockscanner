"""ANT (Anthropic) paper-trades on the Diamond lane and is never sent live.

IPO Nov 19 2026, Nasdaq, Friday-only option expiries. The lane uses the
Diamond entry and exit rules without joining the shared 3-name cap, so
existing Sniper and Diamond names keep their seats. Sniper does not trade
ANT. Every live send path still refuses it.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from odte_scanner.alerts.dispatcher import collect_trade_alerts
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
from odte_scanner.signals.diamond import PAPER_ONLY_LANE, UNIVERSE as DIAMOND_UNIVERSE, Bar
from odte_scanner.signals.diamond_board import build_diamond_board
from odte_scanner.signals.lottery_v2 import lottery_v2_universe
from odte_scanner.signals.lunch_credit import SYMBOLS as LUNCH_SYMBOLS
from odte_scanner.signals.power_hour import resolve_power_hour_symbols
from odte_scanner.signals.rip_radar import MEGA_RIP_SYMBOLS
from odte_scanner.signals.sniper import UNIVERSE as SNIPER_UNIVERSE
from odte_scanner.signals.sniper_board import build_sniper_board
from odte_scanner.trading.auto_trader import AutoTrader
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
    """Diamond's list is the Sniper book, plus Sniper LIVE extras. ANT is on neither."""
    assert "ANT" not in DIAMOND_UNIVERSE
    assert "ANT" not in SNIPER_UNIVERSE
    assert tuple(symbol for symbol in SNIPER_UNIVERSE if symbol != "MRNA") == tuple(DIAMOND_UNIVERSE)
    assert "MRNA" in SNIPER_UNIVERSE
    assert "MRNA" not in DIAMOND_UNIVERSE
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


ET = ZoneInfo("America/New_York")
_DAY = "2026-10-27"
# 9:10 CT, inside the Diamond entry window, with the 9:00 bar already closed.
_MORNING = datetime(2026, 10, 27, 14, 10, tzinfo=timezone.utc)


def _bar(day: str, hh: int, mm: int, price: float, *, high=None, low=None) -> Bar:
    ts = datetime.fromisoformat(f"{day}T{hh:02d}:{mm:02d}:00").replace(tzinfo=CT)
    return Bar(
        ts=ts,
        open=price,
        high=price if high is None else high,
        low=price if low is None else low,
        close=price,
        volume=1000.0,
    )


def _trend_day(day: str = _DAY) -> list[Bar]:
    """Opening range stays under 100. The 9:00 CT bar breaks it and holds VWAP."""
    bars = [
        _bar(day, 8, 30, 99.6, high=99.8, low=99.4),
        _bar(day, 8, 35, 99.7, high=99.9, low=99.5),
        _bar(day, 8, 40, 99.7, high=100.0, low=99.5),
        _bar(day, 8, 45, 99.8, high=99.95, low=99.6),
        _bar(day, 8, 50, 99.8, high=99.9, low=99.6),
        _bar(day, 8, 55, 99.85, high=99.95, low=99.7),
        _bar(day, 9, 0, 100.2, high=100.25, low=99.9),
    ]
    price = 100.25
    cursor = datetime.fromisoformat(f"{day}T09:05:00").replace(tzinfo=CT)
    end = datetime.fromisoformat(f"{day}T10:30:00").replace(tzinfo=CT)
    while cursor <= end:
        price += 0.01
        bars.append(Bar(ts=cursor, open=price, high=price + 0.02, low=price - 0.01, close=price, volume=1000))
        cursor += timedelta(minutes=5)
    return bars


def _chains(*symbols: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for symbol in symbols:
        out[symbol] = [{"right": "C", "strike": 100, "expiry": "2026-10-29", "ask": 1.4, "bid": 1.3}]
    return out


def _diamond_board(symbols: list[str], path: Path) -> dict:
    bars = {symbol: _trend_day() for symbol in symbols}
    return build_diamond_board(bars, now=_MORNING, store_path=path, chains=_chains(*symbols))


def _capped(board: dict) -> list[str]:
    return [row["symbol"] for row in board["signals"] if not row.get("paper_only_lane")]


def test_ant_diamond_lane_does_not_take_a_shared_seat(tmp_path):
    assert PAPER_ONLY_LANE == ("ANT", "SOXL")
    assert "ANT" not in DIAMOND_UNIVERSE
    without = _diamond_board(["SPY", "QQQ", "NVDA"], tmp_path / "without.json")
    with_ant = _diamond_board(["SPY", "QQQ", "NVDA", "ANT"], tmp_path / "with.json")
    assert _capped(without) == _capped(with_ant) == ["SPY", "QQQ", "NVDA"]
    assert [row["symbol"] for row in without["qualified"]] == [row["symbol"] for row in with_ant["qualified"]]
    lane = [row for row in with_ant["signals"] if row.get("paper_only_lane")]
    assert [row["symbol"] for row in lane] == ["ANT"]
    assert lane[0]["send_order"] is True
    assert lane[0]["diamond"] is True and lane[0]["webull"] is True
    assert lane[0]["action"] == "DIAMOND"
    assert "ANT" not in {row["symbol"] for row in with_ant["qualified"]}
    saved = json.loads((tmp_path / "with.json").read_text())
    bare = json.loads((tmp_path / "without.json").read_text())
    assert saved.get("symbols") == bare.get("symbols")
    assert "ANT" not in (saved.get("symbols") or [])


def test_ant_does_not_fill_an_open_diamond_seat(tmp_path):
    """Two shared names leave a seat. ANT must not sit in it."""
    board = _diamond_board(["SPY", "QQQ", "ANT"], tmp_path / "open-seat.json")
    assert _capped(board) == ["SPY", "QQQ"]
    lane = [row for row in board["signals"] if row["symbol"] == "ANT"]
    assert len(lane) == 1 and lane[0]["paper_only_lane"] is True and lane[0]["send_order"] is True
    saved = json.loads((tmp_path / "open-seat.json").read_text())
    assert saved.get("symbols") == ["SPY", "QQQ"]


def test_sniper_does_not_trade_the_paper_lane(tmp_path):
    bars = {"SPY": _trend_day(), "QQQ": _trend_day(), "ANT": _trend_day()}
    with_ant = build_sniper_board(bars, now=_MORNING, store_path=tmp_path / "sniper-ant.json", chains=_chains("SPY", "QQQ", "ANT"))
    bare = build_sniper_board(
        {"SPY": _trend_day(), "QQQ": _trend_day()},
        now=_MORNING,
        store_path=tmp_path / "sniper-bare.json",
        chains=_chains("SPY", "QQQ"),
    )
    assert [row["symbol"] for row in with_ant["signals"]] == [row["symbol"] for row in bare["signals"]]
    assert all(row["symbol"] != "ANT" for row in with_ant["signals"])


def test_diamond_alert_cap_still_keeps_the_first_three_names():
    def row(symbol: str, *, lane: bool = False) -> dict:
        return {
            "symbol": symbol,
            "send": True,
            "action": "DIAMOND",
            "diamond": True,
            "paper_only_lane": lane,
            "right": "C",
            "strike": 100,
            "expiry": "2026-10-29",
            "dte": 2,
            "ask": 1.4,
            "bid": 1.2,
            "spot": 100.2,
            "contract": f"{symbol}261029C00100000",
        }

    capped = collect_trade_alerts(
        {"diamond": {"signals": [row("SPY"), row("QQQ"), row("IWM"), row("NVDA")]}}
    )
    assert [item["symbol"] for item in capped] == ["SPY", "QQQ", "IWM"]
    both = collect_trade_alerts(
        {"diamond": {"signals": [row("SPY"), row("QQQ"), row("IWM"), row("ANT", lane=True)]}}
    )
    assert [item["symbol"] for item in both] == ["SPY", "QQQ", "IWM", "ANT"]


def _diamond_card(symbol: str, *, lane: bool = False) -> dict:
    return {
        "symbol": symbol,
        "send_order": True,
        "diamond": True,
        "paper_only_lane": lane,
        "action": "DIAMOND",
        "desk": "Diamond",
        "right": "C",
        "strike": 100,
        "expiry": "2026-10-29",
        "dte": 2,
        "ask": 1.4,
        "bid": 1.2,
        "spot": 100.2,
        "contract": f"{symbol}261029C00100000",
        "webull": True,
        "detail": "Diamond test",
        "exit_plan": "EXIT plan (diamond) · flat 10:30 AM CT",
    }


def test_three_diamond_names_and_ant_all_get_paper_orders(tmp_path):
    broker = WebullBroker(
        enabled=True,
        dry_run=True,
        ledger_path=tmp_path / "wb.json",
        account_id="paper-acct",
        submit_interval_sec=0,
    )
    trader = AutoTrader(broker, golden_only=True, max_orders_per_sync=6)
    now = datetime(2026, 10, 27, 15, 0, tzinfo=ET)
    cards = [_diamond_card("SPY"), _diamond_card("QQQ"), _diamond_card("NVDA"), _diamond_card("ANT", lane=True)]
    out = trader.sync(diamond={"signals": cards}, now=now)
    buys = [row for row in out["submitted"] if row["action"] == "BUY"]
    assert [row["symbol"] for row in buys] == ["SPY", "QQQ", "NVDA", "ANT"]
    assert all(row["desk"] == "diamond" for row in buys)
    assert buys[-1]["meta"]["golden_kind"] == "diamond"
    assert "10:30" in buys[-1]["meta"]["exit_plan"]


def test_full_diamond_cap_still_leaves_ant_a_later_paper_order(tmp_path):
    """A sync budget of 3 fills the shared names first. ANT goes on the next pass."""
    broker = WebullBroker(
        enabled=True,
        dry_run=True,
        ledger_path=tmp_path / "wb.json",
        account_id="paper-acct",
        submit_interval_sec=0,
    )
    trader = AutoTrader(broker, golden_only=True, max_orders_per_sync=3)
    now = datetime(2026, 10, 27, 15, 0, tzinfo=ET)
    cards = [_diamond_card("SPY"), _diamond_card("QQQ"), _diamond_card("NVDA"), _diamond_card("ANT", lane=True)]
    first = trader.sync(diamond={"signals": cards}, now=now)
    first_buys = [row for row in first["submitted"] if row["action"] == "BUY"]
    assert [row["symbol"] for row in first_buys] == ["SPY", "QQQ", "NVDA"]
    second = trader.sync(diamond={"signals": cards}, now=now)
    second_buys = [row for row in second["submitted"] if row["action"] == "BUY"]
    assert [row["symbol"] for row in second_buys] == ["ANT"]
    kept = {
        order.symbol
        for order in broker.orders
        if order.action == "BUY" and order.status == "dry_run"
    }
    assert kept == {"SPY", "QQQ", "NVDA", "ANT"}


def test_ant_diamond_signal_is_submitted_on_sandbox_and_not_mirrored(tmp_path, monkeypatch):
    calls: list = []
    broker = WebullBroker(
        enabled=True,
        dry_run=False,
        account_id="paper-acct",
        app_key="paper-key",
        app_secret="paper-secret",
        ledger_path=tmp_path / "wb.json",
        submit_interval_sec=0,
    )
    broker._trade_api = lambda: _stub_trade_api(calls)
    trader = AutoTrader(broker, golden_only=True, max_orders_per_sync=3)
    now = datetime(2026, 10, 27, 15, 0, tzinfo=ET)
    out = trader.sync(diamond={"signals": [_diamond_card("ANT", lane=True)]}, now=now)
    buys = [row for row in out["submitted"] if row["action"] == "BUY"]
    assert [row["symbol"] for row in buys] == ["ANT"]
    ant = next(order for order in broker.orders if order.symbol == "ANT" and order.action == "BUY")
    assert ant.status == "submitted"
    assert ant.desk == "diamond"
    assert ant.meta.get("host") == SANDBOX_TRADE_HOST
    assert ant.meta.get("sandbox") is True
    assert ant.meta.get("golden_kind") == "diamond"
    assert calls and calls[-1][0] == "option" and calls[-1][1] == "paper-acct"

    live = _armed_live(tmp_path, monkeypatch)
    mirrored = mirror_paper_entry(
        ant,
        now=WINDOW_NOW,
        environ=__import__("os").environ,
        broker=live,
        state_path=tmp_path / "day.json",
        send_alerts=False,
    )
    assert mirrored["ok"] is False
    assert mirrored["reason"] == ANT_LIVE_REFUSAL
    staged = live.stage(
        desk="diamond",
        action="BUY",
        symbol="ANT",
        right="C",
        contract=ant.contract,
        expiry=ant.expiry,
        strike=ant.strike,
        quantity=1,
        limit_price=ant.limit_price,
        meta={"golden_kind": "diamond"},
    )
    assert staged.status == "skipped"
    assert staged.error == ANT_LIVE_REFUSAL
    assert live.submit(staged).status == "skipped"
    assert all(order.status != "submitted" for order in live.orders)


SOXL_LIVE_REFUSAL = "SOXL is paper-only and is never a Webull LIVE order"


def test_soxl_is_on_the_same_paper_boards_as_ant():
    cfg = _cfg()
    assert "SOXL" in resolve_universe(cfg)
    assert "SOXL" in cfg["tickers"]
    assert "SOXL" in (cfg.get("expiry_calendars") or {}).get("friday_weeklies")
    assert "SOXL" in FOCUS_DEFAULT
    assert "SOXL" in liquid_universe()
    assert market_cap_tier("SOXL") == "etf"
    assert expiry_tags("SOXL", cfg) == ["Fri-weekly"]
    assert has_weekday_expiry("SOXL", 4, cfg) is True
    for weekday in (0, 1, 2, 3):
        assert has_weekday_expiry("SOXL", weekday, cfg) is False
    assert "SOXL" in mon_wed_priority_symbols(cfg, weekday=4)
    assert "SOXL" not in mon_wed_priority_symbols(cfg, weekday=1)
    assert "SOXL" in resolve_odte_1k_symbols(config=cfg)
    assert "SOXL" in resolve_power_hour_symbols(config=cfg)
    assert "SOXL" in MEGA_RIP_SYMBOLS
    assert "SOXL" in lottery_v2_universe()
    assert "SOXL" in PAPER_ONLY_LANE
    assert "SOXL" not in DIAMOND_UNIVERSE
    assert "SOXL" not in SNIPER_UNIVERSE
    assert in_sp100("SOXL") is False
    assert "SOXL" not in AFTERNOON_SYMBOLS
    assert "SOXL" not in LUNCH_SYMBOLS


def test_soxl_does_not_take_a_diamond_seat(tmp_path):
    without = _diamond_board(["SPY", "QQQ", "NVDA"], tmp_path / "without.json")
    with_soxl = _diamond_board(["SPY", "QQQ", "NVDA", "SOXL"], tmp_path / "soxl.json")
    both = _diamond_board(["SPY", "QQQ", "NVDA", "ANT", "SOXL"], tmp_path / "both.json")
    assert _capped(without) == _capped(with_soxl) == _capped(both) == ["SPY", "QQQ", "NVDA"]
    assert [row["symbol"] for row in with_soxl["signals"] if row.get("paper_only_lane")] == ["SOXL"]
    assert [row["symbol"] for row in both["signals"] if row.get("paper_only_lane")] == ["ANT", "SOXL"]
    for board in (with_soxl, both):
        lane = [row for row in board["signals"] if row.get("paper_only_lane")]
        assert all(row["send_order"] and row["diamond"] and row["webull"] for row in lane)
        assert "SOXL" not in {row["symbol"] for row in board["qualified"]}
    open_seat = _diamond_board(["SPY", "QQQ", "SOXL"], tmp_path / "open.json")
    assert _capped(open_seat) == ["SPY", "QQQ"]
    saved = json.loads((tmp_path / "both.json").read_text())
    bare = json.loads((tmp_path / "without.json").read_text())
    assert saved.get("symbols") == bare.get("symbols")
    assert "SOXL" not in (saved.get("symbols") or [])
    assert "ANT" not in (saved.get("symbols") or [])


def test_sniper_does_not_trade_soxl(tmp_path):
    bars = {"SPY": _trend_day(), "QQQ": _trend_day(), "SOXL": _trend_day()}
    with_soxl = build_sniper_board(
        bars, now=_MORNING, store_path=tmp_path / "sniper-soxl.json", chains=_chains("SPY", "QQQ", "SOXL")
    )
    bare = build_sniper_board(
        {"SPY": _trend_day(), "QQQ": _trend_day()},
        now=_MORNING,
        store_path=tmp_path / "sniper-bare-soxl.json",
        chains=_chains("SPY", "QQQ"),
    )
    assert [row["symbol"] for row in with_soxl["signals"]] == [row["symbol"] for row in bare["signals"]]
    assert all(row["symbol"] != "SOXL" for row in with_soxl["signals"])


def test_soxl_alert_does_not_take_a_diamond_alert_seat():
    def row(symbol: str, *, lane: bool = False) -> dict:
        return {
            "symbol": symbol,
            "send": True,
            "action": "DIAMOND",
            "diamond": True,
            "paper_only_lane": lane,
            "right": "C",
            "strike": 30,
            "expiry": "2026-12-18",
            "dte": 2,
            "ask": 1.4,
            "bid": 1.2,
            "spot": 32.0,
            "contract": f"{symbol}261218C00030000",
        }

    both = collect_trade_alerts(
        {"diamond": {"signals": [row("SPY"), row("QQQ"), row("IWM"), row("SOXL", lane=True)]}}
    )
    assert [item["symbol"] for item in both] == ["SPY", "QQQ", "IWM", "SOXL"]


def test_three_diamond_names_and_soxl_all_get_paper_orders(tmp_path):
    broker = WebullBroker(
        enabled=True,
        dry_run=True,
        ledger_path=tmp_path / "wb.json",
        account_id="paper-acct",
        submit_interval_sec=0,
    )
    trader = AutoTrader(broker, golden_only=True, max_orders_per_sync=6)
    now = datetime(2026, 10, 27, 15, 0, tzinfo=ET)
    cards = [
        _diamond_card("SPY"),
        _diamond_card("QQQ"),
        _diamond_card("NVDA"),
        _diamond_card("SOXL", lane=True),
    ]
    out = trader.sync(diamond={"signals": cards}, now=now)
    buys = [row for row in out["submitted"] if row["action"] == "BUY"]
    assert [row["symbol"] for row in buys] == ["SPY", "QQQ", "NVDA", "SOXL"]
    assert all(row["desk"] == "diamond" for row in buys)
    assert buys[-1]["meta"]["golden_kind"] == "diamond"


def test_soxl_diamond_signal_is_submitted_on_sandbox_and_not_mirrored(tmp_path, monkeypatch):
    calls: list = []
    broker = WebullBroker(
        enabled=True,
        dry_run=False,
        account_id="paper-acct",
        app_key="paper-key",
        app_secret="paper-secret",
        ledger_path=tmp_path / "soxl.json",
        submit_interval_sec=0,
    )
    broker._trade_api = lambda: _stub_trade_api(calls)
    trader = AutoTrader(broker, golden_only=True, max_orders_per_sync=3)
    now = datetime(2026, 10, 27, 15, 0, tzinfo=ET)
    out = trader.sync(diamond={"signals": [_diamond_card("SOXL", lane=True)]}, now=now)
    buys = [row for row in out["submitted"] if row["action"] == "BUY"]
    assert [row["symbol"] for row in buys] == ["SOXL"]
    soxl = next(order for order in broker.orders if order.symbol == "SOXL" and order.action == "BUY")
    assert soxl.status == "submitted"
    assert soxl.desk == "diamond"
    assert soxl.meta.get("host") == SANDBOX_TRADE_HOST
    assert soxl.meta.get("sandbox") is True
    assert calls and calls[-1][0] == "option" and calls[-1][1] == "paper-acct"

    live = _armed_live(tmp_path, monkeypatch)
    mirrored = mirror_paper_entry(
        soxl,
        now=WINDOW_NOW,
        environ=__import__("os").environ,
        broker=live,
        state_path=tmp_path / "day.json",
        send_alerts=False,
    )
    assert mirrored["ok"] is False
    assert mirrored["reason"] == SOXL_LIVE_REFUSAL
    staged = live.stage(
        desk="diamond",
        action="BUY",
        symbol="SOXL",
        right="C",
        contract=soxl.contract,
        expiry=soxl.expiry,
        strike=soxl.strike,
        quantity=1,
        limit_price=soxl.limit_price,
        meta={"golden_kind": "diamond"},
    )
    assert staged.status == "skipped"
    assert staged.error == SOXL_LIVE_REFUSAL
    assert live.submit(staged).status == "skipped"
    assert all(order.status != "submitted" for order in live.orders)

    assert ant_live_send_refusal("SOXL", host=PRODUCTION_TRADE_HOST, account_id="internal-id") == SOXL_LIVE_REFUSAL
    assert (
        ant_live_send_refusal("SOXL", host=SANDBOX_TRADE_HOST, account_id=LIVE_ACCOUNT_NUMBER)
        == SOXL_LIVE_REFUSAL
    )
    assert ant_live_send_refusal("SOXL", host=SANDBOX_TRADE_HOST, account_id="paper-acct") is None
    paper = WebullBroker(
        enabled=True,
        dry_run=False,
        account_id=LIVE_ACCOUNT_NUMBER,
        app_key="paper-key",
        app_secret="paper-secret",
        ledger_path=tmp_path / "live-soxl.json",
    )
    leaked: list = []
    paper._trade_api = lambda: _stub_trade_api(leaked)
    intent = _option_intent(symbol="SOXL", contract="SOXL261218C00030000")
    with pytest.raises(RuntimeError, match="SOXL is paper-only"):
        paper._post_option(intent)
    assert leaked == []
