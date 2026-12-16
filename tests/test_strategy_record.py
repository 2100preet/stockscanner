"""Modeled records for desks the Journal does not track.

These tests never touch an order path. A journal file sitting next to the
record must keep its bytes.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from odte_scanner.trading.strategy_record import observe_snapshot, sessions_held

ET = ZoneInfo("America/New_York")


def _at(month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=ET)


def _run(tmp_path, snapshot, when):
    return observe_snapshot(
        snapshot,
        path=tmp_path / "strategy_record.json",
        now=when,
        root=tmp_path,
    )


def _strategy(board, key):
    return next(row for row in board["strategies"] if row["strategy"] == key)


def test_patterns_use_target_and_stop_and_ignore_watches(tmp_path):
    opened = _run(
        tmp_path,
        {
            "chart_patterns": {
                "buy_pattern": [
                    {"action": "BUY_PATTERN", "symbol": "AMD", "pattern": "DOUBLE_BOTTOM", "spot": 100.0, "target": 110.0, "stop": 90.0}
                ],
                "watch": [{"action": "WATCH_PATTERN", "symbol": "NVDA", "pattern": "DOUBLE_BOTTOM", "spot": 50.0}],
            }
        },
        _at(6, 2, 11),
    )
    assert _strategy(opened, "patterns")["open"] == 1
    assert _strategy(opened, "patterns")["trades"] == 0

    won = _run(
        tmp_path,
        {"quotes": {"AMD": {"last": 112.0}}},
        _at(6, 3, 11),
    )
    row = _strategy(won, "patterns")
    assert row["trades"] == 1 and row["wins"] == 1 and row["losses"] == 0
    assert row["pnl_usd"] == 100.0
    assert won["rows"][0]["exit_reason"] == "target"
    assert won["rows"][0]["outcome_kind"] == "modeled"
    assert won["kind"] == "modeled"
    assert "signal_journal" in won["separate_from"]


def test_pattern_short_stop_is_a_loss(tmp_path):
    _run(
        tmp_path,
        {
            "chart_patterns": {
                "short_pattern": [
                    {
                        "action": "SHORT_PATTERN",
                        "symbol": "TSLA",
                        "pattern": "DOUBLE_TOP",
                        "spot": 100.0,
                        "target": 90.0,
                        "stop": 110.0,
                    }
                ]
            }
        },
        _at(6, 2, 11),
    )
    closed = _run(tmp_path, {"quotes": {"TSLA": {"last": 112.0}}}, _at(6, 3, 11))
    row = _strategy(closed, "patterns")
    assert row["losses"] == 1
    assert row["pnl_usd"] == -100.0
    assert closed["rows"][0]["direction"] == "short"


def test_pattern_without_levels_uses_20_session_close(tmp_path):
    _run(
        tmp_path,
        {"chart_patterns": {"buy_pattern": [{"action": "BUY_PATTERN", "symbol": "F", "pattern": "SYMMETRICAL_TRIANGLE", "spot": 20.0}]}},
        _at(1, 5, 11),
    )
    held = sessions_held("2026-01-05T16:00:00+00:00", _at(1, 20, 11))
    assert held < 20
    still = _run(tmp_path, {"quotes": {"F": {"last": 21.0}}}, _at(1, 20, 11))
    assert _strategy(still, "patterns")["open"] == 1
    later = _run(tmp_path, {"quotes": {"F": {"last": 22.0}}}, _at(3, 2, 11))
    assert _strategy(later, "patterns")["trades"] == 1
    assert "20-session" in later["rows"][0]["exit_reason"]


def test_beauty_exits_at_3x_premium_not_the_journal(tmp_path):
    journal = tmp_path / "signal_journal.json"
    journal.write_text('{"cash": 5000, "starting_cash": 5000, "trades": []}', encoding="utf-8")
    before = journal.read_bytes()
    _run(
        tmp_path,
        {
            "beauty_monthly": {
                "buy_beauty": [
                    {
                        "action": "BUY_BEAUTY",
                        "symbol": "AMD",
                        "ask": 2.0,
                        "contract": "AMD260717C00200000",
                        "expiry": "2026-07-17",
                        "target_premium_mult": 3.0,
                    }
                ]
            }
        },
        _at(6, 2, 11),
    )
    closed = _run(
        tmp_path,
        {"beauty_monthly": {"watch": [{"symbol": "AMD", "contract": "AMD260717C00200000", "bid": 6.5}]}},
        _at(6, 10, 11),
    )
    row = _strategy(closed, "beauty")
    assert row["wins"] == 1
    assert row["pnl_usd"] == 450.0  # (6.50 - 2.00) * 100
    assert closed["rows"][0]["exit_reason"] == "3× premium"
    assert journal.read_bytes() == before


def test_beauty_expiry_without_a_bid_is_unpriced(tmp_path):
    _run(
        tmp_path,
        {
            "beauty_monthly": {
                "buy_beauty": [
                    {"action": "BUY_BEAUTY", "symbol": "MU", "ask": 1.5, "contract": "MU260501C00100000", "expiry": "2026-05-01"}
                ]
            }
        },
        _at(4, 2, 11),
    )
    closed = _run(tmp_path, {}, _at(5, 4, 16))
    row = _strategy(closed, "beauty")
    assert row["unpriced"] == 1
    assert row["wins"] == 0 and row["losses"] == 0
    assert row["pnl_usd"] == 0.0


def test_swing_stop_target_and_42_session_window(tmp_path):
    card = {"symbol": "AVGO", "quality": False, "entry": 100.0, "last_price": 100.0, "target": 130.0, "stop": 80.0}
    _run(tmp_path, {"action_cards": {"swing_quality": [card]}}, _at(1, 5, 16))
    assert _strategy(_run(tmp_path, {"quotes": {"AVGO": {"last": 100.0}}}, _at(1, 6, 16)), "swing")["signals"] == 1
    stopped = _run(tmp_path, {"quotes": {"AVGO": {"last": 79.0}}}, _at(1, 8, 16))
    assert _strategy(stopped, "swing")["losses"] == 1
    assert stopped["rows"][0]["exit_reason"] == "stop"
    assert stopped["rows"][0]["pnl_usd"] == -200.0

    # A second name rides the 42-session window instead of a level.
    _run(
        tmp_path,
        {"action_cards": {"swing_quality": [{"symbol": "CAT", "quality": True, "entry": 200.0, "target": 260.0, "stop": 160.0}]}},
        _at(1, 5, 16),
    )
    mid = _run(tmp_path, {"quotes": {"CAT": {"last": 210.0}}}, _at(1, 20, 16))
    assert _strategy(mid, "swing")["open"] == 1
    done = _run(tmp_path, {"quotes": {"CAT": {"last": 210.0}}}, _at(3, 16, 16))
    cat = next(row for row in done["rows"] if row["symbol"] == "CAT")
    assert cat["status"] == "closed"
    assert cat["exit_reason"] == "42-session close"
    assert cat["pnl_usd"] == 50.0


def test_horizon_only_non_quality_swing_is_not_a_signal(tmp_path):
    board = _run(
        tmp_path,
        {"horizons": {"swing": [{"symbol": "ZZZ", "quality": False, "last_price": 10.0, "entry": 10.0, "target": 12.0, "stop": 9.0}]}},
        _at(6, 2, 11),
    )
    assert _strategy(board, "swing")["signals"] == 0


def test_ml6_uses_its_exit_thresholds_and_does_not_invent_a_tape_fill(tmp_path):
    _run(
        tmp_path,
        {
            "ml6": {
                "actions": {
                    "buy_now": [
                        {
                            "action": "BUY_NOW",
                            "desk": "ml6",
                            "symbol": "NBIS",
                            "ask": 1.0,
                            "contract": "NBIS260116C00050000",
                            "expiry": "2026-01-16",
                        }
                    ]
                }
            }
        },
        _at(1, 6, 11),
    )
    no_bid = _run(tmp_path, {"quotes": {"NBIS": {"mom_5m_pct": -1.4, "session_change_pct": -4.0}}}, _at(1, 6, 12))
    assert _strategy(no_bid, "ml6")["open"] == 1
    stopped = _run(
        tmp_path,
        {"ml6": {"actions": {"hold": [{"symbol": "NBIS", "contract": "NBIS260116C00050000", "bid": 0.55}]}}},
        _at(1, 6, 13),
    )
    assert _strategy(stopped, "ml6")["losses"] == 1
    assert stopped["rows"][0]["exit_reason"] == "stop −40%"
    assert stopped["rows"][0]["pnl_usd"] == -45.0


def test_ml6_take_profit(tmp_path):
    _run(
        tmp_path,
        {"ml6": {"actions": {"buy_now": [{"action": "BUY_NOW", "desk": "ml6", "symbol": "CRWV", "ask": 2.0, "contract": "C1"}]}}},
        _at(1, 6, 11),
    )
    won = _run(tmp_path, {"ml6": {"actions": {"hold": [{"symbol": "CRWV", "contract": "C1", "bid": 3.7}]}}}, _at(1, 7, 11))
    assert _strategy(won, "ml6")["wins"] == 1
    assert won["rows"][0]["pnl_usd"] == 170.0
    assert won["rows"][0]["exit_reason"] == "take profit +80%"


def test_power_hour_ignores_prep_and_flattens_at_1545(tmp_path):
    prep = _run(
        tmp_path,
        {"power_hour": {"session_phase": "prep", "long": [{"action": "LONG", "symbol": "NVDA", "session_phase": "prep", "last": 100.0, "stop": 98.0}]}},
        _at(6, 2, 14, 40),
    )
    assert _strategy(prep, "power_hour")["signals"] == 0
    _run(
        tmp_path,
        {"power_hour": {"session_phase": "power_hour", "long": [{"action": "LONG", "symbol": "NVDA", "session_phase": "power_hour", "last": 100.0, "stop": 98.0}]}},
        _at(6, 2, 15, 10),
    )
    flat = _run(tmp_path, {"quotes": {"NVDA": {"last": 101.0}}}, _at(6, 2, 15, 50))
    assert _strategy(flat, "power_hour")["wins"] == 1
    assert flat["rows"][0]["exit_reason"] == "15:45 ET flatten"
    assert flat["rows"][0]["pnl_usd"] == 10.0


def test_power_hour_stop(tmp_path):
    _run(
        tmp_path,
        {"power_hour": {"session_phase": "power_hour", "short": [{"action": "SHORT", "symbol": "TSLA", "session_phase": "power_hour", "last": 200.0, "stop": 203.0}]}},
        _at(6, 2, 15, 5),
    )
    closed = _run(tmp_path, {"quotes": {"TSLA": {"last": 204.0}}}, _at(6, 2, 15, 20))
    assert closed["rows"][0]["exit_reason"] == "stop"
    assert closed["rows"][0]["pnl_usd"] == -15.0


def test_lottery_v2_ladder_and_no_early_last_print(tmp_path):
    ticket = {
        "action": "LOG",
        "symbol": "AMD",
        "ask": 0.10,
        "contract": "AMD260602C00100000",
        "contracts": 1,
        "expiry": "2026-06-02",
    }
    early = _run(tmp_path, {"lottery_v2": {"tickets": [{**ticket, "bid": 0.20}]}}, _at(6, 2, 11))
    assert _strategy(early, "lottery_v2")["open"] == 1
    half = _run(tmp_path, {"lottery_v2": {"tickets": [{**ticket, "bid": 0.55}]}}, _at(6, 2, 12))
    assert _strategy(half, "lottery_v2")["open"] == 1
    done = _run(tmp_path, {"lottery_v2": {"tickets": [{**ticket, "bid": 0.20}]}}, _at(6, 2, 13))
    assert done["rows"][0]["exit_reason"] == "50% giveback from peak"
    assert done["rows"][0]["pnl_usd"] == 27.5


def test_lottery_v2_time_exit(tmp_path):
    _run(
        tmp_path,
        {"lottery_v2": {"tickets": [{"action": "LOG", "symbol": "QQQ", "ask": 0.20, "contract": "Q", "contracts": 2}]}},
        _at(6, 2, 10),
    )
    closed = _run(tmp_path, {"lottery_v2": {"tickets": [{"action": "LOG", "symbol": "QQQ", "contract": "Q", "bid": 0.05}]}}, _at(6, 2, 15, 50))
    assert closed["rows"][0]["exit_reason"] == "15:45 ET time exit"
    assert closed["rows"][0]["pnl_usd"] == -30.0  # (0.05 - 0.20) * 100 * 2


def test_levels_next_target_and_support(tmp_path):
    _run(
        tmp_path,
        {"level_watch": {"buy_level": [{"action": "BUY_LEVEL", "symbol": "CAT", "spot": 100.0, "support": 90.0, "targets": [80.0, 112.0]}]}},
        _at(6, 2, 11),
    )
    won = _run(tmp_path, {"quotes": {"CAT": {"last": 113.0}}}, _at(6, 4, 11))
    assert won["rows"][0]["exit"] == 112.0
    assert won["rows"][0]["exit_reason"] == "target"
    _run(
        tmp_path,
        {"level_watch": {"buy_level": [{"action": "BUY_LEVEL", "symbol": "DELL", "spot": 50.0, "support": 48.0, "targets": [60.0]}]}},
        _at(6, 2, 11),
    )
    lost = _run(tmp_path, {"quotes": {"DELL": {"last": 46.0}}}, _at(6, 3, 11))
    dell = next(row for row in lost["rows"] if row["symbol"] == "DELL")
    assert dell["exit_reason"] == "support lost"
    assert dell["pnl_usd"] == -40.0


def test_chase_has_no_exit_until_the_0dte_flatten(tmp_path):
    ticket = {"action": "BUY_RISKY", "symbol": "PLTR", "ask": 0.40, "contract": "PLTR1"}
    early = _run(tmp_path, {"chase_radar": {"buy_risky": [ticket]}}, _at(6, 2, 12))
    assert _strategy(early, "chase")["open"] == 1
    closed = _run(tmp_path, {"chase_radar": {"buy_risky": [{**ticket, "bid": 0.70}]}}, _at(6, 2, 15, 46))
    assert closed["rows"][0]["exit_reason"] == "15:45 ET flatten"
    assert closed["rows"][0]["pnl_usd"] == 30.0


def test_recording_twice_does_not_double_a_signal(tmp_path):
    snap = {"chart_patterns": {"buy_pattern": [{"action": "BUY_PATTERN", "symbol": "MU", "pattern": "ASCENDING_TRIANGLE", "spot": 40.0, "target": 48.0, "stop": 37.0}]}}
    _run(tmp_path, snap, _at(6, 2, 11))
    again = _run(tmp_path, snap, _at(6, 2, 11, 5))
    assert _strategy(again, "patterns")["signals"] == 1
    assert _strategy(again, "patterns")["open"] == 1


def test_backfill_imports_saved_lottery_without_inventing_pnl(tmp_path):
    out = tmp_path / "outputs"
    out.mkdir()
    log = out / "lottery_v2_log.json"
    log.write_text(
        '[{"action": "LOG", "symbol": "IWM", "ask": 0.15, "contract": "IWM1", "contracts": 1, "session_date": "2026-01-02", "logged_at": "2026-01-02T15:10:00+00:00"}]',
        encoding="utf-8",
    )
    board = _run(tmp_path, {}, _at(6, 2, 11))
    row = _strategy(board, "lottery_v2")
    assert row["signals"] == 1
    assert row["unpriced"] == 1
    assert row["wins"] == 0 and row["pnl_usd"] == 0.0
    assert board["backfill"]["imported"] == 1
    assert board["backfill"]["oldest"] == "2026-01-02"


def test_active_signal_stamps_are_priced_once_from_the_live_card(tmp_path):
    out = tmp_path / "outputs"
    out.mkdir()
    beauty_stamp = "2026-06-02T15:00:00+00:00"
    level_stamp = "2026-06-02T15:05:00+00:00"
    (out / "beauty_signal_times.json").write_text(
        "{"
        f'"AMD:BUY_BEAUTY:AMD1": {{"symbol": "AMD", "action": "BUY_BEAUTY", "contract": "AMD1", "signaled_at": "{beauty_stamp}"}},'
        f'"MU:BUY_BEAUTY:MU1": {{"symbol": "MU", "action": "BUY_BEAUTY", "contract": "MU1", "signaled_at": "2026-03-02T15:00:00+00:00"}}'
        "}",
        encoding="utf-8",
    )
    (out / "level_signal_times.json").write_text(
        "{"
        f'"CAT:BUY_LEVEL": {{"symbol": "CAT", "action": "BUY_LEVEL", "signaled_at": "{level_stamp}"}}'
        "}",
        encoding="utf-8",
    )
    board = _run(
        tmp_path,
        {
            "beauty_monthly": {
                "buy_beauty": [
                    {
                        "action": "BUY_BEAUTY",
                        "symbol": "AMD",
                        "ask": 3.5,
                        "contract": "AMD1",
                        "expiry": "2026-07-17",
                        "signaled_at": beauty_stamp,
                    }
                ]
            },
            "level_watch": {
                "buy_level": [
                    {
                        "action": "BUY_LEVEL",
                        "symbol": "CAT",
                        "spot": 300.0,
                        "support": 280.0,
                        "targets": [340.0],
                        "signaled_at": level_stamp,
                    }
                ]
            },
        },
        _at(6, 2, 11),
    )
    assert _strategy(board, "beauty")["signals"] == 2
    assert _strategy(board, "beauty")["unpriced"] == 1
    assert _strategy(board, "beauty")["open"] == 1
    amd = next(row for row in _signals(board, "beauty") if row["symbol"] == "AMD")
    assert amd["entry"] == 3.5
    assert amd["status"] == "open"
    assert _strategy(board, "levels")["signals"] == 1
    assert _strategy(board, "levels")["unpriced"] == 0
    cat = _signals(board, "levels")[0]
    assert cat["entry"] == 300.0
    assert cat["anchor"] == "breakout"
    assert cat["status"] == "open"


def test_an_existing_level_archive_is_adopted_by_the_live_card(tmp_path):
    import json

    stamp = "2026-06-02T15:05:00+00:00"
    (tmp_path / "strategy_record.json").write_text(
        json.dumps(
            {
                "version": 1,
                "kind": "modeled",
                "backfill": {"imported": 1, "note": "already imported"},
                "rows": [
                    {
                        "id": f"levels|CAT|BUY_LEVEL|long|{stamp}|archive",
                        "strategy": "levels",
                        "strategy_label": "Levels",
                        "symbol": "CAT",
                        "direction": "long",
                        "anchor": "BUY_LEVEL",
                        "status": "closed",
                        "outcome_kind": "modeled",
                        "basis": "underlying",
                        "entry": None,
                        "entry_at": stamp,
                        "exit_reason": "saved signal had no entry price to settle",
                        "pnl_usd": None,
                        "win": None,
                        "source": "backfill",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    board = _run(
        tmp_path,
        {
            "level_watch": {
                "buy_level": [
                    {
                        "action": "BUY_LEVEL",
                        "symbol": "CAT",
                        "spot": 833.0,
                        "support": 784.0,
                        "targets": [887.0],
                        "signaled_at": stamp,
                    }
                ]
            }
        },
        _at(6, 2, 11),
    )
    assert _strategy(board, "levels")["signals"] == 1
    assert _strategy(board, "levels")["unpriced"] == 0
    cat = _signals(board, "levels")[0]
    assert cat["entry"] == 833.0
    assert cat["anchor"] == "breakout"
    assert cat["status"] == "open"
    assert cat["id"].endswith("|archive")


def test_backfill_keeps_a_price_less_signal_stamp_unpriced(tmp_path):
    out = tmp_path / "outputs"
    out.mkdir()
    (out / "beauty_signal_times.json").write_text(
        '{"AMD:BUY_BEAUTY:OCC": {"symbol": "AMD", "action": "BUY_BEAUTY", "contract": "OCC", "signaled_at": "2026-03-02T15:00:00+00:00"}}',
        encoding="utf-8",
    )
    board = _run(tmp_path, {}, _at(6, 2, 11))
    row = _strategy(board, "beauty")
    assert row["signals"] == 1
    assert row["unpriced"] == 1
    assert row["pnl_usd"] == 0.0
    assert board["backfill"]["oldest"] == "2026-03-02"


def _signals(board, key):
    return [row for row in board["rows"] if row.get("strategy") == key]


def test_closed_pattern_is_not_recorded_again_while_it_stays_on_the_board(tmp_path):
    card = {"action": "BUY_PATTERN", "symbol": "AMD", "pattern": "DOUBLE_BOTTOM", "spot": 100.0, "target": 110.0, "stop": 90.0}
    _run(tmp_path, {"chart_patterns": {"buy_pattern": [card]}}, _at(6, 2, 11))
    closed = _run(
        tmp_path,
        {"chart_patterns": {"buy_pattern": [{**card, "spot": 112.0}]}, "quotes": {"AMD": {"last": 112.0}}},
        _at(6, 3, 11),
    )
    assert _strategy(closed, "patterns")["signals"] == 1
    assert _strategy(closed, "patterns")["trades"] == 1
    again = _run(
        tmp_path,
        {"chart_patterns": {"buy_pattern": [{**card, "spot": 113.0}]}, "quotes": {"AMD": {"last": 113.0}}},
        _at(6, 4, 11),
    )
    assert _strategy(again, "patterns")["signals"] == 1
    assert len(_signals(again, "patterns")) == 1


def test_closed_swing_is_not_recorded_again_while_the_card_stays(tmp_path):
    card = {"symbol": "AVGO", "quality": True, "entry": 100.0, "last_price": 100.0, "target": 130.0, "stop": 80.0}
    _run(tmp_path, {"action_cards": {"swing_quality": [card]}}, _at(1, 5, 16))
    closed = _run(
        tmp_path,
        {"action_cards": {"swing_quality": [{**card, "last_price": 79.0}]}, "quotes": {"AVGO": {"last": 79.0}}},
        _at(1, 6, 16),
    )
    assert _strategy(closed, "swing")["signals"] == 1
    assert closed["rows"][0]["exit_reason"] == "stop"
    still = _run(
        tmp_path,
        {"action_cards": {"swing_quality": [card]}, "quotes": {"AVGO": {"last": 81.0}}},
        _at(1, 7, 16),
    )
    assert _strategy(still, "swing")["signals"] == 1


def test_closed_lottery_chase_and_power_hour_stay_one_signal_on_the_same_card(tmp_path):
    lottery = {"action": "LOG", "symbol": "QQQ", "ask": 0.20, "bid": 0.22, "contract": "Q"}
    _run(tmp_path, {"lottery_v2": {"tickets": [lottery]}}, _at(6, 2, 11))
    closed_lot = _run(tmp_path, {"lottery_v2": {"tickets": [lottery]}}, _at(6, 2, 15, 50))
    assert _strategy(closed_lot, "lottery_v2")["signals"] == 1
    assert closed_lot["rows"][0]["status"] == "closed"
    again_lot = _run(tmp_path, {"lottery_v2": {"tickets": [{**lottery, "logged_at": "2026-06-02T20:00:00+00:00"}]}}, _at(6, 2, 15, 55))
    assert _strategy(again_lot, "lottery_v2")["signals"] == 1

    chase = {"action": "BUY_RISKY", "symbol": "PLTR", "ask": 0.40, "bid": 0.42, "contract": "PLTR1"}
    _run(tmp_path, {"chase_radar": {"buy_risky": [chase]}}, _at(6, 2, 12))
    _run(tmp_path, {"chase_radar": {"buy_risky": [chase]}}, _at(6, 2, 15, 46))
    again_chase = _run(tmp_path, {"chase_radar": {"buy_risky": [chase]}}, _at(6, 2, 15, 55))
    assert _strategy(again_chase, "chase")["signals"] == 1

    long_row = {"action": "LONG", "symbol": "NVDA", "session_phase": "power_hour", "last": 100.0, "stop": 98.0, "signaled_at": "2026-06-02T19:10:00+00:00"}
    board = {"power_hour": {"session_phase": "power_hour", "long": [long_row]}}
    _run(tmp_path, board, _at(6, 2, 15, 10))
    later = {**long_row, "last": 101.0, "signaled_at": "2026-06-02T19:50:00+00:00"}
    closed_ph = _run(
        tmp_path,
        {"power_hour": {"session_phase": "power_hour", "long": [later]}, "quotes": {"NVDA": {"last": 101.0}}},
        _at(6, 2, 15, 50),
    )
    assert _strategy(closed_ph, "power_hour")["signals"] == 1
    assert closed_ph["rows"][0]["exit_reason"] == "15:45 ET flatten"
    newest = {**long_row, "last": 102.0, "signaled_at": "2026-06-02T19:55:00+00:00"}
    still_ph = _run(tmp_path, {"power_hour": {"session_phase": "power_hour", "long": [newest]}}, _at(6, 2, 15, 55))
    assert _strategy(still_ph, "power_hour")["signals"] == 1


def test_a_signal_that_leaves_and_returns_is_a_new_trade(tmp_path):
    card = {"action": "BUY_PATTERN", "symbol": "MU", "pattern": "ASCENDING_TRIANGLE", "spot": 40.0, "target": 48.0, "stop": 37.0}
    _run(tmp_path, {"chart_patterns": {"buy_pattern": [card]}}, _at(6, 2, 11))
    # A healthy board with the card absent. A missing key would not count as leaving.
    _run(tmp_path, {"chart_patterns": {"buy_pattern": [], "short_pattern": []}}, _at(6, 3, 11))
    returned = _run(tmp_path, {"chart_patterns": {"buy_pattern": [card]}}, _at(6, 4, 11))
    assert _strategy(returned, "patterns")["signals"] == 2
    assert _strategy(returned, "patterns")["open"] == 2

    # Day-scoped: absent for part of the session is still the same trade.
    # The next session date is a new trade.
    first = {"action": "LONG", "symbol": "NVDA", "session_phase": "power_hour", "last": 100.0, "stop": 90.0, "signaled_at": "2026-06-02T19:10:00+00:00"}
    _run(tmp_path, {"power_hour": {"session_phase": "power_hour", "long": [first]}}, _at(6, 2, 15, 10))
    _run(tmp_path, {"power_hour": {"session_phase": "power_hour", "long": []}}, _at(6, 2, 15, 20))
    back = _run(
        tmp_path,
        {"power_hour": {"session_phase": "power_hour", "long": [{**first, "signaled_at": "2026-06-02T19:30:00+00:00"}]}},
        _at(6, 2, 15, 30),
    )
    assert _strategy(back, "power_hour")["signals"] == 1
    nxt = _run(
        tmp_path,
        {"power_hour": {"session_phase": "power_hour", "long": [{**first, "signaled_at": "2026-06-03T19:10:00+00:00"}]}},
        _at(6, 3, 15, 10),
    )
    assert _strategy(nxt, "power_hour")["signals"] == 2


def test_a_failed_or_missing_board_does_not_end_the_signal(tmp_path):
    card = {"action": "BUY_PATTERN", "symbol": "AMD", "pattern": "DOUBLE_BOTTOM", "spot": 100.0, "target": 120.0, "stop": 90.0}
    _run(tmp_path, {"chart_patterns": {"buy_pattern": [card]}}, _at(6, 2, 11))
    failed = _run(
        tmp_path,
        {"chart_patterns": {"error": "yahoo down", "buy_pattern": [], "short_pattern": [], "note": "Chart patterns temporarily unavailable."}},
        _at(6, 3, 11),
    )
    assert _strategy(failed, "patterns")["signals"] == 1
    missing = _run(tmp_path, {}, _at(6, 4, 11))
    assert _strategy(missing, "patterns")["signals"] == 1
    back = _run(tmp_path, {"chart_patterns": {"buy_pattern": [card]}}, _at(6, 5, 11))
    assert _strategy(back, "patterns")["signals"] == 1
    assert _strategy(back, "patterns")["open"] == 1


def test_swing_uses_uncapped_horizon_rows(tmp_path):
    shown = {"symbol": "AVGO", "quality": True, "entry": 100.0, "last_price": 100.0, "target": 140.0, "stop": 80.0}
    capped = {"symbol": "CAT", "quality": True, "entry": 200.0, "last_price": 200.0, "target": 260.0, "stop": 160.0}
    noise = {"symbol": "ZZZ", "quality": False, "entry": 10.0, "last_price": 10.0, "target": 12.0, "stop": 9.0}
    first = _run(
        tmp_path,
        {"horizons": {"swing": [shown, capped, noise]}, "action_cards": {"swing_quality": [shown]}},
        _at(1, 5, 16),
    )
    assert _strategy(first, "swing")["signals"] == 2
    # Still on the uncapped list, still dropped from the 12-card display.
    again = _run(
        tmp_path,
        {"horizons": {"swing": [shown, capped, noise]}, "action_cards": {"swing_quality": [shown]}},
        _at(1, 6, 16),
    )
    assert _strategy(again, "swing")["signals"] == 2
    # A healthy uncapped list that drops CAT, then CAT comes back, is a new trade.
    _run(tmp_path, {"horizons": {"swing": [shown]}}, _at(1, 7, 16))
    returned = _run(tmp_path, {"horizons": {"swing": [shown, capped]}}, _at(1, 8, 16))
    assert _strategy(returned, "swing")["signals"] == 3


def test_lottery_ticket_missing_from_the_top_three_is_still_one_trade(tmp_path):
    ticket = {"action": "LOG", "symbol": "IWM", "ask": 0.15, "contract": "IWM1", "contracts": 1}
    _run(tmp_path, {"lottery_v2": {"tickets": [ticket]}}, _at(6, 2, 10))
    # Overflow is rewritten to SKIP, so the LOG list no longer contains it.
    skipped = {**ticket, "action": "SKIP"}
    mid = _run(tmp_path, {"lottery_v2": {"tickets": [skipped]}}, _at(6, 2, 12))
    assert _strategy(mid, "lottery_v2")["signals"] == 1
    back = _run(tmp_path, {"lottery_v2": {"tickets": [ticket]}}, _at(6, 2, 14))
    assert _strategy(back, "lottery_v2")["signals"] == 1
    nxt = _run(tmp_path, {"lottery_v2": {"tickets": [ticket]}}, _at(6, 3, 10))
    assert _strategy(nxt, "lottery_v2")["signals"] == 2


def test_closed_backfill_still_holds_the_live_card(tmp_path):
    out = tmp_path / "outputs"
    out.mkdir()
    card = {"action": "BUY_PATTERN", "symbol": "AMD", "pattern": "DOUBLE_BOTTOM", "spot": 100.0, "target": 110.0, "stop": 90.0}
    payload = {
        "generated_at": "2025-10-01T16:00:00+00:00",
        "chart_patterns": {"buy_pattern": [card], "short_pattern": []},
    }
    (out / "last_api_snapshot.json").write_text(__import__("json").dumps(payload), encoding="utf-8")
    board = _run(tmp_path, {"chart_patterns": {"buy_pattern": [card]}}, _at(6, 2, 11))
    assert _strategy(board, "patterns")["signals"] == 1
    assert board["rows"][0]["source"] == "backfill"
    assert board["rows"][0]["status"] == "closed"


def test_option_off_the_board_settles_at_the_last_bid(tmp_path):
    _run(
        tmp_path,
        {"lottery_v2": {"tickets": [{"action": "LOG", "symbol": "IWM", "ask": 0.10, "bid": 0.25, "contract": "IWM1"}]}},
        _at(6, 2, 11),
    )
    flat = _run(tmp_path, {}, _at(6, 2, 15, 50))
    lot = _signals(flat, "lottery_v2")
    assert len(lot) == 1
    assert lot[0]["status"] == "closed"
    assert lot[0]["exit_reason"] == "15:45 ET time exit"
    assert lot[0]["pnl_usd"] == 15.0

    _run(
        tmp_path,
        {"chase_radar": {"buy_risky": [{"action": "BUY_RISKY", "symbol": "AMD", "ask": 0.30, "bid": 0.45, "contract": "AMD1"}]}},
        _at(6, 2, 12),
    )
    chase = _run(tmp_path, {}, _at(6, 2, 15, 50))
    ch = _signals(chase, "chase")
    assert len(ch) == 1 and ch[0]["status"] == "closed" and ch[0]["pnl_usd"] == 15.0

    _run(
        tmp_path,
        {
            "beauty_monthly": {
                "buy_beauty": [
                    {"action": "BUY_BEAUTY", "symbol": "MU", "ask": 2.0, "bid": 2.4, "contract": "MU1", "expiry": "2026-06-10", "signaled_at": "2026-06-02T15:00:00+00:00"}
                ]
            }
        },
        _at(6, 2, 11),
    )
    _run(tmp_path, {}, _at(6, 3, 11))
    beauty = _run(tmp_path, {}, _at(6, 11, 11))
    bu = _signals(beauty, "beauty")
    assert len(bu) == 1
    assert bu[0]["status"] == "closed"
    assert bu[0]["exit_reason"] == "expiry, last bid"
    assert bu[0]["pnl_usd"] == 40.0

    _run(
        tmp_path,
        {
            "ml6": {
                "actions": {
                    "buy_now": [
                        {
                            "action": "BUY_NOW",
                            "desk": "ml6",
                            "symbol": "NBIS",
                            "ask": 1.0,
                            "bid": 1.2,
                            "contract": "NBIS1",
                            "expiry": "2026-01-09",
                            "signaled_at": "2026-01-06T16:00:00+00:00",
                        }
                    ]
                }
            }
        },
        _at(1, 6, 11),
    )
    _run(tmp_path, {}, _at(1, 7, 11))
    ml6 = _run(tmp_path, {}, _at(1, 12, 11))
    mx = _signals(ml6, "ml6")
    assert len(mx) == 1
    assert mx[0]["status"] == "closed"
    assert mx[0]["exit_reason"] == "expiry, last bid"
    assert mx[0]["pnl_usd"] == 20.0


def test_a_new_sticky_stamp_is_a_new_beauty_trade(tmp_path):
    first = {"action": "BUY_BEAUTY", "symbol": "AMD", "ask": 2.0, "contract": "AMD1", "expiry": "2026-07-17", "signaled_at": "2026-06-02T15:00:00+00:00"}
    _run(tmp_path, {"beauty_monthly": {"buy_beauty": [first]}}, _at(6, 2, 11))
    _run(tmp_path, {"beauty_monthly": {"buy_beauty": [first]}}, _at(6, 3, 11))
    changed = _run(
        tmp_path,
        {"beauty_monthly": {"buy_beauty": [{**first, "signaled_at": "2026-06-10T15:00:00+00:00", "ask": 2.4}]}},
        _at(6, 10, 11),
    )
    assert _strategy(changed, "beauty")["signals"] == 2


def test_page_shows_the_modeled_record_beside_the_journal():
    from odte_scanner.ui import PAGE

    assert "Modeled strategy record" in PAGE
    assert 'data-modeled-strategy="patterns"' in PAGE
    assert 'data-modeled-strategy="beauty"' in PAGE
    assert 'data-modeled-strategy="swing"' in PAGE
    assert 'data-modeled-strategy="ml6"' in PAGE
    assert 'data-modeled-strategy="power_hour"' in PAGE
    assert 'data-modeled-strategy="lottery_v2"' in PAGE
    assert "renderStrategyRecord" in PAGE
    assert "not added" in PAGE.lower() or "Not added" in PAGE or "not added to the paper-journal" in PAGE
