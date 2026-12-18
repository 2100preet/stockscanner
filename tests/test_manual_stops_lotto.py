"""Cheap multi-day lotto skip and house-money runner on the manual stop watcher."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from odte_scanner.trading import manual_stops as ms

OPEN = datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc)  # Mon 10:00 AM CT
TUE = datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc)
FRI = datetime(2026, 12, 18, 16, 0, tzinfo=timezone.utc)
FRI_PREV = datetime(2026, 12, 11, 16, 0, tzinfo=timezone.utc)
C690 = "SPY261218C00690000"  # Fri 12/18, 4 DTE on OPEN
C0 = "SPY261214C00700000"  # Mon 12/14, 0 DTE
C1 = "SPY261215C00700000"  # Tue 12/15, 1 DTE
C2 = "SPY261216C00700000"  # Wed 12/16, 2 DTE
CMON = "SPY261214C00712000"  # Monday expiry, used from prior Friday


def pos(contract=C690, qty=1, cost=0.25, mark=None):
    p = ms.parse_occ_contract(contract)
    row = {
        "contract": contract,
        "symbol": p["symbol"],
        "right": p["right"],
        "expiry": p["expiry"],
        "strike": p["strike"],
        "quantity": float(qty),
        "cost": cost,
    }
    if mark is not None:
        row["mark"] = mark
        row["bid"] = mark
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
        self.max_working_sells = 0

    def positions(self):
        return list(self.pos.values())

    def open_orders(self):
        return [dict(o) for o in self.orders.values() if o["status"] in ms.WORKING]

    def order_detail(self, cid):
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
        p = ms.format_occ_contract(
            body["symbol"], body["legs"][0]["option_expire_date"], body["legs"][0]["option_type"], float(body["legs"][0]["strike_price"])
        )
        self.orders[body["client_order_id"]] = {
            "client_order_id": body["client_order_id"],
            "contract": p,
            "symbol": body["symbol"],
            "side": "SELL",
            "status": "SUBMITTED",
            "order_type": body["order_type"],
            "quantity": float(body["quantity"]),
            "filled_quantity": 0.0,
            "limit_price": float(body["limit_price"]),
            "stop_price": float(body["stop_price"]) if "stop_price" in body else None,
            "filled_price": None,
        }
        self._touch()
        return "OID-" + body["client_order_id"]

    def cancel(self, cid):
        self._touch()
        self.cancelled.append(cid)
        self.orders[cid]["status"] = "CANCELLED"
        self._touch()

    def replace(self, cid, *, stop, limit, quantity):
        order = self.orders[cid]
        order["stop_price"] = float(stop)
        order["limit_price"] = float(limit)
        order["quantity"] = float(quantity)

    def ownership(self):
        if self.manual is not None:
            return "manual", dict(self.manual)
        return "bot", dict(self.bot)


@pytest.fixture
def setup(tmp_path):
    gw = FakeGW()
    alerts: list[str] = []
    w = ms.ManualStopWatcher(gw, mode="paper", state_path=tmp_path / "s.json", notify=alerts.append, sleeper=lambda s: None)
    return gw, w, alerts, tmp_path


def _working(gw):
    return [o for o in gw.orders.values() if o["status"] in ms.WORKING and str(o["client_order_id"]).startswith("ms-")]


def _stops(gw):
    return [o for o in _working(gw) if o["order_type"] == "STOP_LOSS_LIMIT"]


def _limits(gw):
    return [o for o in _working(gw) if o["order_type"] == "LIMIT"]


def _fill_limit(gw, contract, remain_qty, price):
    live = _limits(gw)
    assert len(live) == 1
    order = live[0]
    order["status"] = "FILLED"
    order["filled_quantity"] = order["quantity"]
    order["filled_price"] = price
    gw.pos[contract]["quantity"] = float(remain_qty)
    gw.pos[contract]["mark"] = price
    gw.pos[contract]["bid"] = price


def test_option_dte_counts_chicago_sessions_and_skips_weekends_holidays():
    assert ms.option_dte("2026-12-14", OPEN) == 0
    assert ms.option_dte("2026-12-15", OPEN) == 1
    assert ms.option_dte("2026-12-16", OPEN) == 2
    assert ms.option_dte("2026-12-18", OPEN) == 4
    # Friday into Monday is one session, not three calendar days.
    assert ms.option_dte("2026-12-14", FRI_PREV) == 1
    # Christmas 2026 is a Friday holiday: Thursday 12/24 to Monday 12/28 is 1 DTE.
    thu = datetime(2026, 12, 24, 16, 0, tzinfo=timezone.utc)
    assert ms.option_dte("2026-12-28", thu) == 1
    # Holiday expiry itself is not a counted session.
    assert ms.option_dte("2026-12-25", thu) == 0


def test_runner_keep_qty_matches_examples():
    assert ms.runner_keep_qty(2) == 1
    assert ms.runner_keep_qty(3) == 1
    assert ms.runner_keep_qty(4) == 1
    assert ms.runner_keep_qty(10) == 3  # 2.5 rounds half up to 3
    assert ms.runner_keep_qty(25) == 6
    assert 1 <= ms.runner_keep_qty(2) < 2


def test_lotto_and_runner_env_defaults_and_overrides():
    assert ms.lotto_max_cost({}) == 0.50
    assert ms.lotto_min_dte({}) == 2
    assert ms.lotto_activate_pct({}) == 1.00
    assert ms.lotto_trail_factor({}) == 0.75
    assert ms.runner_enabled({}) is True
    assert ms.runner_min_dte({}) == 2
    assert ms.runner_trigger_pct({}) == 1.00
    assert ms.runner_keep_fraction({}) == 0.25
    env = {
        "MANUAL_STOP_LOTTO_MAX_COST": "0.35",
        "MANUAL_STOP_LOTTO_MIN_DTE": "3",
        "MANUAL_STOP_LOTTO_ACTIVATE_PCT": "1.5",
        "MANUAL_STOP_LOTTO_TRAIL_FACTOR": "0.70",
        "MANUAL_STOP_RUNNER_ENABLED": "false",
        "MANUAL_STOP_RUNNER_MIN_DTE": "3",
        "MANUAL_STOP_RUNNER_TRIGGER_PCT": "0.80",
        "MANUAL_STOP_RUNNER_KEEP_FRACTION": "0.30",
    }
    assert ms.lotto_max_cost(env) == 0.35
    assert ms.lotto_min_dte(env) == 3
    assert ms.lotto_activate_pct(env) == 1.5
    assert ms.lotto_trail_factor(env) == 0.70
    assert ms.runner_enabled(env) is False
    assert ms.runner_min_dte(env) == 3
    assert ms.runner_trigger_pct(env) == 0.80
    assert ms.runner_keep_fraction(env) == 0.30


def test_cheap_multiday_lotto_skips_tight_stop_and_alerts(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=2, cost=0.25, mark=0.25)
    w.tick(OPEN)
    w.tick(OPEN)
    assert gw.placed == []
    assert w.state["stops"][C690]["lotto_mode"] is True
    assert w.state["stops"][C690]["high_water"] == 0.25
    lotto = [a for a in alerts if "LOTTO WATCH" in a]
    assert len(lotto) == 1
    assert lotto[0].startswith("[MANUAL STOP · PAPER] ")
    assert "no tight stop" in lotto[0].lower() or "No tight stop" in lotto[0]
    assert "+100%" in lotto[0]


def test_zero_and_one_dte_keep_existing_initial_stop(setup):
    gw, w, alerts, _ = setup
    gw.pos[C0] = pos(C0, qty=2, cost=0.25, mark=0.25)
    w.tick(OPEN)
    assert len(gw.placed) == 1
    assert gw.placed[0]["order_type"] == "STOP_LOSS_LIMIT"
    assert gw.placed[0]["quantity"] == "2"
    assert not any("LOTTO WATCH" in a for a in alerts)

    gw2 = FakeGW()
    alerts2: list[str] = []
    w2 = ms.ManualStopWatcher(gw2, mode="paper", state_path=setup[3] / "s2.json", notify=alerts2.append, sleeper=lambda s: None)
    gw2.pos[C1] = pos(C1, qty=1, cost=0.25, mark=0.25)
    w2.tick(OPEN)
    assert len(gw2.placed) == 1
    assert gw2.placed[0]["order_type"] == "STOP_LOSS_LIMIT"
    assert not any("LOTTO WATCH" in a for a in alerts2)


def test_normal_priced_multiday_keeps_initial_stop_until_double(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=4, cost=1.20, mark=1.20)
    w.tick(OPEN)
    assert len(_stops(gw)) == 1
    assert _stops(gw)[0]["stop_price"] == ms.stop_prices(1.20)[0]
    gw.pos[C690] = pos(qty=4, cost=1.20, mark=1.80)  # +50%, trail may arm, runner does not
    w.tick(OPEN)
    assert _limits(gw) == []
    assert w.state["stops"][C690].get("runner_mode") is not True
    assert not any("HOUSE MONEY" in a and "sold" in a for a in alerts)


def test_one_lot_lotto_doubling_places_wide_trail(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=1, cost=0.25, mark=0.25)
    w.tick(OPEN)
    assert gw.placed == []
    gw.pos[C690] = pos(qty=1, cost=0.25, mark=0.50)
    w.tick(OPEN)
    live = _stops(gw)
    assert len(live) == 1
    want_stop = ms.trail_stop(0.25, 0.50, arm=1.0, keep=0.75)
    assert want_stop is not None
    assert live[0]["stop_price"] == want_stop
    assert live[0]["limit_price"] == ms.limit_below(want_stop, 0.05)
    assert w.state["stops"][C690]["lotto_trail"] is True
    assert any("TRAIL ON" in a or "STOP PLACED" in a for a in alerts)

    # Pullback does not lower the trail.
    gw.pos[C690] = pos(qty=1, cost=0.25, mark=0.40)
    w.tick(OPEN)
    assert _stops(gw)[0]["stop_price"] == want_stop

    # New high ratchets: 0.80 * 0.75 = 0.60
    gw.pos[C690] = pos(qty=1, cost=0.25, mark=0.80)
    w.tick(OPEN)
    up = ms.trail_stop(0.25, 0.80, arm=1.0, keep=0.75)
    assert _stops(gw)[0]["stop_price"] == up
    assert gw.max_working_sells <= 1


def test_multilot_normal_double_cancels_stop_sells_partial_and_rides(setup):
    gw, w, alerts, tmp = setup
    gw.pos[C690] = pos(qty=10, cost=1.00, mark=1.00)
    w.tick(OPEN)
    stop_cid = _stops(gw)[0]["client_order_id"]
    gw.pos[C690] = pos(qty=10, cost=1.00, mark=2.00)
    w.tick(OPEN)
    assert stop_cid in gw.cancelled
    sells = [b for b in gw.placed if b["order_type"] == "LIMIT"]
    assert len(sells) == 1
    assert sells[0]["quantity"] == "7"  # keep 3 of 10
    assert sells[0]["limit_price"] == "2.00"
    assert sells[0]["side"] == "SELL" and sells[0]["position_intent"] == "SELL_TO_CLOSE"
    assert w.state["stops"][C690]["runner_taken"] is True
    house = [a for a in alerts if "HOUSE MONEY" in a and "sold 7" in a]
    assert len(house) == 1
    assert house[0].startswith("[MANUAL STOP · PAPER] ")
    assert "Kept 3" in house[0]
    assert gw.max_working_sells <= 1

    _fill_limit(gw, C690, remain_qty=3, price=2.00)
    w.tick(OPEN)
    rec = w.state["stops"][C690]
    assert rec["runner_mode"] is True
    assert _stops(gw) == []
    assert _limits(gw) == []
    assert any("riding 3 runner" in a for a in alerts)

    # Restart: carve-out does not fire again, still no tight stop.
    w2 = ms.ManualStopWatcher(gw, mode="paper", state_path=tmp / "s.json", notify=alerts.append, sleeper=lambda s: None)
    w2.tick(OPEN)
    assert [b for b in gw.placed if b["order_type"] == "LIMIT"] == sells
    assert _stops(gw) == []
    assert w2.state["stops"][C690]["runner_mode"] is True


def test_cheap_multilot_lotto_doubling_takes_runner_without_initial_stop(setup):
    gw, w, alerts, _ = setup
    gw.pos[C2] = pos(C2, qty=4, cost=0.20, mark=0.20)
    w.tick(OPEN)
    assert gw.placed == []
    gw.pos[C2] = pos(C2, qty=4, cost=0.20, mark=0.40)
    w.tick(OPEN)
    sells = [b for b in gw.placed if b["order_type"] == "LIMIT"]
    assert len(sells) == 1
    assert sells[0]["quantity"] == "3"  # keep 1 of 4
    assert _stops(gw) == []
    _fill_limit(gw, C2, remain_qty=1, price=0.40)
    w.tick(OPEN)
    assert w.state["stops"][C2]["runner_mode"] is True
    assert _working(gw) == []
    assert any("Kept 1" in a for a in alerts)


def test_runner_rearms_trailing_stop_on_expiration_day(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=4, cost=1.00, mark=1.00)
    w.tick(OPEN)
    gw.pos[C690] = pos(qty=4, cost=1.00, mark=2.00)
    w.tick(OPEN)
    _fill_limit(gw, C690, remain_qty=1, price=2.00)
    w.tick(OPEN)
    assert w.state["stops"][C690]["runner_mode"] is True
    assert _stops(gw) == []

    # Friday is expiration day for C690.
    gw.pos[C690] = pos(qty=1, cost=1.00, mark=2.20)
    w.tick(FRI)
    live = _stops(gw)
    assert len(live) == 1
    assert live[0]["quantity"] == 1.0
    # Existing trail: max(1.00*1.10, 2.20*0.80) = 1.76
    assert live[0]["stop_price"] == 1.76
    assert any("RUNNER EXPIRY" in a for a in alerts)
    assert gw.max_working_sells <= 1


def test_runner_sell_working_is_not_duplicated_across_restart(setup):
    gw, w, alerts, tmp = setup
    gw.pos[C690] = pos(qty=4, cost=1.00, mark=2.00)
    w.tick(OPEN)
    assert len(_limits(gw)) == 1
    cid = _limits(gw)[0]["client_order_id"]
    w2 = ms.ManualStopWatcher(gw, mode="paper", state_path=tmp / "s.json", notify=alerts.append, sleeper=lambda s: None)
    w2.tick(OPEN)
    assert len(_limits(gw)) == 1
    assert _limits(gw)[0]["client_order_id"] == cid
    assert len([b for b in gw.placed if b["order_type"] == "LIMIT"]) == 1
    assert gw.max_working_sells <= 1


def test_runner_place_reject_retries_without_double_sell(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=4, cost=1.00, mark=1.00)
    w.tick(OPEN)
    gw.reject = RuntimeError("Webull HTTP 500: place failed")
    gw.pos[C690] = pos(qty=4, cost=1.00, mark=2.00)
    w.tick(OPEN)
    assert _limits(gw) == []
    assert w.state["stops"][C690]["runner_taken"] is True
    w._clock = lambda: 1_000_000.0
    w.state["stops"][C690]["retry_after"] = 0
    w.tick(OPEN)
    assert len(_limits(gw)) == 1
    assert len([b for b in gw.placed if b["order_type"] == "LIMIT"]) == 1
    w.tick(OPEN)
    assert len(_limits(gw)) == 1
    assert gw.max_working_sells <= 1


def test_runner_place_error_but_order_exists_is_not_duplicated(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=4, cost=1.00, mark=1.00)
    w.tick(OPEN)
    real = gw.place

    def place(body):
        real(body)
        raise RuntimeError("gateway timeout after accept")

    gw.place = place
    gw.pos[C690] = pos(qty=4, cost=1.00, mark=2.00)
    w.tick(OPEN)
    assert len(_limits(gw)) == 1
    assert any("already working" in a for a in alerts)
    w.tick(OPEN)
    assert len(_limits(gw)) == 1
    assert gw.max_working_sells <= 1


def test_partial_fill_does_not_sell_the_runner(setup):
    gw, w, _, _ = setup
    gw.pos[C690] = pos(qty=10, cost=1.00, mark=2.00)
    w.tick(OPEN)
    live = _limits(gw)[0]
    live["status"] = "PARTIAL_FILLED"
    live["filled_quantity"] = 3.0
    gw.pos[C690]["quantity"] = 7.0
    w.tick(OPEN)
    assert len(_limits(gw)) == 1
    assert _limits(gw)[0]["client_order_id"] == live["client_order_id"]
    live["status"] = "FILLED"
    live["filled_quantity"] = 7.0
    gw.pos[C690]["quantity"] = 3.0
    w.tick(OPEN)
    assert w.state["stops"][C690]["runner_mode"] is True
    assert _working(gw) == []


def test_add_to_lotto_before_double_still_skips_stop(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=1, cost=0.25, mark=0.25)
    w.tick(OPEN)
    assert gw.placed == []
    gw.pos[C690] = pos(qty=3, cost=0.22, mark=0.24)
    w.tick(OPEN)
    assert gw.placed == []
    assert w.state["stops"][C690]["lotto_mode"] is True
    gw.pos[C690] = pos(qty=3, cost=0.22, mark=0.44)
    w.tick(OPEN)
    sells = [b for b in gw.placed if b["order_type"] == "LIMIT"]
    assert len(sells) == 1
    assert sells[0]["quantity"] == "2"  # keep 1 of 3
    assert any("HOUSE MONEY" in a for a in alerts)


def test_add_after_runner_does_not_carve_out_again(setup):
    gw, w, _, _ = setup
    gw.pos[C690] = pos(qty=4, cost=1.00, mark=2.00)
    w.tick(OPEN)
    _fill_limit(gw, C690, remain_qty=1, price=2.00)
    w.tick(OPEN)
    assert w.state["stops"][C690]["runner_mode"] is True
    placed_limits = len([b for b in gw.placed if b["order_type"] == "LIMIT"])
    gw.pos[C690] = pos(qty=3, cost=1.10, mark=2.10)
    w.tick(OPEN)
    assert len([b for b in gw.placed if b["order_type"] == "LIMIT"]) == placed_limits
    assert _stops(gw) == []
    assert w.state["stops"][C690]["runner_mode"] is True


def test_one_lot_normal_double_uses_existing_trail_not_runner(setup):
    gw, w, alerts, _ = setup
    gw.pos[C690] = pos(qty=1, cost=2.00, mark=2.00)
    w.tick(OPEN)
    assert len(_stops(gw)) == 1
    gw.pos[C690] = pos(qty=1, cost=2.00, mark=4.00)
    w.tick(OPEN)
    assert _limits(gw) == []
    # Existing trail: max(2*1.10, 4*0.80) = 3.20
    assert _stops(gw)[0]["stop_price"] == 3.20
    assert w.state["stops"][C690].get("runner_mode") is not True
    assert not any("sold" in a and "HOUSE MONEY" in a for a in alerts)


def test_observe_lotto_and_runner_place_nothing(tmp_path):
    gw = FakeGW()
    alerts: list[str] = []
    bp = tmp_path / "baseline.json"
    bp.write_text('{"contracts": []}')
    w = ms.ManualStopWatcher(gw, mode="observe", state_path=tmp_path / "o.json", notify=alerts.append, baseline_path=bp, sleeper=lambda s: None)
    gw.pos[C690] = pos(qty=4, cost=0.25, mark=0.25)
    w.tick(OPEN)
    assert gw.placed == []
    assert any("LOTTO WATCH" in a for a in alerts)
    gw.pos[C690] = pos(qty=4, cost=0.25, mark=0.50)
    w.tick(OPEN)
    assert gw.placed == []
    assert any("would take house-money runner" in a for a in alerts)


def test_runner_disabled_leaves_normal_trail(setup):
    gw, w, alerts, tmp = setup
    w.runner_enabled = False
    gw.pos[C690] = pos(qty=4, cost=1.00, mark=1.00)
    w.tick(OPEN)
    gw.pos[C690] = pos(qty=4, cost=1.00, mark=2.00)
    w.tick(OPEN)
    assert _limits(gw) == []
    assert len(_stops(gw)) == 1
    assert w.state["stops"][C690].get("runner_mode") is not True


def test_live_baseline_still_untouched_for_lotto(tmp_path):
    gw = FakeGW()
    alerts: list[str] = []
    bp = tmp_path / "baseline.json"
    w = ms.ManualStopWatcher(gw, mode="live", state_path=tmp_path / "live.json", notify=alerts.append, baseline_path=bp, sleeper=lambda s: None)
    gw.pos[C690] = pos(qty=4, cost=0.25, mark=0.50)
    w.tick(datetime(2026, 12, 14, 23, 0, tzinfo=timezone.utc))
    w.tick(OPEN)
    assert gw.placed == []
    assert C690 in (w.baseline or set())
