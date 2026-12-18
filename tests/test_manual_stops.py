"""Manual-trade stop watcher: fake Webull gateway, no network."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from odte_scanner.trading import manual_stops as ms

OPEN = datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc)  # Mon 10:00 AM CT
NEXT = datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc)
NIGHT = datetime(2026, 12, 14, 23, 0, tzinfo=timezone.utc)
C690 = "SPY261218C00690000"
C700 = "SPY261218C00700000"


def pos(contract=C690, qty=1, cost=20.15, mark=None):
    p = ms.parse_occ_contract(contract)
    row = {"contract": contract, "symbol": p["symbol"], "right": p["right"], "expiry": p["expiry"], "strike": p["strike"], "quantity": float(qty), "cost": cost}
    if mark is not None:
        row["mark"] = mark
    return row


class FakeGW:
    def __init__(self):
        self.pos: dict[str, dict] = {}
        self.orders: dict[str, dict] = {}
        self.bot: dict[str, float] = {}
        self.manual: dict[str, float] | None = None
        self.placed: list[dict] = []
        self.cancelled: list[str] = []
        self.replaced: list[dict] = []
        self.reject: Exception | None = None
        self.replace_reject: Exception | None = None
        self.replace_kills = False
        self.replace_keeps_stop = False
        self.detail_mode: str | None = None
        self.open_calls = 0
        self.open_orders_fail_after = 0
        self.cancel_holds = False
        self.max_working_sells = 0

    def positions(self):
        return list(self.pos.values())

    def open_orders(self):
        self.open_calls += 1
        if self.open_orders_fail_after and self.open_calls > self.open_orders_fail_after:
            return None
        return [dict(o) for o in self.orders.values() if o["status"] in ms.WORKING]

    def order_detail(self, cid):
        if self.detail_mode == "empty":
            return None
        if self.detail_mode == "error":
            raise RuntimeError("Webull HTTP 429: order detail")
        o = self.orders.get(cid)
        return dict(o) if o else None

    def _touch(self):
        n = sum(
            1
            for o in self.orders.values()
            if o["status"] in ms.WORKING and o["side"] == "SELL" and str(o["client_order_id"]).startswith("ms-")
        )
        self.max_working_sells = max(self.max_working_sells, n)

    def place(self, body):
        self._touch()
        if self.reject is not None:
            err, self.reject = self.reject, None
            raise err
        self.placed.append(body)
        p = ms.format_occ_contract(body["symbol"], body["legs"][0]["option_expire_date"], body["legs"][0]["option_type"], float(body["legs"][0]["strike_price"]))
        self.orders[body["client_order_id"]] = {
            "client_order_id": body["client_order_id"], "contract": p, "symbol": body["symbol"], "side": "SELL",
            "status": "SUBMITTED", "order_type": body["order_type"], "quantity": float(body["quantity"]), "filled_quantity": 0.0,
            "limit_price": float(body["limit_price"]), "stop_price": float(body["stop_price"]) if "stop_price" in body else None,
            "filled_price": None,
        }
        self._touch()
        return "OID-" + body["client_order_id"]

    def cancel(self, cid):
        self._touch()
        self.cancelled.append(cid)
        if not self.cancel_holds:
            self.orders[cid]["status"] = "CANCELLED"
        self._touch()

    def replace(self, cid, *, stop, limit, quantity):
        self._touch()
        if self.replace_reject is not None:
            err = self.replace_reject
            self.replace_reject = None
            if self.replace_kills and cid in self.orders:
                self.orders[cid]["status"] = "CANCELLED"
            self._touch()
            raise err
        order = self.orders[cid]
        if self.replace_keeps_stop:
            order["limit_price"] = float(limit)
            self.replaced.append({"client_order_id": cid, "stop": float(order["stop_price"]), "limit": float(limit), "quantity": int(quantity), "kept_stop": True})
            self._touch()
            return
        if order["status"] not in ms.WORKING:
            raise RuntimeError("order not working")
        order["stop_price"] = float(stop)
        order["limit_price"] = float(limit)
        order["quantity"] = float(quantity)
        self.replaced.append({"client_order_id": cid, "stop": float(stop), "limit": float(limit), "quantity": int(quantity)})
        self._touch()

    def ownership(self):
        if self.manual is not None:
            return "manual", dict(self.manual)
        return "bot", dict(self.bot)

    def working_ours(self):
        return [o for o in self.orders.values() if o["status"] in ms.WORKING]


@pytest.fixture
def setup(tmp_path):
    gw = FakeGW()
    alerts: list[str] = []
    w = ms.ManualStopWatcher(gw, mode="paper", state_path=tmp_path / "s.json", notify=alerts.append, sleeper=lambda s: None)
    return gw, w, alerts, tmp_path


def test_prices_tick_and_cheap():
    assert ms.stop_prices(20.15) == (17.10, 16.20)
    assert ms.stop_prices(1.34) == (1.13, 1.07)
    assert ms.stop_prices(3.60) == (3.05, 2.89)
    assert ms.stop_prices(0.02) is None


def test_mode_default_off_and_kill_switch():
    assert ms.resolve_mode({}) == "off"
    assert ms.resolve_mode({"MANUAL_STOP_PAPER": "1"}) == "paper"
    assert ms.resolve_mode({"MANUAL_STOP_LIVE": "0", "MANUAL_STOP_PAPER": "1"}) == "paper"
    assert ms.resolve_mode({"MANUAL_STOP_LIVE": "observe"}) == "observe"
    assert ms.resolve_mode({"MANUAL_STOP_LIVE": "1"}) == "live"


def test_places_stop_limit_once(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos()
    w.tick(OPEN)
    w.tick(OPEN)
    assert len(gw.placed) == 1
    body = gw.placed[0]
    assert body["order_type"] == "STOP_LOSS_LIMIT" and body["stop_price"] == "17.10" and body["limit_price"] == "16.20"
    assert body["time_in_force"] == "DAY" and body["side"] == "SELL" and body["position_intent"] == "SELL_TO_CLOSE"
    assert body["client_order_id"].startswith("ms-") and len(body["client_order_id"]) <= 32
    assert any("STOP PLACED" in a and "Limit $16.20" in a for a in alerts)


def test_skips_bot_positions_and_protects_only_manual_qty(setup):
    gw, w, _, _ = setup
    gw.pos[C690] = pos(qty=1)
    gw.bot[C690] = 1
    w.tick(OPEN)
    assert gw.placed == []
    gw.pos[C690] = pos(qty=3)
    w._owned = None
    w.tick(OPEN)
    assert gw.placed[-1]["quantity"] == "2"


def test_add_replaces_and_close_cancels(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=1, cost=20.00)
    w.tick(OPEN)
    first = gw.placed[0]["client_order_id"]
    gw.pos[C690] = pos(qty=2, cost=18.00)
    w.tick(OPEN)
    assert first in gw.cancelled
    assert gw.placed[-1]["quantity"] == "2" and gw.placed[-1]["stop_price"] == "15.30"
    assert len(gw.working_ours()) == 1
    assert any("STOP CHANGED" in a for a in alerts)
    gw.pos.pop(C690)
    w.tick(OPEN)
    assert gw.working_ours() == []
    assert any("closed by you. Stop cancelled" in a for a in alerts)
    assert C690 not in w.state["stops"]


def _working_ms(gw):
    return [
        o
        for o in gw.orders.values()
        if o["status"] in ms.WORKING and o["side"] == "SELL" and str(o["client_order_id"]).startswith("ms-")
    ]


@pytest.mark.parametrize("detail_mode", ["empty", "error"])
def test_add_with_unconfirmed_cancel_does_not_double_sell(setup, detail_mode):
    """A size change must not place a second sell when status lookup is empty or fails."""
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=1, cost=20.00)
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]
    gw.cancel_holds = True
    gw.detail_mode = detail_mode
    gw.pos[C690] = pos(qty=2, cost=18.00)
    w.tick(OPEN)
    live = _working_ms(gw)
    assert len(live) == 1
    assert live[0]["client_order_id"] == cid
    assert live[0]["stop_price"] == 17.0
    assert len(gw.placed) == 1
    assert cid in gw.cancelled
    assert gw.max_working_sells <= 1
    assert not any("Keeping the live stop" in a for a in alerts)


def test_cancel_after_confirm_window_is_replaced_on_next_poll(setup):
    """A cancel that lands after the confirm window leaves no stop; the next poll replaces it."""
    gw, w, alerts, _ = setup
    clock = _clocked(w)
    gw.pos[C690] = pos(qty=1, cost=20.00)
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]
    gw.cancel_holds = True
    gw.detail_mode = "empty"
    gw.pos[C690] = pos(qty=2, cost=18.00)
    w.tick(OPEN)
    assert len(_working_ms(gw)) == 1
    assert len(gw.placed) == 1
    assert not any("Keeping the live stop" in a for a in alerts)
    # The cancel shows up only after that poll's confirm window.
    gw.orders[cid]["status"] = "CANCELLED"
    gw.detail_mode = "empty"
    w.tick(OPEN)
    live = _working_ms(gw)
    assert len(live) == 1
    assert live[0]["client_order_id"] != cid
    assert live[0]["quantity"] == 2.0
    assert live[0]["stop_price"] == 15.30
    assert gw.max_working_sells <= 1
    assert clock["t"] == 1_000_000.0  # did not wait out the retry backoff
    assert any(a.startswith("[MANUAL STOP · PAPER] ") and "STOP PLACED" in a and "SELL 2" in a for a in alerts)


def test_trail_cancel_after_confirm_window_replaces_next_poll(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(cost=20, mark=20)
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]

    def boom(*_a, **_k):
        raise RuntimeError("replace_option unsupported")

    gw.replace = boom
    gw.cancel_holds = True
    gw.pos[C690] = pos(cost=20, mark=24)
    w.tick(OPEN)
    assert len(_working_ms(gw)) == 1
    assert _working_ms(gw)[0]["client_order_id"] == cid
    assert len(gw.placed) == 1
    assert not any("Keeping the live stop" in a for a in alerts)
    assert any(a.startswith("[MANUAL STOP · PAPER] ") and "still show it" in a for a in alerts)
    gw.orders[cid]["status"] = "CANCELLED"
    gw.detail_mode = "error"
    w.tick(OPEN)
    live = _working_ms(gw)
    assert len(live) == 1
    assert live[0]["client_order_id"] != cid
    assert live[0]["stop_price"] == 22.0
    assert gw.max_working_sells <= 1


def test_fill_alert(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos()
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]
    gw.orders[cid].update(status="FILLED", filled_quantity=1.0, filled_price=16.95)
    gw.pos.pop(C690)
    w.tick(OPEN)
    filled = [a for a in alerts if "STOP FILLED" in a]
    assert len(filled) == 1
    # cost 20.15, exit 16.95, 1 contract × 100 = -$320.00 (-15.9%)
    assert "sold 1 at $16.95" in filled[0]
    assert "entry $20.15" in filled[0]
    assert "-$320.00 (-15.9%)" in filled[0]


def _filled(status="FILLED", qty=1, price=6.25, order_qty=None):
    return {
        "status": status,
        "filled_quantity": qty,
        "quantity": order_qty if order_qty is not None else qty,
        "filled_price": price,
    }


def test_realized_pnl_profit_loss_breakeven_and_multiplier():
    assert ms.format_realized_pnl(5.00, 6.25, 1) == "+$125.00 (+25.0%)"
    assert ms.format_realized_pnl(3.00, 2.55, 1) == "-$45.00 (-15.0%)"
    assert ms.format_realized_pnl(0.75, 0.75, 1) == "+$0.00 (+0.0%)"
    # 2 contracts: (2.50 - 2.00) × 2 × 100 = +$100, not +$1.00 and not +$50.00.
    assert ms.format_realized_pnl(2.00, 2.50, 2) == "+$100.00 (+25.0%)"
    assert ms.format_realized_pnl(1.00, 1.50, 4) == "+$200.00 (+50.0%)"
    assert ms.OPTION_MULTIPLIER == 100.0
    assert ms.format_realized_pnl(2.00, 2.50, 2, multiplier=1) == "+$1.00 (+25.0%)"


def test_realized_pnl_missing_or_zero_cost_is_omitted():
    detail = _filled(price=6.25)
    plain = "STOP FILLED SPXW 7320C 12/18: sold 1 at $6.25"
    for entry in (None, 0, 0.0, "0", -1, float("nan"), ""):
        text = ms.format_stop_filled("SPXW 7320C 12/18", detail, entry=entry)
        assert text == plain
        assert "entry" not in text
        assert "+$" not in text and "-$" not in text
    assert ms.format_realized_pnl(None, 6.25, 1) is None
    assert ms.format_realized_pnl(0, 6.25, 1) is None
    assert ms.format_realized_pnl(float("nan"), 6.25, 1) is None
    assert ms.format_realized_pnl(5, None, 1) is None
    assert ms.format_realized_pnl(5, 0, 1) is None
    assert ms.format_realized_pnl(5, 6.25, 0) is None
    assert ms.format_stop_filled("SPXW 7320C 12/18", None, entry=5) == "STOP FILLED SPXW 7320C 12/18"
    assert ms.format_stop_filled("SPXW 7320C 12/18", {}, entry=None) == "STOP FILLED SPXW 7320C 12/18"
    no_price = _filled(price=None)
    assert ms.format_stop_filled("SPXW 7320C 12/18", no_price, entry=5) == "STOP FILLED SPXW 7320C 12/18: sold 1"
    assert "$0.00" not in ms.format_stop_filled("SPXW 7320C 12/18", no_price, entry=0)


def test_stop_filled_message_shows_entry_exit_and_partial_quantity():
    assert ms.format_stop_filled("SPXW 7320C 12/18", _filled(price=6.25), entry=5) == (
        "STOP FILLED SPXW 7320C 12/18: sold 1 at $6.25 (entry $5.00) +$125.00 (+25.0%)"
    )
    assert ms.format_stop_filled("SPXW 7320C 12/18", _filled(price=2.55), entry=3) == (
        "STOP FILLED SPXW 7320C 12/18: sold 1 at $2.55 (entry $3.00) -$45.00 (-15.0%)"
    )
    assert ms.format_stop_filled("SPXW 7320C 12/18", _filled(price=0.75), entry=0.75) == (
        "STOP FILLED SPXW 7320C 12/18: sold 1 at $0.75 (entry $0.75) +$0.00 (+0.0%)"
    )
    # Filled 2 of an order for 3. P&L is on the 2 that sold, not the original 3.
    partial = _filled(qty=2, price=2.55, order_qty=3)
    assert ms.format_stop_filled("SPY 690C 12/18", partial, entry=3, remaining=1) == (
        "STOP FILLED SPY 690C 12/18: sold 2 at $2.55 (entry $3.00) -$90.00 (-15.0%); 1 left"
    )
    assert "-$135.00" not in ms.format_stop_filled("SPY 690C 12/18", partial, entry=3, remaining=1)


def test_stop_fill_entry_prefers_stored_cost_then_open_position():
    assert ms.stop_fill_entry({"cost": 5}, None) == 5
    assert ms.stop_fill_entry({"cost": "1.50"}, None) == 1.5
    # The stop's own average wins over a newer average on the position that is still open.
    assert ms.stop_fill_entry({"cost": 2}, {"cost": 4}) == 2
    assert ms.stop_fill_entry({"cost": 0}, {"cost": 4}) == 4
    assert ms.stop_fill_entry({"cost": None}, {"cost": 4.0}) == 4
    assert ms.stop_fill_entry({"cost": float("nan")}, {"cost": 4}) == 4
    assert ms.stop_fill_entry({}, None) is None
    assert ms.stop_fill_entry(None, None) is None
    assert ms.stop_fill_entry({"cost": "0"}, {"cost": 0}) is None


def _filled_alerts(alerts):
    return [a for a in alerts if "STOP FILLED" in a]


def test_fill_pnl_profit_loss_and_breakeven(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=1, cost=5.00)
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]
    gw.orders[cid].update(status="FILLED", filled_quantity=1.0, filled_price=6.25)
    gw.pos.pop(C690)
    w.tick(OPEN)
    filled = _filled_alerts(alerts)
    assert len(filled) == 1
    assert filled[0].startswith("[MANUAL STOP · PAPER] STOP FILLED SPY 690C 12/18: ")
    assert "sold 1 at $6.25 (entry $5.00) +$125.00 (+25.0%)" in filled[0]

    alerts.clear()
    gw.pos[C700] = pos(C700, qty=1, cost=3.00)
    w.tick(OPEN)
    cid = gw.placed[-1]["client_order_id"]
    gw.orders[cid].update(status="FILLED", filled_quantity=1.0, filled_price=2.55)
    gw.pos.pop(C700)
    w.tick(OPEN)
    filled = _filled_alerts(alerts)
    assert len(filled) == 1
    assert "sold 1 at $2.55 (entry $3.00) -$45.00 (-15.0%)" in filled[0]

    alerts.clear()
    gw.pos[C700] = pos(C700, qty=1, cost=0.75)
    w.tick(OPEN)
    cid = gw.placed[-1]["client_order_id"]
    gw.orders[cid].update(status="FILLED", filled_quantity=1.0, filled_price=0.75)
    gw.pos.pop(C700)
    w.tick(OPEN)
    filled = _filled_alerts(alerts)
    assert len(filled) == 1
    assert "sold 1 at $0.75 (entry $0.75) +$0.00 (+0.0%)" in filled[0]


def test_fill_pnl_scales_with_contracts(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=4, cost=1.00)
    w.tick(OPEN)
    assert gw.placed[-1]["quantity"] == "4"
    cid = gw.placed[-1]["client_order_id"]
    gw.orders[cid].update(status="FILLED", filled_quantity=4.0, filled_price=1.50)
    gw.pos.pop(C690)
    w.tick(OPEN)
    filled = _filled_alerts(alerts)
    assert len(filled) == 1
    # (1.50 - 1.00) × 4 × 100 = +$200.00. Not the raw premium and not a single contract.
    assert "sold 4 at $1.50 (entry $1.00) +$200.00 (+50.0%)" in filled[0]
    assert "+$2.00" not in filled[0]
    assert "+$50.00" not in filled[0]


def test_partial_fill_pnl_uses_filled_quantity_only(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=3, cost=3.00)
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]
    gw.orders[cid].update(status="FILLED", filled_quantity=2.0, filled_price=2.55)
    gw.pos[C690] = pos(qty=1, cost=3.00)
    w.tick(OPEN)
    filled = _filled_alerts(alerts)
    assert len(filled) == 1
    assert "sold 2 at $2.55 (entry $3.00) -$90.00 (-15.0%); 1 left" in filled[0]
    assert "-$135.00" not in filled[0]


def test_add_updates_cost_used_when_the_new_stop_fills(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=1, cost=4.00)
    w.tick(OPEN)
    gw.pos[C690] = pos(qty=2, cost=3.00)
    w.tick(OPEN)
    assert w.state["stops"][C690]["cost"] == 3.0
    assert gw.placed[-1]["quantity"] == "2"
    cid = gw.placed[-1]["client_order_id"]
    gw.orders[cid].update(status="FILLED", filled_quantity=2.0, filled_price=2.55)
    gw.pos.pop(C690)
    w.tick(OPEN)
    filled = _filled_alerts(alerts)
    assert len(filled) == 1
    assert "sold 2 at $2.55 (entry $3.00) -$90.00 (-15.0%)" in filled[0]
    assert "entry $4.00" not in filled[0]


def test_fill_of_old_stop_keeps_stored_cost_when_position_average_changed(setup):
    """A fill detected before the add is rewritten uses the cost stored with that stop."""
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=1, cost=2.00)
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]
    gw.orders[cid].update(status="FILLED", filled_quantity=1.0, filled_price=1.70)
    gw.pos[C690] = pos(qty=1, cost=4.00)
    w.tick(OPEN)
    filled = _filled_alerts(alerts)
    assert len(filled) == 1
    assert "sold 1 at $1.70 (entry $2.00) -$30.00 (-15.0%); 1 left" in filled[0]
    assert "entry $4.00" not in filled[0]


def test_fill_pnl_after_restart_uses_saved_cost_when_position_is_gone(setup):
    gw, w, alerts, tmp = setup
    gw.pos[C690] = pos(qty=1, cost=5.00)
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]
    saved = json.loads((tmp / "s.json").read_text())
    assert saved["stops"][C690]["cost"] == 5.0
    assert saved["stops"][C690]["qty"] == 1
    gw.orders[cid].update(status="FILLED", filled_quantity=1.0, filled_price=6.25)
    gw.pos.clear()
    alerts.clear()
    w2 = ms.ManualStopWatcher(gw, mode="paper", state_path=tmp / "s.json", notify=alerts.append, sleeper=lambda s: None)
    w2.tick(OPEN)
    filled = _filled_alerts(alerts)
    assert len(filled) == 1
    assert "sold 1 at $6.25 (entry $5.00) +$125.00 (+25.0%)" in filled[0]
    assert C690 not in w2.state["stops"]


@pytest.mark.parametrize("bad_cost", [None, 0, 0.0, "0", float("nan")])
def test_fill_pnl_omitted_when_stored_cost_unusable_and_position_gone(setup, bad_cost):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=1, cost=5.00)
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]
    w.state["stops"][C690]["cost"] = bad_cost
    gw.orders[cid].update(status="FILLED", filled_quantity=1.0, filled_price=6.25)
    gw.pos.pop(C690)
    w.tick(OPEN)
    filled = _filled_alerts(alerts)
    assert len(filled) == 1
    assert "sold 1 at $6.25" in filled[0]
    assert "entry" not in filled[0]
    assert "+$" not in filled[0] and "-$" not in filled[0]


def test_partial_fill_falls_back_to_open_position_cost(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=2, cost=5.00)
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]
    w.state["stops"][C690]["cost"] = None
    gw.orders[cid].update(status="FILLED", filled_quantity=1.0, filled_price=6.25)
    gw.pos[C690] = pos(qty=1, cost=5.00)
    w.tick(OPEN)
    filled = _filled_alerts(alerts)
    assert len(filled) == 1
    assert "sold 1 at $6.25 (entry $5.00) +$125.00 (+25.0%); 1 left" in filled[0]


def test_live_stop_filled_alert_includes_realized_pnl(tmp_path):
    gw, w, alerts, _bp = live_setup(tmp_path)
    assert w.tick(NIGHT) == {"skipped": "session closed"}
    gw.pos[C700] = pos(C700, qty=1, cost=5.00)
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]
    gw.orders[cid].update(status="FILLED", filled_quantity=1.0, filled_price=6.25)
    gw.pos.pop(C700)
    w.tick(OPEN)
    filled = _filled_alerts(alerts)
    assert len(filled) == 1
    assert filled[0].startswith("[MANUAL STOP] STOP FILLED SPY 700C 12/18: ")
    assert "PAPER" not in filled[0]
    assert "sold 1 at $6.25 (entry $5.00) +$125.00 (+25.0%)" in filled[0]


def test_partial_fill_omits_pnl_when_neither_cost_is_usable(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=2, cost=5.00)
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]
    w.state["stops"][C690]["cost"] = 0
    gw.orders[cid].update(status="FILLED", filled_quantity=1.0, filled_price=6.25)
    gw.pos[C690] = pos(qty=1, cost=None)
    w.tick(OPEN)
    filled = _filled_alerts(alerts)
    assert len(filled) == 1
    assert "sold 1 at $6.25; 1 left" in filled[0]
    assert "entry" not in filled[0]
    assert "+$" not in filled[0] and "-$" not in filled[0]
    assert "$0.00" not in filled[0]


def test_restart_is_idempotent(setup):
    gw, w, _, tmp = setup
    gw.pos[C690] = pos()
    w.tick(OPEN)
    w2 = ms.ManualStopWatcher(gw, mode="paper", state_path=tmp / "s.json", sleeper=lambda s: None)
    w2.tick(OPEN)
    w3 = ms.ManualStopWatcher(gw, mode="paper", state_path=tmp / "lost.json", sleeper=lambda s: None)
    w3.tick(OPEN)  # state lost: adopts the open ms- order
    assert len(gw.placed) == 1 and gw.cancelled == []


def test_existing_user_sell_means_no_duplicate(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos()
    gw.orders["app-123"] = {"client_order_id": "app-123", "contract": C690, "symbol": "SPY", "side": "SELL", "status": "SUBMITTED",
                            "order_type": "STOP_LOSS", "quantity": 1.0, "filled_quantity": 0.0, "limit_price": None, "stop_price": 18.0, "filled_price": None}
    w.tick(OPEN)
    assert gw.placed == []
    assert any("already have a sell order" in a for a in alerts)


def test_user_cancel_respected_until_size_changes(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=2)
    w.tick(OPEN)
    gw.orders[gw.placed[0]["client_order_id"]]["status"] = "CANCELLED"
    w.tick(OPEN)
    w.tick(OPEN)
    assert len(gw.placed) == 1
    assert any("You cancelled the stop" in a for a in alerts)
    gw.pos[C690] = pos(qty=1)  # he sold one
    w.tick(OPEN)
    assert len(gw.placed) == 2 and gw.placed[-1]["quantity"] == "1"


def test_day_expiry_replaced_next_session(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos()
    w.tick(OPEN)
    assert w.tick(NIGHT) == {"skipped": "session closed"}
    gw.orders[gw.placed[0]["client_order_id"]]["status"] = "EXPIRED"
    w.tick(NEXT)
    assert len(gw.placed) == 2
    assert not any("You cancelled" in a for a in alerts)


def test_user_edit_kept(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos()
    w.tick(OPEN)
    gw.orders[gw.placed[0]["client_order_id"]]["stop_price"] = 15.0
    w.tick(OPEN)
    assert len(gw.placed) == 1 and gw.cancelled == []
    assert any("edited" in a for a in alerts)


def test_tick_reject_retries_on_nickel(setup):
    gw, w, _, _ = setup
    gw.pos[C690] = pos(cost=1.34)
    gw.reject = RuntimeError("Webull HTTP 417: price does not match tick size")
    w.tick(OPEN)
    assert gw.placed[-1]["stop_price"] == "1.10" and gw.placed[-1]["limit_price"] == "1.00"


def test_unsupported_falls_back_to_price_watch(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(cost=2.00, mark=1.90)
    gw.reject = RuntimeError("Webull HTTP 400: order_type STOP_LOSS_LIMIT not supported for option")
    w.tick(OPEN)
    assert gw.placed == [] and w.state["style"] == "watch"
    gw.pos[C690] = pos(cost=2.00, mark=1.65)
    w.tick(OPEN)
    assert gw.placed[-1]["order_type"] == "LIMIT" and gw.placed[-1]["limit_price"] == "1.56"
    assert any("STOP HIT" in a for a in alerts)


def test_observe_places_nothing(tmp_path):
    gw = FakeGW()
    gw.pos[C690] = pos()
    alerts: list[str] = []
    bp = tmp_path / "baseline.json"
    bp.write_text(json.dumps({"contracts": []}))  # nothing held when live mode started
    w = ms.ManualStopWatcher(gw, mode="observe", state_path=tmp_path / "o.json", notify=alerts.append, baseline_path=bp)
    w.tick(OPEN)
    w.tick(OPEN)
    assert gw.placed == [] and len([a for a in alerts if "would place" in a]) == 1


def test_cheap_position_skipped_with_one_alert(setup):
    gw, w, alerts, _ = setup
    gw.pos[C700] = pos(C700, cost=0.02)
    w.tick(OPEN)
    w.tick(OPEN)
    # C700 is 4 DTE on OPEN, so a $0.02 print is a cheap multi-day lotto:
    # tracked with no tight stop, not the old "too cheap for a 15% stop" skip.
    assert gw.placed == [] and len([a for a in alerts if "LOTTO WATCH" in a]) == 1


def test_no_orders_outside_session(setup):
    gw, w, _, _ = setup
    gw.pos[C690] = pos()
    w.tick(NIGHT)
    assert gw.placed == []


def test_flatten_open_orders_payload():
    payload = [{"client_order_id": "ms-x", "orders": [{"client_order_id": "ms-x", "side": "SELL", "status": "SUBMITTED", "order_type": "STOP_LOSS_LIMIT",
                "total_quantity": "1", "filled_quantity": "0", "limit_price": "16.20", "stop_price": "17.10",
                "legs": [{"symbol": "SPY", "option_type": "CALL", "strike_price": "690.00", "option_expire_date": "2026-12-18"}]}]}]
    row = ms.flatten_orders(payload)[0]
    assert row["contract"] == C690 and row["stop_price"] == 17.10 and row["quantity"] == 1.0


def test_bot_history_ownership():
    rows = [
        {"client_order_id": "wb-1", "side": "BUY", "filled_quantity": "2", "symbol": "SPY", "option_type": "CALL", "strike": "690", "expiry": "2026-12-18"},
        {"client_order_id": "wb-2", "side": "SELL", "filled_quantity": "1", "symbol": "SPY", "option_type": "CALL", "strike": "690", "expiry": "2026-12-18"},
        {"client_order_id": "abc", "side": "BUY", "filled_quantity": "5", "symbol": "SPY", "option_type": "CALL", "strike": "690", "expiry": "2026-12-18"},
    ]
    assert ms.bot_net_from_history(rows) == {C690: 1.0}


def test_paper_mode_protects_only_test_buys(setup):
    gw, w, _, _ = setup
    gw.manual = {}
    gw.pos[C690] = pos(qty=2)
    w.tick(OPEN)
    assert gw.placed == []  # a desk's paper position
    gw.manual = {C690: 1.0}
    w._owned = None
    w.tick(OPEN)
    assert gw.placed[-1]["quantity"] == "1"


def test_paper_history_prefixes():
    rows = [
        {"client_order_id": "mstest-buy-1", "side": "BUY", "filled_quantity": "1", "symbol": "SPY", "option_type": "CALL", "strike": "690", "expiry": "2026-12-18"},
        {"client_order_id": "wb-1", "side": "BUY", "filled_quantity": "3", "symbol": "SPY", "option_type": "CALL", "strike": "690", "expiry": "2026-12-18"},
        {"client_order_id": "SPY-20261211-abc", "side": "BUY", "filled_quantity": "3", "symbol": "SPY", "option_type": "CALL", "strike": "690", "expiry": "2026-12-18"},
    ]
    assert ms.bot_net_from_history(rows, ms.PAPER_MANUAL_PREFIXES) == {C690: 1.0}


# ------------------------------------------------ live baseline (new contracts only)
C712 = "SPY261214C00712000"


def live_setup(tmp_path, baseline=True):
    gw = FakeGW()
    alerts: list[str] = []
    bp = tmp_path / "manual_stops_live_baseline.json"
    w = ms.ManualStopWatcher(
        gw, mode="live", state_path=tmp_path / "live.json", notify=alerts.append, sleeper=lambda s: None, baseline_path=bp
    )
    return gw, w, alerts, bp


def test_live_baseline_written_once_outside_session(tmp_path):
    gw, w, alerts, bp = live_setup(tmp_path)
    gw.pos = {C712: pos(C712, 1, 0.21), C690: pos(C690)}
    assert w.tick(NIGHT) == {"skipped": "session closed"}
    data = json.loads(bp.read_text())
    assert data["contracts"] == sorted([C712, C690])
    assert gw.placed == []
    # Later holdings change; baseline is never refreshed.
    gw.pos[C700] = pos(C700)
    w2 = ms.ManualStopWatcher(gw, mode="live", state_path=tmp_path / "live.json", sleeper=lambda s: None, baseline_path=bp)
    w2.tick(NIGHT)
    assert json.loads(bp.read_text())["contracts"] == sorted([C712, C690])


def test_live_baseline_contract_skipped_even_if_added_to(tmp_path):
    gw, w, alerts, bp = live_setup(tmp_path)
    gw.pos = {C712: pos(C712, 1, 0.21)}
    w.tick(NIGHT)
    gw.pos[C712] = pos(C712, 3, 0.30)  # added to a baseline contract
    res = w.tick(OPEN)
    assert gw.placed == []
    assert res.get("baseline_skipped") == [C712]


def test_live_new_contract_gets_15pct_stop(tmp_path):
    gw, w, alerts, bp = live_setup(tmp_path)
    gw.pos = {C712: pos(C712, 1, 0.21)}
    w.tick(NIGHT)
    gw.pos[C700] = pos(C700, 2, 1.00)
    w.tick(OPEN)
    assert len(gw.placed) == 1
    body = gw.placed[0]
    assert body["client_order_id"].startswith("ms-")
    assert body["order_type"] == "STOP_LOSS_LIMIT" and body["time_in_force"] == "DAY"
    assert body["stop_price"] == "0.85" and body["limit_price"] == "0.80"
    assert body["quantity"] == "2"
    assert any(a.startswith("[MANUAL STOP] ") and "PLACED" in a for a in alerts)


def test_live_missing_baseline_places_nothing_and_alerts(tmp_path):
    gw, w, alerts, bp = live_setup(tmp_path)
    gw.pos = {C700: pos(C700, 1, 1.00)}
    gw.positions = lambda: None  # positions unreadable: baseline cannot be built
    res = w.tick(OPEN)
    assert res == {"skipped": "live baseline unavailable"}
    assert gw.placed == [] and not bp.exists()
    assert len([a for a in alerts if "baseline unavailable" in a]) == 1
    w.tick(OPEN)
    assert len([a for a in alerts if "baseline unavailable" in a]) == 1  # alerted once


def test_live_corrupt_baseline_places_nothing(tmp_path):
    gw, w, alerts, bp = live_setup(tmp_path)
    bp.write_text("{not json")
    gw.pos = {C700: pos(C700, 1, 1.00)}
    assert w.tick(OPEN) == {"skipped": "live baseline unavailable"}
    assert gw.placed == []
    assert bp.read_text() == "{not json"  # never overwritten


def test_live_new_sniper_or_bot_contract_ignored(tmp_path):
    gw, w, alerts, bp = live_setup(tmp_path)
    gw.pos = {C712: pos(C712, 1, 0.21)}
    w.tick(NIGHT)
    # Sniper LIVE opens a new contract after the baseline.
    gw.pos[C700] = pos(C700, 1, 1.00)
    gw.bot = {C700: 1.0}
    w.tick(OPEN)
    assert gw.placed == []
    # Owner opens another new contract alongside: only his gets a stop.
    gw.pos[C690] = pos(C690, 1, 2.00)
    w.tick(OPEN)
    assert len(gw.placed) == 1
    assert gw.placed[0]["legs"][0]["strike_price"] == "690.00"


def test_live_build_watcher_sets_baseline_path(tmp_path, monkeypatch):
    monkeypatch.setattr(ms, "build_gateway", lambda mode, environ=None: FakeGW())
    monkeypatch.setattr(ms, "OUTPUTS", tmp_path)
    w = ms.build_watcher({"MANUAL_STOP_LIVE": "1"})
    assert w is not None and w.mode == "live"
    assert w.baseline_path == tmp_path / "manual_stops_live_baseline.json"
    wp = ms.build_watcher({"MANUAL_STOP_PAPER": "1"})
    assert wp is not None and wp.mode == "paper" and not wp.uses_baseline


# ------------------------------------------------ trailing profit stop
def _clocked(w):
    box = {"t": 1_000_000.0}
    w._clock = lambda: box["t"]
    return box


def _stop_of(gw):
    live = [o for o in gw.orders.values() if o["status"] in ms.WORKING and str(o["client_order_id"]).startswith("ms-")]
    assert len(live) == 1
    return live[0]


def test_trail_price_arms_at_20_locks_10_and_trails_past_37():
    # +19.95% is not armed. +20% locks +10% (80% of that high is only +16%).
    assert ms.trail_stop(20, 23.99) is None
    assert ms.trail_stop(20, 24) == 22.00
    assert ms.limit_below(22, 0.05) == 20.90
    # +30% and the +37.5% tie stay on the +10% lock. 80% of 26 is 20.80.
    assert ms.trail_stop(20, 26) == 22.00
    assert ms.trail_stop(20, 27.50) == 22.00
    # Above about +37.5% the stop is 80% of the high, which beats the lock.
    assert ms.trail_stop(20, 28) == 22.40
    assert ms.trail_stop(20, 30) == 24.00
    assert ms.limit_below(24, 0.05) == 22.80
    assert ms.trail_raise_ok(17, 22)
    # $0.40 is under max($0.05, 2% of $22). A $2 step is not.
    assert not ms.trail_raise_ok(22, 22.40)
    assert ms.trail_raise_ok(22, 24)
    assert not ms.trail_raise_ok(24, 22)


def test_trail_activates_at_20pct_and_never_lowers(setup):
    gw, w, alerts, _ = setup
    clock = _clocked(w)
    gw.pos[C690] = pos(cost=20, mark=20)
    w.tick(OPEN)
    assert _stop_of(gw)["stop_price"] == 17.0
    assert gw.replaced == []

    # Just under +20%: the 15% stop stays.
    gw.pos[C690] = pos(cost=20, mark=23.80)
    w.tick(OPEN)
    assert _stop_of(gw)["stop_price"] == 17.0
    assert gw.replaced == []
    assert w.state["stops"][C690]["high_water"] == 23.80

    # +20% exactly. Lock is avg x 1.10 = 22, not 80% of 24 (19.20).
    gw.pos[C690] = pos(cost=20, mark=24)
    w.tick(OPEN)
    live = _stop_of(gw)
    assert live["stop_price"] == 22.0
    assert live["limit_price"] == 20.90
    assert len(gw.placed) == 1 and gw.cancelled == []
    assert gw.max_working_sells <= 1
    assert any(a.startswith("[MANUAL STOP · PAPER] ") and "TRAIL ON" in a and "$22.00" in a for a in alerts)

    # +30% is still the +10% lock, so the broker is not touched again.
    gw.pos[C690] = pos(cost=20, mark=26)
    w.tick(OPEN)
    assert _stop_of(gw)["stop_price"] == 22.0
    assert len(gw.replaced) == 1

    # +40% is 22.40, only $0.40 over $22, under the ~2% modify throttle.
    gw.pos[C690] = pos(cost=20, mark=28)
    w.tick(OPEN)
    assert _stop_of(gw)["stop_price"] == 22.0
    assert len(gw.replaced) == 1

    # +50% is 24, which clears the throttle. Limit stays 5% under the stop.
    clock["t"] += ms.TRAIL_ALERT_GAP_SEC + 1
    gw.pos[C690] = pos(cost=20, mark=30)
    w.tick(OPEN)
    live = _stop_of(gw)
    assert live["stop_price"] == 24.0
    assert live["limit_price"] == 22.80
    assert len(gw.placed) == 1 and gw.cancelled == []
    assert gw.max_working_sells <= 1
    assert any(a.startswith("[MANUAL STOP · PAPER] ") and "TRAIL UP" in a and "$24.00" in a for a in alerts)

    # Giveback does not lower the stop or the stored high.
    gw.pos[C690] = pos(cost=20, mark=21)
    w.tick(OPEN)
    assert _stop_of(gw)["stop_price"] == 24.0
    assert w.state["stops"][C690]["high_water"] == 30
    assert len(gw.replaced) == 2
    assert gw.cancelled == []


def test_trail_above_lock_from_the_initial_stop(setup):
    """A print already past ~+37.5% rests 80% of the high, not the +10% lock."""
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(cost=20, mark=20)
    w.tick(OPEN)
    gw.pos[C690] = pos(cost=20, mark=28)  # +40%; 80% of 28 is 22.40, lock is 22
    w.tick(OPEN)
    live = _stop_of(gw)
    assert live["stop_price"] == 22.40
    assert live["limit_price"] == ms.limit_below(22.40, 0.05)
    assert live["stop_price"] > 20 * 1.10
    assert len(gw.placed) == 1 and gw.cancelled == []
    assert gw.max_working_sells <= 1
    assert any(a.startswith("[MANUAL STOP · PAPER] ") and "TRAIL ON" in a for a in alerts)


def test_trail_replace_failure_keeps_the_old_stop(setup):
    gw, w, alerts, _ = setup
    clock = _clocked(w)
    gw.pos[C690] = pos(cost=20, mark=20)
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]
    gw.replace_reject = RuntimeError("Webull HTTP 500: replace rejected")
    gw.pos[C690] = pos(cost=20, mark=24)
    w.tick(OPEN)
    assert gw.orders[cid]["status"] == "SUBMITTED"
    assert gw.orders[cid]["stop_price"] == 17.0
    assert gw.cancelled == [] and len(gw.placed) == 1
    assert len(gw.working_ours()) == 1 and gw.max_working_sells <= 1
    assert any(a.startswith("[MANUAL STOP · PAPER] ") and "TRAIL HOLD" in a and "$17.00" in a for a in alerts)
    # Backoff: the next poll does not hammer the broker.
    w.tick(OPEN)
    assert gw.replaced == []
    assert gw.orders[cid]["stop_price"] == 17.0
    clock["t"] += ms.ERROR_BACKOFF_SEC + 1
    w.tick(OPEN)
    assert gw.orders[cid]["stop_price"] == 22.0
    assert gw.orders[cid]["client_order_id"] == cid
    assert len(gw.placed) == 1 and gw.cancelled == []
    assert gw.max_working_sells <= 1
    assert any(a.startswith("[MANUAL STOP · PAPER] ") and "TRAIL ON" in a for a in alerts)


@pytest.mark.parametrize("detail_mode", ["empty", "error"])
def test_replace_429_and_failed_status_lookup_leaves_one_stop(setup, detail_mode):
    """A 429 plus a failed or empty status read must not place a second sell."""
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(cost=20, mark=20)
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]
    gw.open_calls = 0
    gw.open_orders_fail_after = 1  # the tick's own read works; the follow-up does not
    gw.detail_mode = detail_mode
    gw.replace_reject = RuntimeError("Webull HTTP 429: TOO_MANY_REQUESTS")
    gw.pos[C690] = pos(cost=20, mark=24)
    w.tick(OPEN)
    live = [o for o in gw.orders.values() if o["status"] in ms.WORKING and str(o["client_order_id"]).startswith("ms-")]
    assert len(live) == 1
    assert live[0]["client_order_id"] == cid
    assert live[0]["stop_price"] == 17.0
    assert len(gw.placed) == 1 and gw.cancelled == []
    assert gw.max_working_sells <= 1
    assert not any("Placed the previous stop again" in a or "previous stop back" in a for a in alerts)
    assert any(a.startswith("[MANUAL STOP · PAPER] ") and "TRAIL HOLD" in a and "$17.00" in a for a in alerts)


def test_replace_that_leaves_the_stop_unchanged_is_not_a_user_edit(setup):
    """Webull can accept a replace and ignore the new stop. Keep trailing."""
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(cost=20, mark=20)
    w.tick(OPEN)
    old = gw.placed[0]["client_order_id"]
    gw.replace_keeps_stop = True
    gw.pos[C690] = pos(cost=20, mark=24)
    w.tick(OPEN)
    assert not any("edited" in a.lower() for a in alerts)
    live = _stop_of(gw)
    assert live["client_order_id"] != old
    assert old in gw.cancelled
    assert live["stop_price"] == 22.0
    assert gw.max_working_sells <= 1
    assert any(a.startswith("[MANUAL STOP · PAPER] ") and "left the stop" in a and "$22.00" in a for a in alerts)
    gw.replace_keeps_stop = False
    w.tick(OPEN)
    assert _stop_of(gw)["stop_price"] == 22.0
    assert not any("edited" in a.lower() for a in alerts)
    assert gw.max_working_sells <= 1


def test_trail_replace_that_drops_the_order_restores_the_old_stop(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(cost=20, mark=20)
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]
    gw.replace_reject = RuntimeError("replace failed")
    gw.replace_kills = True
    gw.pos[C690] = pos(cost=20, mark=24)
    w.tick(OPEN)
    assert gw.max_working_sells <= 1
    live = _stop_of(gw)
    assert live["client_order_id"] != cid
    assert live["client_order_id"].startswith("ms-")
    assert live["stop_price"] == 17.0
    assert any(a.startswith("[MANUAL STOP · PAPER] ") and "Placed the previous stop again" in a for a in alerts)


def test_trail_unsupported_replace_swaps_one_order(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(cost=20, mark=20)
    w.tick(OPEN)
    old = gw.placed[0]["client_order_id"]

    def boom(*_a, **_k):
        raise RuntimeError("replace_option unsupported")

    gw.replace = boom
    gw.pos[C690] = pos(cost=20, mark=24)
    w.tick(OPEN)
    assert gw.max_working_sells <= 1
    live = _stop_of(gw)
    assert old in gw.cancelled
    assert live["client_order_id"] != old
    assert live["stop_price"] == 22.0
    assert any(a.startswith("[MANUAL STOP · PAPER] ") and "TRAIL ON" in a for a in alerts)


def test_trail_swap_place_failure_restores_old_stop(setup):
    """A trailing cancel-then-place retries the new stop, then restores the old one."""
    gw, w, alerts, _ = setup
    sleeps: list[float] = []
    w._sleep = sleeps.append
    gw.pos[C690] = pos(cost=20, mark=20)
    w.tick(OPEN)

    def boom(*_a, **_k):
        raise RuntimeError("replace_option unsupported")

    gw.replace = boom
    real = gw.place
    attempts = {"new": 0}

    def place(body):
        if body.get("stop_price") == "22.00":
            attempts["new"] += 1
            raise RuntimeError("Webull HTTP 500: place failed")
        return real(body)

    gw.place = place
    gw.pos[C690] = pos(cost=20, mark=24)
    w.tick(OPEN)
    assert attempts["new"] == 1 + len(ms.PLACE_RETRY_BACKOFFS)
    assert sleeps == list(ms.PLACE_RETRY_BACKOFFS)
    assert gw.max_working_sells <= 1
    live = _stop_of(gw)
    assert live["stop_price"] == 17.0
    assert live["limit_price"] == ms.limit_below(17.0, 0.05)
    assert any(a.startswith("[MANUAL STOP · PAPER] ") and "Placed the previous stop again" in a for a in alerts)
    assert not any("unprotected" in a.lower() for a in alerts)


def test_trail_high_water_persists_across_restart(setup):
    gw, w, alerts, tmp = setup
    gw.pos[C690] = pos(cost=20, mark=20)
    w.tick(OPEN)
    gw.pos[C690] = pos(cost=20, mark=30)
    w.tick(OPEN)
    assert _stop_of(gw)["stop_price"] == 24.0
    on_disk = json.loads((tmp / "s.json").read_text())
    assert on_disk["stops"][C690]["high_water"] == 30
    assert on_disk["stops"][C690]["placed_stop"] == 24.0

    w2 = ms.ManualStopWatcher(gw, mode="paper", state_path=tmp / "s.json", notify=alerts.append, sleeper=lambda s: None)
    assert w2.state["stops"][C690]["high_water"] == 30
    gw.pos[C690] = pos(cost=20, mark=22)  # pullback; the saved high stays 30
    w2.tick(OPEN)
    assert _stop_of(gw)["stop_price"] == 24.0
    assert w2.state["stops"][C690]["high_water"] == 30
    assert len(gw.placed) == 1 and gw.cancelled == []

    gw.pos[C690] = pos(cost=20, mark=32)  # 80% of 32 is 25.60, above the 24 stop
    w2.tick(OPEN)
    assert _stop_of(gw)["stop_price"] == 25.60
    assert w2.state["stops"][C690]["high_water"] == 32
    assert len(gw.placed) == 1 and gw.max_working_sells <= 1


def test_trail_alerts_are_rate_limited(setup):
    gw, w, alerts, _ = setup
    clock = _clocked(w)
    gw.pos[C690] = pos(cost=20, mark=20)
    w.tick(OPEN)
    gw.pos[C690] = pos(cost=20, mark=24)
    w.tick(OPEN)
    assert sum(a.startswith("[MANUAL STOP · PAPER] ") and "TRAIL ON" in a for a in alerts) == 1
    clock["t"] += 1
    gw.pos[C690] = pos(cost=20, mark=30)
    w.tick(OPEN)
    assert _stop_of(gw)["stop_price"] == 24.0  # the order moved
    assert not any(a.startswith("[MANUAL STOP · PAPER] ") and "TRAIL UP" in a for a in alerts)
    clock["t"] += ms.TRAIL_ALERT_GAP_SEC + 1
    w.tick(OPEN)
    assert sum(a.startswith("[MANUAL STOP · PAPER] ") and "TRAIL UP" in a for a in alerts) == 1
    assert len(gw.replaced) == 2  # no extra modify just to flush the alert


def test_trail_uses_bid_and_ignores_ask(setup):
    gw, w, _, _ = setup
    gw.pos[C690] = pos(cost=20, mark=20)
    w.tick(OPEN)
    row = pos(cost=20, mark=30)
    row["bid"] = 21  # sellable price is under +20%
    row["ask"] = 40
    gw.pos[C690] = row
    w.tick(OPEN)
    assert _stop_of(gw)["stop_price"] == 17.0
    assert w.state["stops"][C690]["high_water"] == 21
    assert gw.replaced == []


def test_trail_add_does_not_lower_the_stop(setup):
    gw, w, _, _ = setup
    gw.pos[C690] = pos(qty=1, cost=20, mark=20)
    w.tick(OPEN)
    gw.pos[C690] = pos(qty=1, cost=20, mark=30)
    w.tick(OPEN)
    assert _stop_of(gw)["stop_price"] == 24.0
    # A lower average on its own would be a $15.30 stop. The trail stays up.
    gw.pos[C690] = pos(qty=2, cost=18, mark=22)
    w.tick(OPEN)
    live = _stop_of(gw)
    assert live["quantity"] == 2
    assert live["stop_price"] == 24.0
    assert gw.max_working_sells <= 1


def test_trail_skips_baseline_and_bot_positions(tmp_path):
    gw, w, alerts, _bp = live_setup(tmp_path)
    gw.pos = {C712: pos(C712, 1, 1.00, mark=1.00)}
    w.tick(NIGHT)
    gw.pos[C712] = pos(C712, 1, 1.00, mark=5.00)  # baseline, up hard
    gw.pos[C700] = pos(C700, 1, 1.00, mark=3.00)  # Sniper / bot
    gw.bot = {C700: 1.0}
    gw.pos[C690] = pos(C690, 1, 20.00, mark=24.00)  # the owner's new contract
    w.tick(OPEN)
    assert len(gw.placed) == 1
    assert gw.placed[0]["stop_price"] == "22.00"
    assert gw.placed[0]["legs"][0]["strike_price"] == "690.00"
    assert gw.placed[0]["client_order_id"].startswith("ms-")
    assert any(a.startswith("[MANUAL STOP] ") and "TRAIL ON" in a for a in alerts)
    assert gw.max_working_sells <= 1


def test_add_place_retries_then_succeeds(setup):
    """The first place after an add fails; the next attempt, after a fresh open-orders read, lands."""
    gw, w, alerts, _ = setup
    sleeps: list[float] = []
    w._sleep = sleeps.append
    gw.pos[C690] = pos(qty=1, cost=20.00)
    w.tick(OPEN)
    gw.reject = RuntimeError("Webull HTTP 500: place failed")
    gw.open_calls = 0
    gw.pos[C690] = pos(qty=2, cost=18.00)
    w.tick(OPEN)
    assert sleeps == [ms.PLACE_RETRY_BACKOFFS[0]]
    assert gw.open_calls >= 3  # tick read, cancel confirm, and a re-query before the retry
    live = _stop_of(gw)
    assert live["quantity"] == 2.0
    assert live["stop_price"] == 15.30
    assert gw.max_working_sells <= 1
    assert any("STOP CHANGED" in a and "SELL 2" in a for a in alerts)
    assert not any("unprotected" in a.lower() for a in alerts)


def test_add_all_retries_fail_restores_previous_stop(setup):
    """When every new-stop attempt fails, the full quantity is protected at the previous price."""
    gw, w, alerts, _ = setup
    sleeps: list[float] = []
    w._sleep = sleeps.append
    gw.pos[C690] = pos(qty=1, cost=20.00)
    w.tick(OPEN)
    real = gw.place
    attempts = {"new": 0}

    def place(body):
        if body.get("stop_price") == "15.30":
            attempts["new"] += 1
            raise RuntimeError("Webull HTTP 500: place failed")
        return real(body)

    gw.place = place
    gw.pos[C690] = pos(qty=2, cost=18.00)
    w.tick(OPEN)
    assert attempts["new"] == 1 + len(ms.PLACE_RETRY_BACKOFFS)
    assert sleeps == list(ms.PLACE_RETRY_BACKOFFS)
    live = _stop_of(gw)
    assert live["quantity"] == 2.0
    assert live["stop_price"] == 17.0
    assert live["limit_price"] == ms.limit_below(17.0, 0.05)
    assert gw.max_working_sells <= 1
    assert any(a.startswith("[MANUAL STOP · PAPER] ") and "Placed the previous stop again" in a and "SELL 2" in a for a in alerts)
    assert not any("unprotected" in a.lower() for a in alerts)


def test_add_restore_failure_alerts_unprotected_and_retries_next_cycle(setup):
    gw, w, alerts, _ = setup
    clock = _clocked(w)
    sleeps: list[float] = []
    w._sleep = sleeps.append
    gw.pos[C690] = pos(qty=1, cost=20.00)
    w.tick(OPEN)
    real = gw.place

    def place(_body):
        raise RuntimeError("Webull HTTP 500: down")

    gw.place = place
    gw.pos[C690] = pos(qty=2, cost=18.00)
    w.tick(OPEN)
    assert sleeps == list(ms.PLACE_RETRY_BACKOFFS)
    assert _working_ms(gw) == []
    assert gw.max_working_sells <= 1
    assert any(a.startswith("[MANUAL STOP · PAPER] ") and "unprotected" in a.lower() for a in alerts)
    sleeps.clear()
    w.tick(OPEN)  # still inside the one-minute backoff
    assert sleeps == []
    assert _working_ms(gw) == []
    clock["t"] += ms.ERROR_BACKOFF_SEC + 1
    gw.place = real
    w.tick(OPEN)
    live = _stop_of(gw)
    assert live["quantity"] == 2.0
    assert live["stop_price"] == 15.30
    assert gw.max_working_sells <= 1


def test_live_restore_failure_uses_live_alert_tag(tmp_path):
    gw, w, alerts, bp = live_setup(tmp_path)
    bp.write_text(json.dumps({"contracts": []}))
    w._sleep = lambda _s: None
    gw.pos[C690] = pos(qty=1, cost=20.00)
    w.tick(OPEN)

    def place(_body):
        raise RuntimeError("Webull HTTP 500: down")

    gw.place = place
    gw.pos[C690] = pos(qty=2, cost=18.00)
    w.tick(OPEN)
    assert _working_ms(gw) == []
    assert any(a.startswith("[MANUAL STOP] ") and "PAPER" not in a and "unprotected" in a.lower() for a in alerts)
    assert not any(a.startswith("[MANUAL STOP · PAPER]") for a in alerts)


def test_add_place_error_but_order_exists_is_not_duplicated(setup):
    """A place that errors after the order is actually working must not be sent again."""
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=1, cost=20.00)
    w.tick(OPEN)
    real = gw.place
    calls = {"n": 0}

    def place(body):
        calls["n"] += 1
        real(body)
        raise RuntimeError("gateway timeout after accept")

    gw.place = place
    gw.open_calls = 0
    gw.pos[C690] = pos(qty=2, cost=18.00)
    w.tick(OPEN)
    assert calls["n"] == 1
    assert gw.open_calls >= 3
    live = _working_ms(gw)
    assert len(live) == 1
    assert live[0]["quantity"] == 2.0
    assert live[0]["stop_price"] == 15.30
    assert gw.max_working_sells <= 1
    assert any("STOP KEPT" in a and "already working" in a for a in alerts)
    assert not any("unprotected" in a.lower() for a in alerts)
    w.tick(OPEN)
    assert calls["n"] == 1
    assert len(_working_ms(gw)) == 1
    assert gw.max_working_sells <= 1


def test_restore_place_error_but_order_exists_is_not_duplicated(setup):
    """The fallback place can error after the order is live. Do not send another."""
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=1, cost=20.00)
    w.tick(OPEN)
    real = gw.place
    calls = {"n": 0}

    def place(body):
        calls["n"] += 1
        if body.get("stop_price") == "15.30":
            raise RuntimeError("new stop rejected")
        real(body)
        raise RuntimeError("timeout after accept")

    gw.place = place
    gw.pos[C690] = pos(qty=2, cost=18.00)
    w.tick(OPEN)
    assert calls["n"] == 1 + len(ms.PLACE_RETRY_BACKOFFS) + 1
    live = _working_ms(gw)
    assert len(live) == 1
    assert live[0]["quantity"] == 2.0
    assert live[0]["stop_price"] == 17.0
    assert gw.max_working_sells <= 1
    assert any("STOP KEPT" in a and "already working" in a for a in alerts)
    assert not any("unprotected" in a.lower() for a in alerts)
    w.tick(OPEN)
    assert calls["n"] == 1 + len(ms.PLACE_RETRY_BACKOFFS) + 1
    assert len(_working_ms(gw)) == 1
    assert gw.max_working_sells <= 1


def test_retry_does_not_place_when_open_orders_cannot_be_read(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=1, cost=20.00)
    w.tick(OPEN)
    gw.open_calls = 0
    gw.open_orders_fail_after = 2  # the tick read and the cancel confirm succeed; later reads do not
    placed_before = len(gw.placed)

    def place(_body):
        raise RuntimeError("Webull HTTP 500: down")

    gw.place = place
    gw.pos[C690] = pos(qty=2, cost=18.00)
    w.tick(OPEN)
    assert len(gw.placed) == placed_before
    assert _working_ms(gw) == []
    assert gw.max_working_sells <= 1
    assert any("no other sell was sent" in a and "unprotected" in a.lower() for a in alerts)


def test_trail_raise_place_retries_then_succeeds(setup):
    gw, w, alerts, _ = setup
    sleeps: list[float] = []
    w._sleep = sleeps.append
    gw.pos[C690] = pos(cost=20, mark=20)
    w.tick(OPEN)

    def boom(*_a, **_k):
        raise RuntimeError("replace_option unsupported")

    gw.replace = boom
    gw.reject = RuntimeError("Webull HTTP 500: place failed")
    gw.pos[C690] = pos(cost=20, mark=24)
    w.tick(OPEN)
    assert sleeps == [ms.PLACE_RETRY_BACKOFFS[0]]
    live = _stop_of(gw)
    assert live["stop_price"] == 22.0
    assert live["limit_price"] == ms.limit_below(22.0, 0.05)
    assert gw.max_working_sells <= 1
    assert any(a.startswith("[MANUAL STOP · PAPER] ") and "TRAIL ON" in a and "$22.00" in a for a in alerts)
    assert not any("unprotected" in a.lower() for a in alerts)


def test_no_new_stop_after_3pm_but_a_live_one_can_still_rise(setup):
    gw, w, _, _ = setup
    late = datetime(2026, 12, 14, 21, 5, tzinfo=timezone.utc)  # 3:05 PM CT
    gw.pos[C700] = pos(C700, cost=20, mark=30)
    w.tick(late)
    assert gw.placed == []
    gw.pos.pop(C700)
    gw.pos[C690] = pos(cost=20, mark=20)
    w.tick(OPEN)
    assert _stop_of(gw)["stop_price"] == 17.0
    gw.pos[C690] = pos(cost=20, mark=30)
    w.tick(late)
    assert _stop_of(gw)["stop_price"] == 24.0
    assert len(gw.placed) == 1
    assert gw.max_working_sells <= 1
