"""Graded Path backtest. Yahoo bars in, labeled Black-Scholes marks out.

Five-minute history from Yahoo is about 60 sessions. Hourly bars cover about
two years and are a coarse proxy, not the live 5-minute clock. Historical
open-interest walls are unavailable and are not faked. Real 0DTE option bars
are not in the free feed, so every option fill is the model plus slippage
and fees.
"""

from __future__ import annotations

import json
import random
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from odte_scanner.signals.graded_path import (
    PRIMARY_RULES,
    RULES_TEXT,
    SYMBOLS,
    YAHOO_SYMBOL,
    Bar,
    GradedPathRules,
    by_key,
    challenge_sim,
    first_signal,
    group_sessions,
    simulate_trade,
    split_half,
    summarize,
)

CT = ZoneInfo("America/Chicago")
ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parents[2]
RESULT_PATH = ROOT / "odte_scanner" / "research" / "graded_path_backtest.json"


def bars_from_frame(frame: Any) -> list[Bar]:
    if frame is None or getattr(frame, "empty", True):
        return []
    work = frame.copy()
    if hasattr(work.columns, "levels"):
        work.columns = [c[0] if isinstance(c, tuple) else c for c in work.columns]
    if "Datetime" not in work.columns and work.index.name:
        work = work.reset_index()
    ts_col = "Datetime" if "Datetime" in work.columns else work.columns[0]
    out: list[Bar] = []
    for row in work.itertuples(index=False):
        raw = getattr(row, ts_col) if hasattr(row, ts_col) else row[0]
        ts = raw.to_pydatetime() if hasattr(raw, "to_pydatetime") else raw
        if not isinstance(ts, datetime):
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=ET)
        try:
            out.append(
                Bar(
                    ts=ts,
                    open=float(getattr(row, "Open")),
                    high=float(getattr(row, "High")),
                    low=float(getattr(row, "Low")),
                    close=float(getattr(row, "Close")),
                    volume=float(getattr(row, "Volume") or 0.0),
                )
            )
        except (TypeError, ValueError):
            continue
    return out


def load_yahoo_bars(symbol: str, *, period: str, interval: str) -> list[Bar]:
    import yfinance as yf

    yahoo = YAHOO_SYMBOL.get(symbol, symbol)
    frame = yf.download(
        yahoo,
        period=period,
        interval=interval,
        auto_adjust=False,
        progress=False,
        threads=False,
    )
    return bars_from_frame(frame.reset_index() if frame is not None else frame)


def load_vix_daily(ticker: str = "^VIX") -> dict[date, float]:
    import yfinance as yf

    frame = yf.download(ticker, period="2y", interval="1d", auto_adjust=False, progress=False, threads=False)
    if frame is None or frame.empty:
        return {}
    work = frame.reset_index()
    if hasattr(work.columns, "levels"):
        work.columns = [c[0] if isinstance(c, tuple) else c for c in work.columns]
    out: dict[date, float] = {}
    for row in work.itertuples(index=False):
        raw = getattr(row, "Date", None) or getattr(row, "Datetime", None)
        if raw is None:
            continue
        day = raw.date() if hasattr(raw, "date") else date.fromisoformat(str(raw)[:10])
        try:
            out[day] = float(getattr(row, "Close"))
        except (TypeError, ValueError):
            continue
    return out


def vix_for(day: date, table: dict[date, float]) -> float | None:
    if day in table:
        return table[day]
    for i in range(1, 6):
        prev = day - timedelta(days=i)
        if prev in table:
            return table[prev]
    return None


def _hourly_rules(rules: GradedPathRules) -> GradedPathRules:
    """Same percents and exits. Hourly bars need a shorter warmup."""
    payload = dict(rules.__dict__)
    payload["min_bars"] = 2
    payload["entry_start"] = rules.or_end
    return GradedPathRules(**payload)


def _prior_bars(sessions: dict[date, list[Bar]], day: date, *, keep: int = 80) -> list[Bar]:
    prior: list[Bar] = []
    for prev in sorted(d for d in sessions if d < day):
        prior.extend(sessions[prev])
    return prior[-keep:]


