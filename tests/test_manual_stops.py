"""Manual-trade stop watcher: fake Webull gateway, no network."""

from __future__ import annotations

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
        self.reject: Exception | None = None

    def positions(self):
        return list(self.pos.values())

    def open_orders(self):
        return [dict(o) for o in self.orders.values() if o["status"] in ms.WORKING]

    def order_detail(self, cid):
        o = self.orders.get(cid)
        return dict(o) if o else None

    def place(self, body):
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
        return "OID-" + body["client_order_id"]

    def cancel(self, cid):
        self.cancelled.append(cid)
        self.orders[cid]["status"] = "CANCELLED"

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


def test_fill_alert(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos()
    w.tick(OPEN)
    cid = gw.placed[0]["client_order_id"]
    gw.orders[cid].update(status="FILLED", filled_quantity=1.0, filled_price=16.95)
    gw.pos.pop(C690)
    w.tick(OPEN)
    assert any("STOP FILLED" in a and "$16.95" in a for a in alerts)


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
    w = ms.ManualStopWatcher(gw, mode="observe", state_path=tmp_path / "o.json", notify=alerts.append)
    w.tick(OPEN)
    w.tick(OPEN)
    assert gw.placed == [] and len([a for a in alerts if "would place" in a]) == 1


def test_cheap_position_skipped_with_one_alert(setup):
    gw, w, alerts, _ = setup
    gw.pos[C700] = pos(C700, cost=0.02)
    w.tick(OPEN)
    w.tick(OPEN)
    assert gw.placed == [] and len([a for a in alerts if "too cheap" in a]) == 1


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
