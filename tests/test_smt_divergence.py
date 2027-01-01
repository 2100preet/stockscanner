"""SMT Divergence: alert-only 5m/15m swing divergence. Never places an order."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from odte_scanner.signals import smt_divergence as smt

CT = ZoneInfo("America/Chicago")
ET = ZoneInfo("America/New_York")


def _bars(start, step, highs, lows=None, closes=None, opens=None):
    count = len(highs)
    lows = list(lows) if lows is not None else [1.0] * count
    closes = list(closes) if closes is not None else [float(high) for high in highs]
    opens = list(opens) if opens is not None else list(closes)
    moment = start
    rows = []
    for index, high in enumerate(highs):
        rows.append(
            {
                "t": moment,
                "o": float(opens[index]),
                "h": float(high),
                "l": float(lows[index]),
                "c": float(closes[index]),
                "v": 100.0,
            }
        )
        moment += timedelta(minutes=step)
    return rows


def _with_last_close(rows, close):
    copied = [dict(row) for row in rows]
    copied[-1]["c"] = float(close)
    return copied


def _bearish_highs(leader_first, leader_second, other_first, other_second):
    leader = [10, 10, leader_first, 10, 10, 10, 10, leader_second, 10, 10]
    other = [10, 10, other_first, 10, 10, 10, 10, other_second, 10, 10]
    return leader, other


def _detect(highs_a, highs_b, *, timeframe, step, lows_a=None, lows_b=None, now=None, confirm=smt.CONFIRM_BARS):
    start = datetime(2026, 12, 17, 9, 0, tzinfo=CT)
    bars_a = _bars(start, step, highs_a, lows_a)
    bars_b = _bars(start, step, highs_b, lows_b)
    return smt.detect_divergences(
        bars_a,
        bars_b,
        timeframe=timeframe,
        symbol_a="SPY",
        symbol_b="QQQ",
        confirm=confirm,
        now=now,
    )


@pytest.mark.parametrize("timeframe,step", [("5m", 5), ("15m", 15)])
def test_bearish_smt_when_one_symbol_makes_a_higher_high(timeframe, step):
    spy, qqq = _bearish_highs(20, 30, 40, 25)
    found = _detect(spy, qqq, timeframe=timeframe, step=step)
    assert len(found) == 1
    signal = found[0]
    assert signal["pair"] == "SPY/QQQ"
    assert signal["direction"] == "BEARISH"
    assert signal["timeframe"] == timeframe
    roles = {leg["symbol"]: leg["role"] for leg in signal["legs"]}
    assert roles == {"SPY": "higher high", "QQQ": "lower high"}
    spy_leg = signal["legs"][0]
    qqq_leg = signal["legs"][1]
    assert spy_leg["price"] == 30 and spy_leg["prior_price"] == 20
    assert qqq_leg["price"] == 25 and qqq_leg["prior_price"] == 40
    assert (spy_leg["time"] - spy_leg["prior_time"]) >= timedelta(minutes=15 if timeframe == "5m" else 30)


@pytest.mark.parametrize("timeframe,step", [("5m", 5), ("15m", 15)])
def test_bullish_smt_when_one_symbol_makes_a_lower_low(timeframe, step):
    highs = [40] * 10
    spy_lows = [10, 10, 5, 10, 10, 10, 10, 2, 10, 10]
    qqq_lows = [10, 10, 4, 10, 10, 10, 10, 6, 10, 10]
    found = _detect(highs, highs, timeframe=timeframe, step=step, lows_a=spy_lows, lows_b=qqq_lows)
    assert len(found) == 1
    signal = found[0]
    assert signal["direction"] == "BULLISH"
    assert signal["timeframe"] == timeframe
    roles = {leg["symbol"]: leg["role"] for leg in signal["legs"]}
    assert roles == {"SPY": "lower low", "QQQ": "higher low"}
    assert signal["legs"][0]["price"] == 2 and signal["legs"][0]["prior_price"] == 5
    assert signal["legs"][1]["price"] == 6 and signal["legs"][1]["prior_price"] == 4


@pytest.mark.parametrize("timeframe,step", [("5m", 5), ("15m", 15)])
def test_aligned_highs_and_lows_are_not_a_divergence(timeframe, step):
    both_higher = _bearish_highs(20, 30, 40, 50)
    assert _detect(*both_higher, timeframe=timeframe, step=step) == []
    highs = [40] * 10
    spy_lows = [10, 10, 5, 10, 10, 10, 10, 2, 10, 10]
    qqq_lows = [10, 10, 6, 10, 10, 10, 10, 3, 10, 10]
    assert _detect(highs, highs, timeframe=timeframe, step=step, lows_a=spy_lows, lows_b=qqq_lows) == []


def test_bearish_when_the_second_symbol_prints_the_higher_high():
    spy, qqq = _bearish_highs(40, 25, 20, 30)
    found = _detect(spy, qqq, timeframe="5m", step=5)
    assert len(found) == 1
    assert found[0]["direction"] == "BEARISH"
    roles = {leg["symbol"]: leg["role"] for leg in found[0]["legs"]}
    assert roles == {"SPY": "lower high", "QQQ": "higher high"}


def test_paired_swing_one_bar_later_still_diverges_two_bars_later_does_not():
    start = datetime(2026, 12, 17, 9, 0, tzinfo=CT)
    spy = [10, 10, 20, 10, 10, 10, 10, 30, 10, 10, 10, 10]
    qqq_one = [10, 10, 40, 10, 10, 10, 10, 10, 25, 10, 10, 10]
    qqq_two = [10, 10, 40, 10, 10, 10, 10, 10, 10, 25, 10, 10]
    one = smt.detect_divergences(
        _bars(start, 5, spy),
        _bars(start, 5, qqq_one),
        timeframe="5m",
        symbol_a="SPY",
        symbol_b="QQQ",
    )
    two = smt.detect_divergences(
        _bars(start, 5, spy),
        _bars(start, 5, qqq_two),
        timeframe="5m",
        symbol_a="SPY",
        symbol_b="QQQ",
    )
    assert len(one) == 1 and one[0]["direction"] == "BEARISH"
    assert two == []


def test_session_high_is_the_reference_when_the_open_is_not_a_swing():
    start = datetime(2026, 12, 17, 9, 0, tzinfo=CT)
    spy = [50, 10, 10, 10, 10, 10, 10, 60, 10, 10]
    qqq = [80, 10, 10, 10, 10, 10, 10, 70, 10, 10]
    found = smt.detect_divergences(
        _bars(start, 5, spy),
        _bars(start, 5, qqq),
        timeframe="5m",
        symbol_a="SPY",
        symbol_b="QQQ",
    )
    assert len(found) == 1
    assert found[0]["direction"] == "BEARISH"
    assert found[0]["legs"][0]["reference"] == "session"
    assert found[0]["legs"][0]["prior_price"] == 50
    assert found[0]["legs"][1]["prior_price"] == 80
    text = smt.format_alert(found[0])
    assert "session high" in text
    assert "9:00 AM CT" in text and "9:35 AM CT" in text


def test_forming_bar_does_not_confirm_the_pivot():
    spy, qqq = _bearish_highs(20, 30, 40, 25)
    forming = datetime(2026, 12, 17, 9, 49, tzinfo=CT)
    closed = datetime(2026, 12, 17, 9, 50, tzinfo=CT)
    assert _detect(spy, qqq, timeframe="5m", step=5, now=forming) == []
    assert len(_detect(spy, qqq, timeframe="5m", step=5, now=closed)) == 1


def test_swing_gap_is_15_minutes_on_5m_and_30_minutes_on_15m():
    earlier = datetime(2026, 12, 17, 9, 0, tzinfo=CT)
    assert smt.pivots_separated(earlier, earlier + timedelta(minutes=15), "5m")
    assert not smt.pivots_separated(earlier, earlier + timedelta(minutes=10), "5m")
    assert smt.pivots_separated(earlier, earlier + timedelta(minutes=30), "15m")
    assert not smt.pivots_separated(earlier, earlier + timedelta(minutes=15), "15m")
    # confirm=1 can print swings 10 minutes apart; the gap rule still rejects them.
    close_spy = [10, 10, 20, 10, 30, 10]
    close_qqq = [10, 10, 40, 10, 25, 10]
    assert _detect(close_spy, close_qqq, timeframe="5m", step=5, confirm=1) == []
    far_spy = [10, 10, 20, 10, 10, 30, 10]
    far_qqq = [10, 10, 40, 10, 10, 25, 10]
    found = _detect(far_spy, far_qqq, timeframe="5m", step=5, confirm=1)
    assert len(found) == 1 and found[0]["direction"] == "BEARISH"


def test_five_minute_feed_aggregates_to_fifteen_and_only_the_fifteen_diverges():
    start = datetime(2026, 12, 17, 9, 0, tzinfo=CT)
    spy_15 = [10, 10, 20, 10, 10, 10, 10, 30, 10, 10]
    qqq_15 = [10, 10, 40, 10, 10, 10, 10, 25, 10, 10]
    spy, qqq = [], []
    for high in spy_15:
        spy.extend([high, high, high])
    for high in qqq_15:
        qqq.extend([high, high, high])
    now = datetime(2026, 12, 17, 11, 30, tzinfo=CT)
    frames_spy = smt.bars_for_timeframes(_with_last_close(_bars(start, 5, spy), 11), now)
    frames_qqq = smt.bars_for_timeframes(_with_last_close(_bars(start, 5, qqq), 12), now)
    assert smt.detect_divergences(
        frames_spy["5m"], frames_qqq["5m"], timeframe="5m", symbol_a="SPY", symbol_b="QQQ", now=now
    ) == []
    fifteen = smt.detect_divergences(
        frames_spy["15m"], frames_qqq["15m"], timeframe="15m", symbol_a="SPY", symbol_b="QQQ", now=now
    )
    assert len(fifteen) == 1
    assert fifteen[0]["timeframe"] == "15m" and fifteen[0]["direction"] == "BEARISH"
    assert fifteen[0]["current"] == {"SPY": 11.0, "QQQ": 12.0}


def test_aggregate_keeps_ohlc_and_drops_a_partial_bucket():
    start = datetime(2026, 12, 17, 9, 30, tzinfo=CT)
    bars = _bars(
        start,
        5,
        highs=[3, 4, 3.5, 2, 2, 2],
        lows=[0.5, 1, 1.5, 0.4, 0.8, 0.9],
        closes=[2, 2.5, 3, 1, 1.2, 1.4],
        opens=[1, 2, 2.5, 3, 1, 1.2],
    )
    now = datetime(2026, 12, 17, 10, 0, tzinfo=CT)
    fifteen = smt.bars_for_timeframes(bars, now)["15m"]
    assert len(fifteen) == 2
    assert fifteen[0].t == start
    assert (fifteen[0].o, fifteen[0].h, fifteen[0].l, fifteen[0].c, fifteen[0].v) == (1, 4, 0.5, 3, 300)
    partial = smt.bars_for_timeframes(bars[:2], now)
    assert partial["15m"] == []
    assert len(partial["5m"]) == 2


def test_one_minute_feed_aggregates_to_five_and_fifteen():
    start = datetime(2026, 12, 17, 9, 30, tzinfo=CT)
    bars = _bars(start, 1, [5] * 15, closes=[1] * 14 + [9])
    now = datetime(2026, 12, 17, 9, 45, tzinfo=CT)
    frames = smt.bars_for_timeframes(bars, now)
    assert len(frames["5m"]) == 3
    assert len(frames["15m"]) == 1
    assert frames["15m"][0].t == start
    assert frames["15m"][0].c == 9
    assert frames["15m"][0].h == 5


def test_premarket_bars_are_ignored():
    pre = datetime(2026, 12, 17, 7, 0, tzinfo=CT)
    regular = datetime(2026, 12, 17, 9, 0, tzinfo=CT)
    rows = _bars(pre, 5, [999]) + _bars(regular, 5, [10, 11])
    now = datetime(2026, 12, 17, 9, 15, tzinfo=CT)
    five = smt.bars_for_timeframes(rows, now)["5m"]
    assert [bar.h for bar in five] == [10, 11]


def _cycle_books(spy_highs, qqq_highs, iwm_highs=None):
    start = datetime(2026, 12, 17, 9, 0, tzinfo=CT)
    books = {
        "SPY": _with_last_close(_bars(start, 5, spy_highs), 11),
        "QQQ": _with_last_close(_bars(start, 5, qqq_highs), 12),
    }
    if iwm_highs is not None:
        books["IWM"] = _with_last_close(_bars(start, 5, iwm_highs), 13)
    return books


def _run(tmp_path, books, moment, sent, **kwargs):
    return smt.run_cycle(
        moment,
        pairs=kwargs.get("pairs", [("SPY", "QQQ")]),
        bars_fn=lambda symbol, now: books[symbol],
        send=lambda text: sent.append(text) or {"ok": True},
        store_path=tmp_path / "smt_day.json",
        config=kwargs.get("config"),
    )


def test_telegram_alert_lists_the_divergence_and_sends_once_per_session(tmp_path):
    spy, qqq = _bearish_highs(20, 30, 40, 25)
    iwm = list(qqq)
    books = _cycle_books(spy, qqq, iwm)
    sent: list[str] = []
    moment = datetime(2026, 12, 17, 10, 0, tzinfo=CT)
    first = _run(tmp_path, books, moment, sent, pairs=[("SPY", "QQQ"), ("SPY", "IWM")])
    assert first["sent"] == 2
    assert first["orders"] is False and first["alert_only"] is True
    assert len(sent) == 2
    qqq_text = next(text for text in sent if "SPY/QQQ" in text)
    iwm_text = next(text for text in sent if "SPY/IWM" in text)
    for text in (qqq_text, iwm_text):
        assert text.startswith("SMT Divergence · ")
        assert "BEARISH" in text and "5m" in text
        assert "9:10 AM CT" in text and "9:35 AM CT" in text
        assert "$30.00" in text and "$20.00" in text
        assert "$25.00" in text and "$40.00" in text
        assert "higher high" in text and "lower high" in text
    assert "Now: SPY $11.00 · QQQ $12.00" in qqq_text
    assert "Now: SPY $11.00 · IWM $13.00" in iwm_text
    # Same swings on the next pass stay silent.
    second = _run(tmp_path, books, moment + timedelta(minutes=5), sent, pairs=[("SPY", "QQQ"), ("SPY", "IWM")])
    assert second["sent"] == 0 and len(sent) == 2
    state = smt.read_state(tmp_path / "smt_day.json")
    assert len(state["seen"]) == 2
    assert all("|BEARISH|5m|" in key for key in state["seen"])
    assert {row["orders"] for row in state["alerts"]} == {False}
    # A new session can alert the same structure again.
    next_day = datetime(2026, 12, 18, 10, 0, tzinfo=CT)
    shifted = {
        symbol: [{**row, "t": row["t"] + timedelta(days=1)} for row in rows] for symbol, rows in books.items()
    }
    third = smt.run_cycle(
        next_day,
        pairs=[("SPY", "QQQ"), ("SPY", "IWM")],
        bars_fn=lambda symbol, now: shifted[symbol],
        send=lambda text: sent.append(text) or {"ok": True},
        store_path=tmp_path / "smt_day.json",
    )
    assert third["sent"] == 2 and len(sent) == 4


def test_a_new_pivot_in_the_same_session_alerts_again(tmp_path):
    start = datetime(2026, 12, 17, 9, 0, tzinfo=CT)
    spy_short = [10, 10, 20, 10, 10, 10, 10, 30, 10, 10]
    qqq_short = [10, 10, 40, 10, 10, 10, 10, 25, 10, 10]
    spy_long = spy_short + [10, 10, 10, 10, 45, 10, 10]
    qqq_long = qqq_short + [10, 10, 10, 10, 15, 10, 10]
    holder = {"SPY": _bars(start, 5, spy_short), "QQQ": _bars(start, 5, qqq_short)}
    sent: list[str] = []
    moment = datetime(2026, 12, 17, 10, 0, tzinfo=CT)
    kw = dict(
        pairs=[("SPY", "QQQ")],
        bars_fn=lambda symbol, now: holder[symbol],
        send=lambda text: sent.append(text) or {"ok": True},
        store_path=tmp_path / "smt_day.json",
    )
    assert smt.run_cycle(moment, **kw)["sent"] == 1
    holder["SPY"] = _bars(start, 5, spy_long)
    holder["QQQ"] = _bars(start, 5, qqq_long)
    later = datetime(2026, 12, 17, 10, 30, tzinfo=CT)
    assert smt.run_cycle(later, **kw)["sent"] == 1
    assert len(sent) == 2
    assert len(smt.read_state(tmp_path / "smt_day.json")["seen"]) == 2


def test_bullish_alert_text_names_the_lows(tmp_path):
    start = datetime(2026, 12, 17, 9, 0, tzinfo=CT)
    highs = [40] * 10
    spy = _with_last_close(_bars(start, 5, highs, lows=[10, 10, 5, 10, 10, 10, 10, 2, 10, 10]), 11)
    qqq = _with_last_close(_bars(start, 5, highs, lows=[10, 10, 4, 10, 10, 10, 10, 6, 10, 10]), 12)
    sent: list[str] = []
    out = smt.run_cycle(
        datetime(2026, 12, 17, 10, 0, tzinfo=CT),
        pairs=[("SPY", "QQQ")],
        bars_fn=lambda symbol, now: {"SPY": spy, "QQQ": qqq}[symbol],
        send=lambda text: sent.append(text) or {"ok": True},
        store_path=tmp_path / "smt_day.json",
    )
    assert out["sent"] == 1
    text = sent[0]
    assert "SMT Divergence · SPY/QQQ · BULLISH · 5m" in text
    assert "lower low $2.00" in text and "higher low $6.00" in text
    assert "Now: SPY $11.00 · QQQ $12.00" in text
    assert "ALERT ONLY" in text


def test_failed_telegram_send_is_retried_next_pass(tmp_path):
    spy, qqq = _bearish_highs(20, 30, 40, 25)
    books = _cycle_books(spy, qqq)
    calls = {"n": 0}

    def send(text):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"ok": False, "error": "timeout"}
        return {"ok": True}

    moment = datetime(2026, 12, 17, 10, 0, tzinfo=CT)
    kw = dict(
        pairs=[("SPY", "QQQ")],
        bars_fn=lambda symbol, now: books[symbol],
        send=send,
        store_path=tmp_path / "smt_day.json",
    )
    assert smt.run_cycle(moment, **kw)["sent"] == 0
    assert smt.run_cycle(moment + timedelta(minutes=5), **kw)["sent"] == 1
    assert calls["n"] == 2
    assert smt.run_cycle(moment + timedelta(minutes=10), **kw)["sent"] == 0


def test_telegram_switch_off_records_the_divergence_without_sending(tmp_path, monkeypatch):
    monkeypatch.setenv("SMT_DIVERGENCE_TELEGRAM", "0")
    spy, qqq = _bearish_highs(20, 30, 40, 25)
    books = _cycle_books(spy, qqq)
    sent: list[str] = []
    out = _run(tmp_path, books, datetime(2026, 12, 17, 10, 0, tzinfo=CT), sent)
    assert sent == [] and out["sent"] == 0
    state = smt.read_state(tmp_path / "smt_day.json")
    assert state["alerts"][0]["telegram"]["skipped"] is True
    assert state["alerts"][0]["alert_only"] is True
    _run(tmp_path, books, datetime(2026, 12, 17, 10, 5, tzinfo=CT), sent)
    assert sent == []


def test_outside_the_window_and_weekends_do_not_fetch_or_send(tmp_path):
    spy, qqq = _bearish_highs(20, 30, 40, 25)
    books = _cycle_books(spy, qqq)
    sent: list[str] = []
    called: list[str] = []

    def bars_fn(symbol, now):
        called.append(symbol)
        return books[symbol]

    for moment in (
        datetime(2026, 12, 17, 8, 44, tzinfo=CT),
        datetime(2026, 12, 17, 14, 56, tzinfo=CT),
        datetime(2026, 12, 19, 10, 0, tzinfo=CT),
    ):
        out = smt.run_cycle(
            moment,
            pairs=[("SPY", "QQQ")],
            bars_fn=bars_fn,
            send=lambda text: sent.append(text) or {"ok": True},
            store_path=tmp_path / "smt_day.json",
        )
        assert out["sent"] == 0 and out["skipped"] == "outside window"
    assert called == [] and sent == []
    edge = smt.run_cycle(
        datetime(2026, 12, 17, 14, 55, tzinfo=CT),
        pairs=[("SPY", "QQQ")],
        bars_fn=bars_fn,
        send=lambda text: sent.append(text) or {"ok": True},
        store_path=tmp_path / "smt_day.json",
    )
    assert edge["sent"] == 1 and len(sent) == 1


def test_disabled_config_sends_nothing(tmp_path):
    spy, qqq = _bearish_highs(20, 30, 40, 25)
    books = _cycle_books(spy, qqq)
    sent: list[str] = []
    out = _run(
        tmp_path,
        books,
        datetime(2026, 12, 17, 10, 0, tzinfo=CT),
        sent,
        config={"actions": {"smt_divergence_enabled": False}},
    )
    assert out["enabled"] is False and out["sent"] == 0 and sent == []


def test_default_config_enables_both_pairs():
    from odte_scanner.config import load_config

    cfg = load_config()
    assert smt.smt_enabled(cfg) is True
    assert smt.resolve_pairs(cfg) == [("SPY", "QQQ"), ("SPY", "IWM")]
    assert smt.resolve_pairs({"actions": {"smt_divergence_pairs": ["SPY/DIA"]}}) == [("SPY", "DIA")]
    assert smt.resolve_pairs({"actions": {"smt_divergence_pairs": []}}) == []
    assert smt.smt_enabled({}) is True
    assert smt.smt_enabled({"actions": {"smt_divergence_enabled": False}}) is False


def test_fetch_bars_uses_tradier_5min_then_1min(monkeypatch):
    import odte_scanner.data.tradier as tradier

    monkeypatch.setattr(tradier, "access_token_from_env", lambda: "token")
    calls: list[str] = []

    def fake(symbol, **kwargs):
        calls.append(kwargs["interval"])
        assert kwargs["session_filter"] == "open"
        assert symbol == "SPY"
        if kwargs["interval"] == "5min":
            return {"ok": False, "bars": []}
        moment = datetime(2026, 12, 17, 15, 0, tzinfo=ET)
        return {
            "ok": True,
            "bars": [{"time": moment.isoformat(), "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 10}],
        }

    monkeypatch.setattr(tradier, "fetch_timesales", fake)
    monkeypatch.setattr(smt, "_bars_from_yahoo", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("yahoo")))
    bars = smt.fetch_bars("SPY", datetime(2026, 12, 17, 14, 30, tzinfo=CT))
    assert calls == ["5min", "1min"]
    assert bars is not None and bars[0]["h"] == 2 and bars[0]["t"].tzinfo is not None


def test_fetch_stops_when_5min_bars_are_present(monkeypatch):
    import odte_scanner.data.tradier as tradier

    monkeypatch.setattr(tradier, "access_token_from_env", lambda: "token")
    calls: list[str] = []

    def fake(symbol, **kwargs):
        calls.append(kwargs["interval"])
        moment = datetime(2026, 12, 17, 15, 0, tzinfo=ET)
        return {
            "ok": True,
            "bars": [{"time": moment.isoformat(), "open": 1, "high": 3, "low": 1, "close": 2, "volume": 4}],
        }

    monkeypatch.setattr(tradier, "fetch_timesales", fake)
    bars = smt.fetch_bars("QQQ", datetime(2026, 12, 17, 14, 30, tzinfo=CT))
    assert calls == ["5min"]
    assert bars is not None and bars[0]["c"] == 2


def test_block_is_alert_only(tmp_path):
    spy, qqq = _bearish_highs(20, 30, 40, 25)
    books = _cycle_books(spy, qqq)
    _run(tmp_path, books, datetime(2026, 12, 17, 10, 0, tzinfo=CT), [])
    block = smt.build_block(store_path=tmp_path / "smt_day.json")
    assert block["label"] == "SMT Divergence"
    assert block["alert_only"] is True and block["orders"] is False
    assert block["alerts"][0]["direction"] == "BEARISH"
    assert block["alerts"][0]["message"].splitlines()[0] == "SMT Divergence · SPY/QQQ · BEARISH · 5m"


def test_live_desk_starts_the_smt_worker():
    source = Path(smt.__file__).parents[1].joinpath("live_desk.py").read_text()
    assert "start_smt_divergence_worker(config_path)" in source


def test_disabled_and_offline_do_not_start_the_worker(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DESK_OFFLINE", "1")
    assert smt.start_smt_divergence_worker() is False
    monkeypatch.delenv("SIGNAL_DESK_OFFLINE", raising=False)
    monkeypatch.setenv("SMT_DIVERGENCE_LOOP", "0")
    assert smt.start_smt_divergence_worker() is False
    monkeypatch.delenv("SMT_DIVERGENCE_LOOP", raising=False)
    cfg = tmp_path / "config.yaml"
    cfg.write_text("actions:\n  smt_divergence_enabled: false\n")
    assert smt.start_smt_divergence_worker(str(cfg)) is False


def test_module_never_touches_an_order_router():
    tree = ast.parse(Path(smt.__file__).read_text())
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.Attribute):
            names.append(node.attr)
        elif isinstance(node, ast.Name):
            names.append(node.id)
    joined = " ".join(names).lower()
    for banned in ("webull", "auto_trader", "sniper", "diamond", "place_order", "submit_order", "paper_order"):
        assert banned not in joined
