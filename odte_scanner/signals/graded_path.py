"""Graded Path 0DTE. Alert-only / paper research for SPX, SPY, and QQQ.

One setup family, calls and puts:

* Path A is the first 5-minute close through the 15-minute opening range.
* Path B is a later continuation in that same direction.
* Grade A / B+ / B counts VWAP, the 9/20 EMA stack, RSI, and structure.
* The card names a main 0DTE contract, a cheaper further-OTM contract still
  inside the expected-move band, two underlying targets, and a 5-minute-close
  invalidation.
* A chop filter blocks tangled, VWAP-whipsaw bars.
* Exits: target, invalidation, −40% premium stop, optional +50% profit lock,
  and a 2:45 PM CT flatten.

Live dealer open-interest walls can lift or cut a grade when a current chain
is available. Historical walls are not in the free bar history, so the
backtest does not invent them.

This module never places, sizes, routes, or cancels a live order.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Iterable
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
ET = ZoneInfo("America/New_York")

SYMBOLS: tuple[str, ...] = ("SPX", "SPY", "QQQ")
YAHOO_SYMBOL = {"SPX": "^GSPC", "SPY": "SPY", "QQQ": "QQQ"}
STRIKE_STEP = {"SPX": 5.0, "SPY": 1.0, "QQQ": 1.0}
ROUND_STEP = {"SPX": 5.0, "SPY": 1.0, "QQQ": 1.0}
MODEL_IV_FALLBACK = {"SPX": 0.16, "SPY": 0.18, "QQQ": 0.24}

FORBIDDEN_IMPORT_MARKERS = (
    "webull",
    "auto_trader",
    "sniper_live",
    "manual_stops",
    "place_stock",
    "place_option",
    "place_order",
)


@dataclass(frozen=True)
class Bar:
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float

    def ct(self) -> datetime:
        ts = self.ts
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=ET)
        return ts.astimezone(CT)


@dataclass(frozen=True)
class GradedPathRules:
    """America/Chicago clocks. Thresholds stay frozen after the first backtest."""

    or_start: time = time(8, 30)
    or_end: time = time(8, 45)
    entry_start: time = time(8, 50)
    entry_end: time = time(13, 0)
    flat_ct: time = time(14, 45)
    ema_fast: int = 9
    ema_slow: int = 20
    rsi_len: int = 14
    rsi_call: float = 55.0
    rsi_put: float = 45.0
    chop_ema_pct: float = 0.0004
    chop_vwap_crosses: int = 3
    chop_lookback: int = 6
    min_bars: int = 8
    main_otm_pct: float = 0.004
    far_otm_pct: float = 0.006
    stop_pct: float = 40.0
    lock_arm_pct: float = 50.0
    lock_keep_pct: float = 10.0
    profit_lock: bool = True
    slip_pct: float = 0.04
    slip_floor_etf: float = 0.05
    slip_floor_spx: float = 0.15
    fee_etf: float = 0.65
    fee_spx: float = 1.00
    challenge_risk_frac: float = 0.25
    challenge_slots: int = 1
    challenge_daily_cap: int = 2
    auto_grades: tuple[str, ...] = ("A", "B+")

    def rules_id(self) -> str:
        return (
            f"or{self.or_start.strftime('%H%M')}-{self.or_end.strftime('%H%M')}"
            f"-{self.entry_start.strftime('%H%M')}-{self.entry_end.strftime('%H%M')}"
            f"-ema{self.ema_fast}{self.ema_slow}-rsi{self.rsi_len}"
            f"-chop{self.chop_vwap_crosses}-lock{int(self.profit_lock)}"
            f"-stop{int(self.stop_pct)}-flat{self.flat_ct.strftime('%H%M')}"
        )


PRIMARY_RULES = GradedPathRules()

RULES_TEXT = (
    "SPX, SPY, and QQQ, calls and puts, 0DTE, alert-only / paper. "
    "The opening range is 8:30–8:45 AM CT. After that, Path A is the first "
    "5-minute close through the range. Path B is a later continuation that is "
    "still outside the range, on the trend side of VWAP, with the 9 EMA on the "
    "trend side of the 20 EMA. Grade A needs VWAP, the "
    "9/20 stack, RSI (≥55 calls, ≤45 puts), and structure (opening-range break "
    "or a close through the prior bar's extreme). Grade B+ needs three of "
    "those. Grade B needs VWAP and the EMA stack. A chop filter skips tangled "
    "EMAs and bars that keep crossing VWAP. The card shows a main contract "
    "about 0.40% out of the money, a cheaper further-OTM contract still inside "
    "the expected-move band, target 1 at the next round level, target 2 at the "
    "main strike, and invalidation on a 5-minute close through the last swing. "
    "Target 1 is a displayed level. The paper exit holds for target 2, "
    "invalidation, the stop, the profit lock, or the flatten. Hard stop −40% "
    "of premium. Profit lock: once the mark is up 50%, the stop moves to +10%. "
    "Flat at 2:45 PM CT. Live OI walls can change a grade by one step when a "
    "current chain is present. The $1,000 paper challenge auto-books Grade A "
    "and B+ only, one open slot, two trades a day, one contract, and at most "
    "25% of equity at risk. If the main contract is too expensive, the far "
    "contract is used. Grade B is an alert the user can paper-pick. Never "
    "places a live order."
)


def _ema(values: list[float], length: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (length + 1.0)
    acc = values[0]
    out = [acc]
    for value in values[1:]:
        acc = value * k + acc * (1.0 - k)
        out.append(acc)
    return out


def _rsi(closes: list[float], length: int) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    if len(closes) <= length:
        return out
    gains = 0.0
    losses = 0.0
    for i in range(1, length + 1):
        delta = closes[i] - closes[i - 1]
        if delta >= 0:
            gains += delta
        else:
            losses -= delta
    avg_gain = gains / length
    avg_loss = losses / length
    out[length] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
    for i in range(length + 1, len(closes)):
        delta = closes[i] - closes[i - 1]
        gain = max(delta, 0.0)
        loss = max(-delta, 0.0)
        avg_gain = (avg_gain * (length - 1) + gain) / length
        avg_loss = (avg_loss * (length - 1) + loss) / length
        out[i] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
    return out


def _vwap_at(session: list[Bar]) -> list[float]:
    num = 0.0
    den = 0.0
    out: list[float] = []
    for bar in session:
        typical = (bar.high + bar.low + bar.close) / 3.0
        vol = bar.volume if bar.volume > 0 else 1.0
        num += typical * vol
        den += vol
        out.append(num / den if den else bar.close)
    return out


def rth_bars(bars: Iterable[Bar]) -> list[Bar]:
    kept = [bar for bar in bars if time(8, 30) <= bar.ct().time() < time(15, 0)]
    kept.sort(key=lambda bar: bar.ct())
    return kept


def group_sessions(bars: Iterable[Bar]) -> dict[date, list[Bar]]:
    out: dict[date, list[Bar]] = {}
    for bar in rth_bars(bars):
        out.setdefault(bar.ct().date(), []).append(bar)
    return out


def bar_is_closed(bar: Bar, now: datetime, *, minutes: int = 5) -> bool:
    moment = now if now.tzinfo else now.replace(tzinfo=CT)
    return moment.astimezone(CT) >= bar.ct() + timedelta(minutes=minutes)


def closed_session(session: list[Bar], now: datetime | None, *, minutes: int = 5) -> list[Bar]:
    if now is None:
        return list(session)
    return [bar for bar in session if bar_is_closed(bar, now, minutes=minutes)]


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def model_option(
    spot: float,
    strike: float,
    minutes_left: float,
    iv: float,
    right: str,
) -> float:
    """Black-Scholes 0DTE mark. Used when a real option bar is absent."""
    if spot <= 0 or strike <= 0:
        return 0.0
    call = str(right).upper().startswith("C")
    intrinsic = max(0.0, spot - strike) if call else max(0.0, strike - spot)
    if minutes_left <= 0 or iv <= 0:
        return max(0.01, intrinsic)
    t = max(minutes_left, 0.5) / (252.0 * 390.0)
    vol = iv * math.sqrt(t)
    d1 = (math.log(spot / strike) + 0.5 * iv * iv * t) / vol
    d2 = d1 - vol
    if call:
        price = spot * _norm_cdf(d1) - strike * _norm_cdf(d2)
    else:
        price = strike * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
    return max(0.01, price)


def minutes_left(moment: datetime, flat: time = time(15, 0)) -> float:
    clock = moment.astimezone(CT).time() if moment.tzinfo else moment.time()
    close_min = flat.hour * 60 + flat.minute
    now_min = clock.hour * 60 + clock.minute
    return float(max(1, close_min - now_min))


def iv_for(symbol: str, vix: float | None, vix1d: float | None = None) -> float:
    """0DTE model IV. Prefer VIX1D; fall back to VIX, then a static default."""
    raw = vix1d if vix1d and vix1d > 0 else vix
    if raw and raw > 0:
        base = raw / 100.0
        if symbol == "QQQ":
            return max(0.10, base * 1.25)
        if symbol == "SPY":
            return max(0.08, base * 1.05)
        return max(0.08, base)
    return MODEL_IV_FALLBACK.get(symbol, 0.18)


def expected_move(spot: float, vix: float | None, vix1d: float | None = None) -> float:
    raw = vix1d if vix1d and vix1d > 0 else vix
    vol = (raw / 100.0) if raw and raw > 0 else 0.16
    return spot * vol / math.sqrt(252.0)


def _round_to_step(value: float, step: float, *, mode: str) -> float:
    if step <= 0:
        return value
    n = value / step
    if mode == "down":
        return math.floor(n + 1e-9) * step
    if mode == "up":
        return math.ceil(n - 1e-9) * step
    return round(n) * step


def pick_strikes(
    symbol: str,
    spot: float,
    right: str,
    *,
    vix: float | None = None,
    vix1d: float | None = None,
    rules: GradedPathRules | None = None,
) -> dict[str, float]:
    rules = rules or PRIMARY_RULES
    step = STRIKE_STEP.get(symbol, 1.0)
    put = str(right).upper().startswith("P")
    main_dist = max(step, spot * rules.main_otm_pct)
    far_dist = max(main_dist + step, spot * rules.far_otm_pct)
    band = expected_move(spot, vix, vix1d)
    far_dist = min(far_dist, max(main_dist + step, band * 0.90))
    if put:
        main = _round_to_step(spot - main_dist, step, mode="down")
        far = _round_to_step(spot - far_dist, step, mode="down")
        if main >= spot:
            main = _round_to_step(spot - step, step, mode="down")
        if far >= main:
            far = main - step
    else:
        main = _round_to_step(spot + main_dist, step, mode="up")
        far = _round_to_step(spot + far_dist, step, mode="up")
        if main <= spot:
            main = _round_to_step(spot + step, step, mode="up")
        if far <= main:
            far = main + step
    return {"main": float(main), "far": float(far), "band": float(band)}


def two_targets(symbol: str, spot: float, right: str, main_strike: float) -> tuple[float, float]:
    step = ROUND_STEP.get(symbol, 1.0)
    put = str(right).upper().startswith("P")
    if put:
        t1 = _round_to_step(spot - 1e-6, step, mode="down")
        if t1 >= spot - 1e-9:
            t1 = spot - step
        t2 = float(main_strike)
        if t2 >= t1:
            t2 = t1 - step
    else:
        t1 = _round_to_step(spot + 1e-6, step, mode="up")
        if t1 <= spot + 1e-9:
            t1 = spot + step
        t2 = float(main_strike)
        if t2 <= t1:
            t2 = t1 + step
    return float(t1), float(t2)


def _swing_level(session: list[Bar], index: int, *, kind: str) -> float:
    """Last 1-bar swing high/low strictly before ``index``, else the session extreme."""
    found: float | None = None
    for i in range(1, index):
        if i + 1 >= index:
            break
        if kind == "high":
            if session[i].high > session[i - 1].high and session[i].high >= session[i + 1].high:
                found = session[i].high
        else:
            if session[i].low < session[i - 1].low and session[i].low <= session[i + 1].low:
                found = session[i].low
    if found is not None:
        return float(found)
    window = session[:index]
    if not window:
        return session[index].close
    if kind == "high":
        return max(bar.high for bar in window)
    return min(bar.low for bar in window)


def _opening_range(session: list[Bar], rules: GradedPathRules) -> tuple[float, float] | None:
    bars = [bar for bar in session if rules.or_start <= bar.ct().time() < rules.or_end]
    if not bars:
        return None
    return max(bar.high for bar in bars), min(bar.low for bar in bars)


def _vwap_crosses(session: list[Bar], vwap: list[float], index: int, lookback: int) -> int:
    start = max(1, index - lookback + 1)
    crosses = 0
    for i in range(start, index + 1):
        prev = session[i - 1].close - vwap[i - 1]
        cur = session[i].close - vwap[i]
        if prev == 0 or cur == 0:
            continue
        if prev * cur < 0:
            crosses += 1
    return crosses


def chop_block(
    session: list[Bar],
    index: int,
    ema_fast: list[float],
    ema_slow: list[float],
    vwap: list[float],
    rules: GradedPathRules,
) -> str | None:
    close = session[index].close
    if close <= 0:
        return "bad_close"
    gap = abs(ema_fast[index] - ema_slow[index]) / close
    if gap < rules.chop_ema_pct:
        return "ema_tangled"
    if _vwap_crosses(session, vwap, index, rules.chop_lookback) >= rules.chop_vwap_crosses:
        return "vwap_whipsaw"
    return None


def _path_and_side(
    session: list[Bar],
    index: int,
    or_high: float,
    or_low: float,
) -> tuple[str, str] | None:
    bar = session[index]
    prior = session[:index]
    broke_up = any(b.close > or_high for b in prior)
    broke_dn = any(b.close < or_low for b in prior)
    if bar.close > or_high and not broke_up:
        return "A", "C"
    if bar.close < or_low and not broke_dn:
        return "A", "P"
    if index < 1:
        return None
    prev = session[index - 1]
    # Path B is a continuation after the range has already broken. Structure
    # (a close through the prior extreme) is scored separately so Grade B can
    # still print when VWAP and the EMA stack agree.
    if broke_dn and bar.close < or_low:
        return "B", "P"
    if broke_up and bar.close > or_high:
        return "B", "C"
    return None


def grade_setup(
    *,
    side: str,
    close: float,
    vwap: float,
    ema_fast: float,
    ema_slow: float,
    rsi: float | None,
    structure: bool,
    rules: GradedPathRules | None = None,
    wall_bias: str | None = None,
) -> dict[str, Any]:
    rules = rules or PRIMARY_RULES
    call = side == "C"
    bits = {
        "vwap": close > vwap if call else close < vwap,
        "ema": ema_fast > ema_slow if call else ema_fast < ema_slow,
        "rsi": (rsi is not None and rsi >= rules.rsi_call) if call else (rsi is not None and rsi <= rules.rsi_put),
        "structure": bool(structure),
    }
    score = sum(1 for ok in bits.values() if ok)
    grade = None
    if score >= 4:
        grade = "A"
    elif score >= 3:
        grade = "B+"
    elif bits["vwap"] and bits["ema"]:
        grade = "B"
    if grade and wall_bias == "with" and grade == "B+":
        grade = "A"
    elif grade and wall_bias == "with" and grade == "B":
        grade = "B+"
    elif grade and wall_bias == "against":
        grade = {"A": "B+", "B+": "B", "B": None}[grade]
    return {"grade": grade, "score": score, "bits": bits, "wall_bias": wall_bias}


def wall_bias_for(side: str, spot: float, walls: dict[str, Any] | None) -> str | None:
    if not walls:
        return None
    call_wall = walls.get("call_wall")
    put_wall = walls.get("put_wall")
    try:
        call_wall_f = float(call_wall) if call_wall is not None else None
        put_wall_f = float(put_wall) if put_wall is not None else None
    except (TypeError, ValueError):
        return None
    if side == "C":
        if call_wall_f and call_wall_f > spot:
            return "with"
        if put_wall_f and spot < put_wall_f:
            return "against"
    else:
        if put_wall_f and put_wall_f < spot:
            return "with"
        if call_wall_f and spot > call_wall_f:
            return "against"
    return None


def inspect_bar(
    session: list[Bar],
    index: int,
    *,
    symbol: str,
    rules: GradedPathRules | None = None,
    vix: float | None = None,
    vix1d: float | None = None,
    walls: dict[str, Any] | None = None,
    prior_bars: list[Bar] | None = None,
) -> dict[str, Any] | None:
    """Return a graded card for this closed bar, or None."""
    rules = rules or PRIMARY_RULES
    if index < rules.min_bars or index >= len(session):
        return None
    clock = session[index].ct().time()
    if clock < rules.entry_start or clock >= rules.entry_end:
        return None
    opening = _opening_range(session[: index + 1], rules)
    if opening is None:
        return None
    or_high, or_low = opening
    hist = list(prior_bars or []) + session[: index + 1]
    closes = [bar.close for bar in hist]
    ema_fast_hist = _ema(closes, rules.ema_fast)
    ema_slow_hist = _ema(closes, rules.ema_slow)
    rsi_hist = _rsi(closes, rules.rsi_len)
    # Align hist indicators to the session index.
    ema_fast = ema_fast_hist[-len(session[: index + 1]) :]
    ema_slow = ema_slow_hist[-len(session[: index + 1]) :]
    rsi = rsi_hist[-len(session[: index + 1]) :]
    vwap = _vwap_at(session[: index + 1])
    blocked = chop_block(session, index, ema_fast, ema_slow, vwap, rules)
    if blocked:
        return None
    path_side = _path_and_side(session, index, or_high, or_low)
    if path_side is None:
        return None
    path, side = path_side
    bar = session[index]
    if path == "A":
        structure = True
    elif index >= 1 and side == "P":
        structure = bar.close < session[index - 1].low
    elif index >= 1:
        structure = bar.close > session[index - 1].high
    else:
        structure = False
    graded = grade_setup(
        side=side,
        close=bar.close,
        vwap=vwap[index],
        ema_fast=ema_fast[index],
        ema_slow=ema_slow[index],
        rsi=rsi[index],
        structure=structure,
        rules=rules,
        wall_bias=wall_bias_for(side, bar.close, walls),
    )
    if not graded["grade"]:
        return None
    strikes = pick_strikes(symbol, bar.close, side, vix=vix, vix1d=vix1d, rules=rules)
    t1, t2 = two_targets(symbol, bar.close, side, strikes["main"])
    invalidation = _swing_level(session, index, kind="high" if side == "P" else "low")
    iv = iv_for(symbol, vix, vix1d)
    left = minutes_left(bar.ct())
    main_mid = model_option(bar.close, strikes["main"], left, iv, side)
    far_mid = model_option(bar.close, strikes["far"], left, iv, side)
    right_word = "C" if side == "C" else "P"
    root = "SPXW" if symbol == "SPX" else symbol
    return {
        "symbol": symbol,
        "path": path,
        "grade": graded["grade"],
        "score": graded["score"],
        "bits": graded["bits"],
        "side": side,
        "right": right_word,
        "spot": round(bar.close, 2),
        "time_ct": bar.ct().strftime("%H:%M"),
        "or_high": round(or_high, 2),
        "or_low": round(or_low, 2),
        "vwap": round(vwap[index], 2),
        "ema_fast": round(ema_fast[index], 2),
        "ema_slow": round(ema_slow[index], 2),
        "rsi": None if rsi[index] is None else round(float(rsi[index]), 1),
        "main_strike": strikes["main"],
        "far_strike": strikes["far"],
        "main_mid": round(main_mid, 2),
        "far_mid": round(far_mid, 2),
        "target_1": round(t1, 2),
        "target_2": round(t2, 2),
        "invalidation": round(invalidation, 2),
        "invalidation_rule": (
            f"5m close > {invalidation:.2f}" if side == "P" else f"5m close < {invalidation:.2f}"
        ),
        "main_label": f"{root} {strikes['main']:.0f}{right_word} 0DTE",
        "far_label": f"{root} {strikes['far']:.0f}{right_word} 0DTE",
        "iv": round(iv, 4),
        "pricing": "black_scholes_model",
        "walls_used": bool(walls),
        "wall_bias": graded["wall_bias"],
        "alert_only": True,
        "orders": False,
        "paper": True,
    }


def first_signal(
    session: list[Bar],
    *,
    symbol: str,
    rules: GradedPathRules | None = None,
    vix: float | None = None,
    walls: dict[str, Any] | None = None,
    now: datetime | None = None,
    bar_minutes: int = 5,
    vix1d: float | None = None,
    prior_bars: list[Bar] | None = None,
) -> dict[str, Any] | None:
    rules = rules or PRIMARY_RULES
    closed = closed_session(session, now, minutes=bar_minutes)
    for i in range(len(closed)):
        card = inspect_bar(
            closed,
            i,
            symbol=symbol,
            rules=rules,
            vix=vix,
            vix1d=vix1d,
            walls=walls,
            prior_bars=prior_bars,
        )
        if card:
            card["index"] = i
            return card
    return None


def _slip(symbol: str, premium: float, rules: GradedPathRules) -> float:
    floor = rules.slip_floor_spx if symbol == "SPX" else rules.slip_floor_etf
    return max(floor, abs(premium) * rules.slip_pct)


def _fee(symbol: str, rules: GradedPathRules) -> float:
    return rules.fee_spx if symbol == "SPX" else rules.fee_etf


def fill_price(symbol: str, mid: float, *, side: str, rules: GradedPathRules) -> float:
    slip = _slip(symbol, mid, rules)
    if side == "buy":
        return round(mid + slip, 2)
    return round(max(0.01, mid - slip), 2)


def simulate_trade(
    session: list[Bar],
    card: dict[str, Any],
    *,
    rules: GradedPathRules | None = None,
    vix: float | None = None,
    vix1d: float | None = None,
    use_far: bool = False,
) -> dict[str, Any]:
    """Walk forward from the signal bar. Option marks are the labeled model."""
    rules = rules or PRIMARY_RULES
    symbol = str(card["symbol"])
    side = str(card["side"])
    strike = float(card["far_strike"] if use_far else card["main_strike"])
    idx = int(card["index"])
    entry_bar = session[idx]
    iv = float(card.get("iv") or iv_for(symbol, vix, vix1d))
    entry_mid = model_option(entry_bar.close, strike, minutes_left(entry_bar.ct()), iv, side)
    entry_fill = fill_price(symbol, entry_mid, side="buy", rules=rules)
    fee = _fee(symbol, rules)
    peak = entry_fill
    locked = False
    exit_fill = entry_fill
    exit_reason = "flat"
    exit_bar = entry_bar
    mfe = 0.0
    mae = 0.0
    t2 = float(card["target_2"])
    invalidation = float(card["invalidation"])
    stop_px = entry_fill * (1.0 - rules.stop_pct / 100.0)
    lock_px = entry_fill * (1.0 + rules.lock_keep_pct / 100.0)
    arm_px = entry_fill * (1.0 + rules.lock_arm_pct / 100.0)

    for bar in session[idx + 1 :]:
        clock = bar.ct().time()
        mid = model_option(bar.close, strike, minutes_left(bar.ct()), iv, side)
        mark = fill_price(symbol, mid, side="sell", rules=rules)
        peak = max(peak, mark)
        mfe = max(mfe, (peak - entry_fill) / entry_fill * 100.0)
        mae = min(mae, (mark - entry_fill) / entry_fill * 100.0)
        if rules.profit_lock and peak >= arm_px:
            locked = True
        hit_t2 = bar.low <= t2 if side == "P" else bar.high >= t2
        invalid = bar.close > invalidation if side == "P" else bar.close < invalidation
        reason = None
        if hit_t2:
            reason = "target_2"
        elif invalid:
            reason = "invalidation"
        elif locked and mark <= lock_px:
            reason = "profit_lock"
        elif mark <= stop_px:
            reason = "stop"
        elif clock >= rules.flat_ct:
            reason = "time"
        if reason:
            exit_fill = mark
            exit_reason = reason
            exit_bar = bar
            break
        exit_fill = mark
        exit_bar = bar
        exit_reason = "time"
    pnl_pct = (exit_fill - entry_fill) / entry_fill * 100.0 if entry_fill else 0.0
    dollars = (exit_fill - entry_fill) * 100.0 - 2.0 * fee
    return {
        **card,
        "contract": "far" if use_far else "main",
        "strike": strike,
        "entry_mid": round(entry_mid, 2),
        "entry_fill": entry_fill,
        "exit_fill": round(exit_fill, 2),
        "exit_reason": exit_reason,
        "exit_time_ct": exit_bar.ct().strftime("%H:%M"),
        "pnl_pct": round(pnl_pct, 2),
        "pnl_usd": round(dollars, 2),
        "mfe_pct": round(mfe, 2),
        "mae_pct": round(mae, 2),
        "profit_lock_armed": locked,
        "fees": round(2.0 * fee, 2),
        "pricing": "black_scholes_model",
        "date": entry_bar.ct().date().isoformat(),
    }


def summarize(trades: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(trades)
    if n == 0:
        return {
            "n": 0,
            "wins": 0,
            "losses": 0,
            "win_rate": None,
            "profit_factor": None,
            "expectancy_pct": None,
            "expectancy_usd": None,
            "max_drawdown_usd": 0.0,
            "net_usd": 0.0,
        }
    wins = [t for t in trades if float(t.get("pnl_usd") or 0) > 0]
    losses = [t for t in trades if float(t.get("pnl_usd") or 0) <= 0]
    gross_win = sum(float(t["pnl_usd"]) for t in wins)
    gross_loss = abs(sum(float(t["pnl_usd"]) for t in losses))
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for trade in trades:
        equity += float(trade["pnl_usd"])
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
    return {
        "n": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / n * 100.0, 1),
        "profit_factor": None if gross_loss == 0 else round(gross_win / gross_loss, 2),
        "expectancy_pct": round(sum(float(t["pnl_pct"]) for t in trades) / n, 2),
        "expectancy_usd": round(sum(float(t["pnl_usd"]) for t in trades) / n, 2),
        "max_drawdown_usd": round(max_dd, 2),
        "net_usd": round(sum(float(t["pnl_usd"]) for t in trades), 2),
    }


def split_half(trades: list[dict[str, Any]]) -> dict[str, Any]:
    if not trades:
        return {"h1": summarize([]), "h2": summarize([])}
    ordered = sorted(trades, key=lambda t: (t.get("date") or "", t.get("time_ct") or ""))
    mid = len(ordered) // 2
    return {"h1": summarize(ordered[:mid]), "h2": summarize(ordered[mid:])}


def by_key(trades: list[dict[str, Any]], key: str) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for trade in trades:
        groups.setdefault(str(trade.get(key) or "?"), []).append(trade)
    return {name: summarize(rows) for name, rows in sorted(groups.items())}


def challenge_sim(
    trades: list[dict[str, Any]],
    *,
    start: float = 1000.0,
    rules: GradedPathRules | None = None,
) -> dict[str, Any]:
    """$1,000 paper challenge. Auto-books A/B+ only, sane 20% risk, 1 slot."""
    rules = rules or PRIMARY_RULES
    equity = start
    peak = start
    max_dd = 0.0
    taken: list[dict[str, Any]] = []
    skipped = 0
    by_day: dict[str, int] = {}
    open_until: str | None = None
    ordered = sorted(trades, key=lambda t: (t.get("date") or "", t.get("time_ct") or "", t.get("symbol") or ""))
    for trade in ordered:
        grade = str(trade.get("grade") or "")
        day = str(trade.get("date") or "")
        if grade not in rules.auto_grades:
            skipped += 1
            continue
        if by_day.get(day, 0) >= rules.challenge_daily_cap:
            skipped += 1
            continue
        stamp = f"{day} {trade.get('time_ct')}"
        if open_until and stamp < open_until:
            skipped += 1
            continue
        debit = float(trade["entry_fill"]) * 100.0
        used = trade
        if debit <= 0 or debit > equity * rules.challenge_risk_frac:
            far = trade.get("far_trade")
            if isinstance(far, dict):
                far_debit = float(far["entry_fill"]) * 100.0
                if 0 < far_debit <= equity * rules.challenge_risk_frac:
                    used = far
                    debit = far_debit
                else:
                    skipped += 1
                    continue
            else:
                skipped += 1
                continue
        pnl = float(used["pnl_usd"])
        equity += pnl
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
        by_day[day] = by_day.get(day, 0) + 1
        open_until = f"{day} {used.get('exit_time_ct')}"
        taken.append({**used, "equity_after": round(equity, 2)})
        if equity < 50:
            break
    return {
        "start": start,
        "end": round(equity, 2),
        "return_pct": round((equity - start) / start * 100.0, 1),
        "trades": len(taken),
        "skipped": skipped,
        "max_drawdown_usd": round(max_dd, 2),
        "max_drawdown_pct": round(max_dd / start * 100.0, 1) if start else 0.0,
        "fills": taken,
    }


def format_card(card: dict[str, Any]) -> str:
    path = card.get("path") or "?"
    grade = card.get("grade") or "?"
    return (
        f"🚀 / Path {path} / Grade {grade}\n"
        f"{card.get('main_label')} · ${float(card.get('main_mid') or 0):.2f}\n"
        f"Far in-band: {card.get('far_label')} · ${float(card.get('far_mid') or 0):.2f}\n"
        f"Levels\n"
        f"• Target 🎯 {card.get('target_1')}\n"
        f"• Target 🎯 {card.get('target_2')}\n"
        f"❌ {card.get('invalidation_rule')}\n"
        f"Paper trade · not advice · ALERT-ONLY"
    )