def run_book(
    sessions_by_symbol: dict[str, dict[date, list[Bar]]],
    *,
    vix_table: dict[date, float],
    vix1d_table: dict[date, float] | None = None,
    rules: GradedPathRules,
    bar_minutes: int,
    rolling_indicators: bool = False,
) -> list[dict[str, Any]]:
    trades: list[dict[str, Any]] = []
    days = sorted({day for sessions in sessions_by_symbol.values() for day in sessions})
    vix1d_table = vix1d_table or {}
    for day in days:
        vix = vix_for(day, vix_table)
        vix1d = vix_for(day, vix1d_table)
        for symbol in SYMBOLS:
            sessions = sessions_by_symbol.get(symbol) or {}
            session = sessions.get(day) or []
            if len(session) < rules.min_bars:
                continue
            prior = _prior_bars(sessions, day) if rolling_indicators else None
            card = first_signal(
                session,
                symbol=symbol,
                rules=rules,
                vix=vix,
                vix1d=vix1d,
                walls=None,
                bar_minutes=bar_minutes,
                prior_bars=prior,
            )
            if not card:
                continue
            trade = simulate_trade(session, card, rules=rules, vix=vix, vix1d=vix1d, use_far=False)
            trade["far_trade"] = simulate_trade(session, card, rules=rules, vix=vix, vix1d=vix1d, use_far=True)
            trades.append(trade)
    return trades


def random_book(
    sessions_by_symbol: dict[str, dict[date, list[Bar]]],
    strategy_trades: list[dict[str, Any]],
    *,
    vix_table: dict[date, float],
    vix1d_table: dict[date, float] | None = None,
    rules: GradedPathRules,
    seed: int = 7,
) -> list[dict[str, Any]]:
    """Same symbol-days as the strategy, random closed bar and random side."""
    rng = random.Random(seed)
    wanted = {(t["date"], t["symbol"]) for t in strategy_trades}
    trades: list[dict[str, Any]] = []
    for day_s, symbol in sorted(wanted):
        day = date.fromisoformat(day_s)
        session = (sessions_by_symbol.get(symbol) or {}).get(day) or []
        window = [
            i
            for i, bar in enumerate(session)
            if rules.entry_start <= bar.ct().time() < rules.entry_end and i >= rules.min_bars
        ]
        if not window:
            continue
        idx = rng.choice(window)
        side = rng.choice(["C", "P"])
        vix = vix_for(day, vix_table)
        vix1d = vix_for(day, vix1d_table or {})
        bar = session[idx]
        from odte_scanner.signals.graded_path import pick_strikes, two_targets, iv_for, minutes_left, model_option

        strikes = pick_strikes(symbol, bar.close, side, vix=vix, vix1d=vix1d, rules=rules)
        t1, t2 = two_targets(symbol, bar.close, side, strikes["main"])
        invalidation = max(b.high for b in session[: idx + 1]) if side == "P" else min(b.low for b in session[: idx + 1])
        iv = iv_for(symbol, vix, vix1d)
        card = {
            "symbol": symbol,
            "path": "R",
            "grade": "RND",
            "side": side,
            "spot": bar.close,
            "time_ct": bar.ct().strftime("%H:%M"),
            "main_strike": strikes["main"],
            "far_strike": strikes["far"],
            "target_1": t1,
            "target_2": t2,
            "invalidation": invalidation,
            "index": idx,
            "iv": iv,
            "main_mid": model_option(bar.close, strikes["main"], minutes_left(bar.ct()), iv, side),
        }
        trade = simulate_trade(session, card, rules=rules, vix=vix, vix1d=vix1d, use_far=False)
        trade["far_trade"] = simulate_trade(session, card, rules=rules, vix=vix, vix1d=vix1d, use_far=True)
        trades.append(trade)
    return trades


def _pack(trades: list[dict[str, Any]], rules: GradedPathRules) -> dict[str, Any]:
    return {
        "summary": summarize(trades),
        "split": split_half(trades),
        "by_grade": by_key(trades, "grade"),
        "by_side": by_key(trades, "side"),
        "by_symbol": by_key(trades, "symbol"),
        "by_path": by_key(trades, "path"),
        "challenge": {k: v for k, v in challenge_sim(trades, rules=rules).items() if k != "fills"},
        "n": len(trades),
    }


