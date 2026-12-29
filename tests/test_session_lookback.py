"""Holiday rollover lookback, frozen seats, and modeled exit labels."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from odte_scanner.alerts.exits import collect_exit_alerts, dispatch_exit_alerts, format_exit_alert
from odte_scanner.data import tradier as tr
from odte_scanner.market.sessions import (
    exit_alert_session_open,
    lookback_start_for,
    session_lookback_start,
    signal_session_day,
)
from odte_scanner.signals.sniper_board import build_sniper_board
from odte_scanner.time_cst import CT
from tests.test_sniper import _call_day, _put_day

ET = ZoneInfo("America/New_York")


def test_lookback_keeps_dec_24_after_christmas_and_midnight_et():
    """Dec 28 11:01 PM CT is already Dec 29 in New York. Dec 24 must stay."""
    during = datetime(2026, 12, 28, 10, 30, tzinfo=CT)
    after_close = datetime(2026, 12, 28, 23, 1, 40, tzinfo=CT)
    after_midnight_et = datetime(2026, 12, 29, 0, 1, 40, tzinfo=ET)

    assert signal_session_day(during).isoformat() == "2026-12-28"
    assert signal_session_day(after_close).isoformat() == "2026-12-28"
    assert signal_session_day(after_midnight_et).isoformat() == "2026-12-28"

    start_during = lookback_start_for(during, sessions=5)
    start_late = lookback_start_for(after_close, sessions=5)
    start_midnight = lookback_start_for(after_midnight_et, sessions=5)
    assert start_during == start_late == start_midnight
    assert start_during.isoformat() == "2026-12-21"
    assert session_lookback_start(signal_session_day(after_close), 5).isoformat() == "2026-12-21"

    # Pre-fix calendar math from the Eastern date dropped Dec 24 at midnight.
    assert (after_midnight_et.date() - timedelta(days=4)).isoformat() == "2026-12-25"


def test_thanksgiving_lookback_skips_the_holiday_session():
    friday = datetime(2026, 11, 27, 10, 30, tzinfo=CT)
    saturday_midnight_et = datetime(2026, 11, 28, 0, 5, tzinfo=ET)
    assert signal_session_day(friday).isoformat() == "2026-11-27"
    assert signal_session_day(saturday_midnight_et).isoformat() == "2026-11-27"
    assert lookback_start_for(friday, sessions=5) == lookback_start_for(saturday_midnight_et, sessions=5)
    assert lookback_start_for(friday, sessions=5).isoformat() == "2026-11-20"


def test_fetch_intraday_bars_uses_session_lookback_after_midnight(monkeypatch):
    seen: dict[str, str] = {}

    def fake_timesales(symbol, **kwargs):
        seen["start"] = kwargs["start"]
        seen["end"] = kwargs["end"]
        return {"ok": True, "bars": []}

    monkeypatch.setenv("TRADIER_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(tr, "fetch_timesales", fake_timesales)
    now = datetime(2026, 12, 29, 0, 1, 40, tzinfo=ET)
    tr.fetch_intraday_bars("SPY", interval="5min", lookback_days=5, now=now, token="test-token")
    assert seen["start"].startswith("2026-12-21")
    assert "2026-12-25" not in seen["start"]


def test_after_close_rebuild_does_not_lock_a_new_sniper_name(tmp_path: Path):
    store = tmp_path / "sniper_day.json"
    morning = datetime(2026, 10, 27, 14, 10, tzinfo=timezone.utc)
    chain = {
        "IWM": [{"right": "P", "strike": 101, "expiry": "2026-10-29", "ask": 1.2, "bid": 1.1}],
        "SPX": [{"right": "C", "strike": 100, "expiry": "2026-10-29", "ask": 12.0, "bid": 11.0}],
        "QQQ": [{"right": "C", "strike": 100, "expiry": "2026-10-29", "ask": 1.4, "bid": 1.3}],
    }
    first = build_sniper_board(
        {"IWM": _put_day()},
        now=morning,
        store_path=store,
        chains=chain,
    )
    assert [row["symbol"] for row in first["signals"]] == ["IWM"]
    locked = json.loads(store.read_text(encoding="utf-8"))
    assert locked["symbols"] == ["IWM"]

    late = build_sniper_board(
        {"IWM": _put_day(), "SPX": _call_day(), "QQQ": _call_day()},
        now=datetime(2026, 10, 27, 23, 1, 40, tzinfo=CT),
        store_path=store,
        chains=chain,
    )
    assert [row["symbol"] for row in late["signals"]] == ["IWM"]
    assert late["spx_exits"] == []
    assert json.loads(store.read_text(encoding="utf-8"))["symbols"] == ["IWM"]


def _spx_board() -> dict:
    return {
        "spx_exits": [
            {
                "symbol": "SPX",
                "tier": "sniper",
                "reason": "flat",
                "option_pct": -12.04,
                "ask": 44.43,
                "at_ct": "09:15",
                "exit_at_ct": "10:30",
                "day": "2026-12-28",
                "right": "C",
                "strike": 6900,
                "expiry": "2026-12-28",
                "order_id": "spx-sniper-2026-12-28",
                "contracts": 1,
            }
        ]
    }


def test_modeled_spx_exit_copy_does_not_say_filled():
    text = format_exit_alert(
        tier="sniper",
        symbol="SPX",
        strike=6900,
        right="C",
        expiry="2026-12-28",
        contracts=1,
        entry=44.43,
        entry_at="09:15",
        exit_price=39.08,
        exit_at="10:30",
        reason="flat",
        tally="",
        modeled=True,
    )
    assert "Entry (modeled) @ $44.43 @ 9:15 CT → Exit (modeled) @ $39.08 @ 10:30 CT" in text
    assert "Filled" not in text


def test_after_hours_exit_alert_is_suppressed(tmp_path: Path):
    store = tmp_path / "sniper_day.json"
    store.write_text(
        json.dumps({"day": "2026-12-28", "symbols": ["SPX"], "detected": {"SPX|C|09:15": "x"}}),
        encoding="utf-8",
    )
    sent: list[str] = []
    late = datetime(2026, 12, 28, 23, 1, 40, tzinfo=CT)
    assert exit_alert_session_open(late) is False
    out = dispatch_exit_alerts(
        [],
        now=late,
        seen_path=tmp_path / "seen.json",
        sniper=_spx_board(),
        sniper_store=store,
        send=lambda message: sent.append(message) or {"ok": True},
    )
    assert out == []
    assert sent == []
    assert collect_exit_alerts([], now=late, seen=set(), spx_exits=_spx_board()["spx_exits"]) == []


def test_unlocked_spx_exit_is_suppressed_even_during_the_session(tmp_path: Path):
    store = tmp_path / "sniper_day.json"
    store.write_text(
        json.dumps({"day": "2026-12-28", "symbols": ["IWM"], "detected": {"IWM|P|10:05": "x"}}),
        encoding="utf-8",
    )
    sent: list[str] = []
    during = datetime(2026, 12, 28, 10, 35, tzinfo=CT)
    assert exit_alert_session_open(during) is True
    out = dispatch_exit_alerts(
        [],
        now=during,
        seen_path=tmp_path / "seen.json",
        sniper=_spx_board(),
        sniper_store=store,
        send=lambda message: sent.append(message) or {"ok": True},
    )
    assert out == []
    assert sent == []
