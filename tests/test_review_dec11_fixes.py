"""Regression tests for the Dec 11 code-review fixes (draft, not merged)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from odte_scanner.edge import round_trips
from odte_scanner.trading import auto_trader as at
from odte_scanner.trading.sniper_live import _entry_count


def test_rejected_live_entries_do_not_use_daily_slots():
    state = {
        "entries": [
            {"slot": "a", "status": "rejected"},
            {"slot": "b", "status": "skipped"},
            {"slot": "c", "status": "filled"},
            {"slot": "d", "status": "submitted"},
        ]
    }
    assert _entry_count(state) == 2


def test_live_sells_never_enter_paper_round_trip_log(tmp_path):
    buy = SimpleNamespace(action="BUY", contract="IWM261210P00270000", fill_price=1.34, id="b1")
    base = dict(
        action="SELL", status="filled", fill_price=1.70, id="s1", quantity=1,
        contract="IWM261210P00270000", desk="sniper", updated_at="2026-12-10T14:58:00+00:00",
    )
    live = SimpleNamespace(meta={"live": True, "entry_price": 1.34, "filled_qty": 1}, **base)
    paper = SimpleNamespace(meta={"paper": True, "sandbox": True, "entry_price": 1.34, "filled_qty": 1}, **base)
    path = tmp_path / "rt.jsonl"
    assert round_trips.record_sell_fill(live, [buy], path=path) is None
    assert round_trips.record_sell_fill(paper, [buy], path=path) is not None


def _order(code: str, age_min: float, contract: str = "SLV261211C00042000"):
    when = datetime.now(timezone.utc).timestamp() - age_min * 60
    stamp = datetime.fromtimestamp(when, timezone.utc).isoformat()
    return SimpleNamespace(
        action="SELL", status="rejected", contract=contract, error=f"Code: {code}", meta={}, created_at=stamp
    )


def test_sell_reject_storm_pauses_only_on_terminal_codes():
    trader = at.AutoTrader.__new__(at.AutoTrader)
    trader.broker = SimpleNamespace(
        orders=[_order("OPENAPI_OPTION_CAVERED_CALL_STOCK_NO_ENOUGH", m) for m in (1, 2, 3)]
    )
    assert trader._sell_reject_storm("SLV261211C00042000") is True
    assert trader._sell_reject_storm("OTHER") is False
    trader.broker = SimpleNamespace(orders=[_order("SERVICE_NOT_AVAILABLE", m) for m in (1, 2, 3, 4)])
    assert trader._sell_reject_storm("SLV261211C00042000") is False
    trader.broker = SimpleNamespace(
        orders=[_order("OPENAPI_OPTION_CAVERED_CALL_STOCK_NO_ENOUGH", m) for m in (90, 100, 110)]
    )
    assert trader._sell_reject_storm("SLV261211C00042000") is False