def run_backtest(
    *,
    five_min: dict[str, list[Bar]] | None = None,
    hourly: dict[str, list[Bar]] | None = None,
    vix_table: dict[date, float] | None = None,
    vix1d_table: dict[date, float] | None = None,
) -> dict[str, Any]:
    vix_table = vix_table if vix_table is not None else load_vix_daily("^VIX")
    vix1d_table = vix1d_table if vix1d_table is not None else load_vix_daily("^VIX1D")
    if five_min is None:
        five_min = {symbol: load_yahoo_bars(symbol, period="60d", interval="5m") for symbol in SYMBOLS}
    if hourly is None:
        hourly = {symbol: load_yahoo_bars(symbol, period="2y", interval="1h") for symbol in SYMBOLS}

    five_sessions = {symbol: group_sessions(bars) for symbol, bars in five_min.items()}
    hour_sessions = {symbol: group_sessions(bars) for symbol, bars in hourly.items()}

    lock_rules = PRIMARY_RULES
    unlock_rules = GradedPathRules(**{**PRIMARY_RULES.__dict__, "profit_lock": False})

    five_lock = run_book(
        five_sessions, vix_table=vix_table, vix1d_table=vix1d_table, rules=lock_rules, bar_minutes=5
    )
    five_unlock = run_book(
        five_sessions, vix_table=vix_table, vix1d_table=vix1d_table, rules=unlock_rules, bar_minutes=5
    )
    five_random = random_book(
        five_sessions, five_lock, vix_table=vix_table, vix1d_table=vix1d_table, rules=lock_rules
    )

    hour_rules = _hourly_rules(lock_rules)
    hour_unlock = GradedPathRules(**{**hour_rules.__dict__, "profit_lock": False})
    hour_lock = run_book(
        hour_sessions,
        vix_table=vix_table,
        vix1d_table=vix1d_table,
        rules=hour_rules,
        bar_minutes=60,
        rolling_indicators=True,
    )
    hour_unlock_trades = run_book(
        hour_sessions,
        vix_table=vix_table,
        vix1d_table=vix1d_table,
        rules=hour_unlock,
        bar_minutes=60,
        rolling_indicators=True,
    )
    hour_random = random_book(
        hour_sessions, hour_lock, vix_table=vix_table, vix1d_table=vix1d_table, rules=hour_rules
    )

    five_days = sorted({day for sessions in five_sessions.values() for day in sessions})
    hour_days = sorted({day for sessions in hour_sessions.values() for day in sessions})

    five_sum = summarize(five_lock)
    rand_sum = summarize(five_random)
    hour_sum = summarize(hour_lock)
    hour_rand = summarize(hour_random)

    edge_5m = (
        five_sum.get("expectancy_usd") is not None
        and rand_sum.get("expectancy_usd") is not None
        and five_sum["expectancy_usd"] > rand_sum["expectancy_usd"]
        and (five_sum.get("profit_factor") or 0) > 1
        and (split_half(five_lock)["h1"].get("expectancy_usd") or 0) > 0
        and (split_half(five_lock)["h2"].get("expectancy_usd") or 0) > 0
    )
    verdict = (
        "No demonstrated edge. Alert-only / paper."
        if not edge_5m
        else "Five-minute sample beat random entries with both halves positive. Still alert-only / paper."
    )

    return {
        "rules_id": PRIMARY_RULES.rules_id(),
        "rules": RULES_TEXT,
        "pricing": (
            "Black-Scholes 0DTE model with VIX1D IV (VIX if VIX1D is missing), "
            "labeled as a model. Real historical option bars were not available. "
            "Slippage is 4% of premium with a $0.05 ETF / $0.15 SPX floor each "
            "way. Fees are $0.65 per ETF contract per side and $1.00 per SPX "
            "contract per side."
        ),
        "oi_walls": (
            "Historical dealer open-interest walls were unavailable. The backtest "
            "does not invent them. Live cards may read current CBOE SPX walls."
        ),
        "five_minute": {
            "source": "Yahoo 5-minute bars",
            "sessions": len(five_days),
            "start": five_days[0].isoformat() if five_days else None,
            "end": five_days[-1].isoformat() if five_days else None,
            "with_profit_lock": _pack(five_lock, lock_rules),
            "without_profit_lock": _pack(five_unlock, unlock_rules),
            "random": _pack(five_random, lock_rules),
        },
        "hourly_proxy": {
            "source": "Yahoo 1-hour bars, coarse proxy for the 5-minute rules",
            "sessions": len(hour_days),
            "start": hour_days[0].isoformat() if hour_days else None,
            "end": hour_days[-1].isoformat() if hour_days else None,
            "with_profit_lock": _pack(hour_lock, hour_rules),
            "without_profit_lock": _pack(hour_unlock_trades, hour_unlock),
            "random": _pack(hour_random, hour_rules),
            "note": (
                "Hourly bars cannot see a 5-minute close. This block is a two-year "
                "robustness check, not the live clock."
            ),
        },
        "verdict": verdict,
        "edge_5m": edge_5m,
        "five_minute_expectancy_usd": five_sum.get("expectancy_usd"),
        "random_expectancy_usd": rand_sum.get("expectancy_usd"),
        "hourly_expectancy_usd": hour_sum.get("expectancy_usd"),
        "hourly_random_expectancy_usd": hour_rand.get("expectancy_usd"),
        "recorded_at": datetime.now(CT).isoformat(),
    }


def write_results(blob: dict[str, Any], path: Path | None = None) -> Path:
    dest = path or RESULT_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(blob, indent=2, default=str) + "\n", encoding="utf-8")
    return dest
