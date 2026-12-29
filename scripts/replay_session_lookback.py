#!/usr/bin/env python3
"""Replay Sniper/Diamond signals: in-session vs after midnight ET.

Downloads Yahoo 5-minute bars when a cache is missing. Prints a plain
comparison of pre-fix calendar lookback vs the session lookback.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from odte_scanner.ext_hours.common import is_trading_day
from odte_scanner.market.sessions import lookback_start_for, signal_session_day
from odte_scanner.signals.diamond import apply_daily_cap as diamond_cap
from odte_scanner.signals.diamond import run_universe as diamond_run
from odte_scanner.signals.diamond_board import bars_from_frame, closed_bars
from odte_scanner.signals.sniper import apply_daily_cap as sniper_cap
from odte_scanner.signals.sniper import run_universe as sniper_run

CT = ZoneInfo("America/Chicago")
ET = ZoneInfo("America/New_York")
UNIVERSE = {
    "SPY": "SPY",
    "QQQ": "QQQ",
    "IWM": "IWM",
    "AAPL": "AAPL",
    "MSFT": "MSFT",
    "AMZN": "AMZN",
    "META": "META",
    "NVDA": "NVDA",
    "TSLA": "TSLA",
    "AVGO": "AVGO",
    "AMD": "AMD",
    "GOOGL": "GOOGL",
    "MU": "MU",
    "SPX": "^GSPC",
}


def _load_cache(cache: Path) -> dict[str, list]:
    import yfinance as yf

    cache.mkdir(parents=True, exist_ok=True)
    out = {}
    for symbol, yahoo in UNIVERSE.items():
        path = cache / f"{yahoo.replace('^', '')}.csv"
        if not path.exists():
            frame = yf.download(yahoo, period="60d", interval="5m", auto_adjust=False, progress=False, threads=False)
            frame.to_csv(path)
        raw = pd.read_csv(path, skiprows=[1, 2], index_col=0, parse_dates=True)
        raw.index = pd.to_datetime(raw.index, utc=True).tz_convert(ET)
        out[symbol] = bars_from_frame(raw, symbol) or bars_from_frame(raw, yahoo.replace("^", ""))
    return out


def _slice(bars, start: date, asof: datetime):
    kept = []
    for bar in bars:
        if bar.ct().date() < start:
            continue
        if bar.ct() + timedelta(minutes=5) > asof:
            continue
        kept.append(bar)
    return kept


def _keys(rows):
    return sorted((row["symbol"], row.get("side"), row.get("at_ct")) for row in rows)


def _signals(book, day: date, start: date, asof: datetime):
    bars = {symbol: _slice(rows, start, asof) for symbol, rows in book.items()}
    closed = closed_bars(bars, asof)
    sniper = [row for row in sniper_run(closed) if row.get("day") == day.isoformat()]
    diamond = [row for row in diamond_run(closed) if row.get("day") == day.isoformat()]
    return {
        "sniper": _keys(sniper),
        "sniper_cap": _keys(sniper_cap(sniper)),
        "diamond": _keys(diamond),
        "diamond_cap": _keys(diamond_cap(diamond)),
    }


def _prefix_start(et_day: date, lookback_days: int = 5) -> date:
    return et_day - timedelta(days=max(0, lookback_days - 1))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", default="/tmp/sniper_replay")
    parser.add_argument("--sessions", type=int, default=35)
    args = parser.parse_args()
    book = _load_cache(Path(args.cache))
    days = sorted({bar.ct().date() for bar in book["SPY"] if is_trading_day(bar.ct().date())})
    days = days[-max(30, args.sessions) :]
    print(f"sessions {len(days)} {days[0]} .. {days[-1]}")

    prefix_midnight = []
    postfix_midnight = []
    prefix_vs_postfix_in = []
    for day in days:
        asof_in = datetime(day.year, day.month, day.day, 10, 30, tzinfo=CT)
        nxt = day + timedelta(days=1)
        asof_mid = datetime(nxt.year, nxt.month, nxt.day, 0, 5, tzinfo=ET)
        pre_in = _signals(book, day, _prefix_start(asof_in.astimezone(ET).date()), asof_in)
        pre_mid = _signals(book, day, _prefix_start(asof_mid.astimezone(ET).date()), asof_mid)
        post_in = _signals(book, day, lookback_start_for(asof_in, 5), asof_in)
        # After midnight ET the board still belongs to ``day`` until the next cash open.
        post_mid_now = asof_mid
        if signal_session_day(post_mid_now) != day:
            # Keep the session under test: lookback is pinned to that session.
            post_mid = _signals(book, day, lookback_start_for(asof_in, 5), asof_mid)
        else:
            post_mid = _signals(book, day, lookback_start_for(post_mid_now, 5), asof_mid)
        if pre_in != pre_mid:
            prefix_midnight.append((day.isoformat(), pre_in, pre_mid))
        if post_in != post_mid:
            postfix_midnight.append((day.isoformat(), post_in, post_mid))
        if pre_in != post_in:
            prefix_vs_postfix_in.append((day.isoformat(), pre_in, post_in))

    print(f"pre-fix in-session vs after midnight ET mismatches: {len(prefix_midnight)}")
    for day, pre_in, pre_mid in prefix_midnight:
        print(f"  {day} in {pre_in['sniper_cap']} after {pre_mid['sniper_cap']}")
    print(f"post-fix in-session vs after midnight ET mismatches: {len(postfix_midnight)}")
    for day, post_in, post_mid in postfix_midnight:
        print(f"  {day} in {post_in} after {post_mid}")
    print(f"in-session pre-fix vs post-fix mismatches: {len(prefix_vs_postfix_in)}")
    for day, pre_in, post_in in prefix_vs_postfix_in:
        print(f"  {day} pre {pre_in} post {post_in}")
    return 0 if not postfix_midnight else 1


if __name__ == "__main__":
    raise SystemExit(main())
