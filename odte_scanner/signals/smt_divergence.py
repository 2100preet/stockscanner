"""SMT Divergence: alert-only intraday swings between correlated index ETFs.

Compares confirmed swing highs and swing lows on a pair (SPY/QQQ, SPY/IWM).
A bearish divergence is a higher high on one symbol against a lower high on
the other at the same swing, within one bar. A bullish divergence is a lower
low against a higher low. Swings are confirmed by two later completed bars
(the 1–2 bar confirmation) and must sit at least 15 minutes apart on 5-minute
bars or 30 minutes apart on 15-minute bars. The prior reference is the previous
confirmed swing, or the session high/low when the open has not formed a swing yet.

The intraday feed is 1-minute or 5-minute (Tradier timesales, then Yahoo).
5-minute bars are used directly. 1-minute bars are aggregated to 5-minute, and
either feed is aggregated to 15-minute. Only completed regular-session bars
are read. Alerts go out on weekdays from 8:45 AM to 2:55 PM CT.

Each divergence is sent once per session. The dedupe key is
(pair, direction, timeframe, pivot timestamps). Delivery uses the shared
Telegram notifier. This module never imports a broker, Sniper, Diamond, or an
order router, and it never places a live or paper order.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

CT = ZoneInfo("America/Chicago")
ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parents[2]
DAY_STORE = ROOT / "outputs" / "smt_divergence_day.json"

LABEL = "SMT Divergence"
NOTE = (
    "Alert only. Telegram message when a confirmed 5m or 15m swing diverges "
    "between SPY and QQQ or SPY and IWM. Never places an order."
)

DEFAULT_PAIRS: tuple[tuple[str, str], ...] = (("SPY", "QQQ"), ("SPY", "IWM"))
TIMEFRAMES: tuple[str, ...] = ("5m", "15m")
CONFIRM_BARS = 2
_BAR_MINUTES = {"5m": 5, "15m": 15}
_SEPARATION_MINUTES = {"5m": 15, "15m": 30}

RTH_START = dtime(8, 30)
RTH_END = dtime(15, 0)
WINDOW_START = dtime(8, 45)
WINDOW_END = dtime(14, 55)
LOOKBACK_DAYS = 2
POLL_SEC = 30
QUIET_POLL_SEC = 300

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass(frozen=True)
class Bar:
    t: datetime
    o: float
    h: float
    l: float
    c: float
    v: float


@dataclass(frozen=True)
class Swing:
    t: datetime
    price: float
    index: int
    kind: str
    source: str


def _as_ct(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=CT)
    return moment.astimezone(CT)


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or math.isinf(number):
        return None
    return number


def _as_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    elif hasattr(value, "to_pydatetime"):
        try:
            moment = value.to_pydatetime()
        except Exception:  # noqa: BLE001
            return None
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=CT)
    return moment.astimezone(CT)


def env_flag(name: str, default: bool = True) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off"}


def telegram_enabled() -> bool:
    return env_flag("SMT_DIVERGENCE_TELEGRAM", True)


def smt_enabled(config: Mapping[str, Any] | None) -> bool:
    actions = dict((config or {}).get("actions") or {})
    return bool(actions.get("smt_divergence_enabled", True))


def resolve_pairs(config: Mapping[str, Any] | None = None) -> list[tuple[str, str]]:
    """Configured pairs. A missing key keeps SPY/QQQ and SPY/IWM."""
    actions = dict((config or {}).get("actions") or {})
    if "smt_divergence_pairs" not in actions:
        return [tuple(pair) for pair in DEFAULT_PAIRS]
    raw = actions.get("smt_divergence_pairs")
    if isinstance(raw, str):
        raw = [part for part in raw.split(";") if part.strip()] or [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    pairs: list[tuple[str, str]] = []
    for item in raw:
        if isinstance(item, str):
            parts = [p.strip().upper() for p in item.replace("/", " ").replace(",", " ").split() if p.strip()]
        elif isinstance(item, (list, tuple)):
            parts = [str(p).strip().upper() for p in item if str(p).strip()]
        else:
            continue
        if len(parts) >= 2 and parts[0] != parts[1]:
            pair = (parts[0], parts[1])
            if pair not in pairs:
                pairs.append(pair)
    return pairs


def pivots_separated(earlier: datetime, later: datetime, timeframe: str) -> bool:
    """True when ``later`` is at least the timeframe's minimum swing gap after ``earlier``."""
    minutes = _SEPARATION_MINUTES.get(timeframe)
    if minutes is None:
        return False
    return _as_ct(later) - _as_ct(earlier) >= timedelta(minutes=minutes)


def in_alert_window(moment: datetime) -> bool:
    """Weekdays 8:45 AM–2:55 PM CT (9:45 AM–3:55 PM ET)."""
    local = _as_ct(moment)
    if local.weekday() >= 5:
        return False
    return WINDOW_START <= local.time() <= WINDOW_END


def _in_rth(moment: datetime) -> bool:
    local = _as_ct(moment)
    if local.weekday() >= 5:
        return False
    return RTH_START <= local.time() < RTH_END


def _coerce_bar(item: Any) -> Bar | None:
    if isinstance(item, Bar):
        return Bar(_as_ct(item.t), item.o, item.h, item.l, item.c, item.v)
    if not isinstance(item, Mapping):
        return None
    moment = _as_dt(item.get("t") or item.get("time") or item.get("timestamp"))
    if moment is None:
        return None
    o = _num(item.get("o", item.get("open")))
    h = _num(item.get("h", item.get("high")))
    l = _num(item.get("l", item.get("low")))
    c = _num(item.get("c", item.get("close")))
    if None in (o, h, l, c) or h < l:
        return None
    v = _num(item.get("v", item.get("volume"))) or 0.0
    return Bar(moment, float(o), float(h), float(l), float(c), float(v))


def _normalize(raw: Iterable[Any] | None) -> list[Bar]:
    by_time: dict[datetime, Bar] = {}
    for item in raw or []:
        bar = _coerce_bar(item)
        if bar is not None:
            by_time[bar.t] = bar
    return [by_time[key] for key in sorted(by_time)]


def infer_minutes(bars: Iterable[Bar]) -> int:
    """Median spacing of the feed: 1, 5, or 15 minutes."""
    ordered = list(bars)
    if len(ordered) < 2:
        return 5
    deltas = sorted(
        (ordered[i + 1].t - ordered[i].t).total_seconds()
        for i in range(len(ordered) - 1)
        if ordered[i + 1].t > ordered[i].t
    )
    if not deltas:
        return 5
    median = deltas[len(deltas) // 2]
    if median <= 90:
        return 1
    if median <= 7 * 60:
        return 5
    if median <= 20 * 60:
        return 15
    return 5


def _floor(moment: datetime, minutes: int) -> datetime:
    local = _as_ct(moment).replace(second=0, microsecond=0)
    total = local.hour * 60 + local.minute
    floored = total - (total % minutes)
    return local.replace(hour=floored // 60, minute=floored % 60)


def aggregate_bars(bars: Iterable[Bar], source_minutes: int, target_minutes: int) -> list[Bar]:
    """Bucket completed bars. A bucket is kept only when every source bar is present."""
    ordered = list(bars)
    if target_minutes == source_minutes:
        return ordered
    if target_minutes < source_minutes or source_minutes <= 0 or target_minutes % source_minutes != 0:
        return ordered
    need = target_minutes // source_minutes
    groups: dict[datetime, list[Bar]] = {}
    for bar in ordered:
        groups.setdefault(_floor(bar.t, target_minutes), []).append(bar)
    out: list[Bar] = []
    for start, group in sorted(groups.items()):
        group = sorted(group, key=lambda bar: bar.t)
        if len({bar.t for bar in group}) < need:
            continue
        out.append(
            Bar(
                t=start,
                o=group[0].o,
                h=max(bar.h for bar in group),
                l=min(bar.l for bar in group),
                c=group[-1].c,
                v=sum(bar.v for bar in group),
            )
        )
    return out


def _prepare(raw: Iterable[Any] | None, minutes: int, now: datetime | None) -> list[Bar]:
    """Completed regular-session bars for one trading day."""
    bars = _normalize(raw)
    day = None
    if now is not None:
        cutoff = _as_ct(now)
        bars = [bar for bar in bars if bar.t + timedelta(minutes=minutes) <= cutoff]
        day = cutoff.date()
    elif bars:
        day = bars[-1].t.date()
    if day is None:
        return []
    return [bar for bar in bars if bar.t.date() == day and _in_rth(bar.t)]


def bars_for_timeframes(raw: Iterable[Any] | None, now: datetime) -> dict[str, list[Bar]]:
    """5-minute bars plus 15-minute bars aggregated from the 1m/5m feed."""
    bars = _normalize(raw)
    if not bars:
        return {"5m": [], "15m": []}
    source = infer_minutes(bars)
    closed = _prepare(bars, source, now)
    if source <= 1:
        five = aggregate_bars(closed, 1, 5)
        fifteen = aggregate_bars(five, 5, 15)
    elif source <= 5:
        five = closed
        fifteen = aggregate_bars(closed, 5, 15)
    elif source == 15:
        five = []
        fifteen = closed
    else:
        five = []
        fifteen = []
    return {"5m": five, "15m": fifteen}


def _swings(bars: list[Bar], kind: str, confirm: int) -> list[Swing]:
    """Fractal pivots. ``confirm`` completed bars on each side must not take out the extreme."""
    found: list[Swing] = []
    count = len(bars)
    if confirm < 1 or count < confirm * 2 + 1:
        return found
    for index in range(confirm, count - confirm):
        if kind == "high":
            price = bars[index].h
            if all(price > bars[j].h for j in range(index - confirm, index + confirm + 1) if j != index):
                found.append(Swing(bars[index].t, price, index, "high", "swing"))
        else:
            price = bars[index].l
            if all(price < bars[j].l for j in range(index - confirm, index + confirm + 1) if j != index):
                found.append(Swing(bars[index].t, price, index, "low", "swing"))
    return found


def _session_reference(bars: list[Bar], kind: str, before: datetime, timeframe: str) -> Swing | None:
    """Session high or low strictly before ``before`` by the minimum swing gap."""
    gap = timedelta(minutes=_SEPARATION_MINUTES[timeframe])
    cutoff = before - gap
    best_index = None
    best_price = None
    for index, bar in enumerate(bars):
        if bar.t > cutoff:
            break
        price = bar.h if kind == "high" else bar.l
        if best_price is None or (kind == "high" and price > best_price) or (kind == "low" and price < best_price):
            best_index = index
            best_price = price
    if best_index is None or best_price is None:
        return None
    bar = bars[best_index]
    return Swing(bar.t, best_price, best_index, kind, "session")


def _reference(swings: list[Swing], bars: list[Bar], current: Swing, timeframe: str) -> Swing | None:
    priors = [swing for swing in swings if swing.t < current.t and pivots_separated(swing.t, current.t, timeframe)]
    if priors:
        return max(priors, key=lambda swing: swing.t)
    return _session_reference(bars, current.kind, current.t, timeframe)


def _closest(swings: list[Swing], when: datetime, tolerance: timedelta) -> Swing | None:
    best = None
    best_key = None
    for swing in swings:
        delta = abs((swing.t - when).total_seconds())
        if delta > tolerance.total_seconds():
            continue
        key = (delta, swing.t)
        if best_key is None or key < best_key:
            best = swing
            best_key = key
    return best


def _aligned_reference(
    swings: list[Swing],
    bars: list[Bar],
    leader_ref: Swing,
    other_curr: Swing,
    timeframe: str,
    tolerance: timedelta,
) -> Swing | None:
    """Paired reference inside ±1 bar of the leader reference, still a full gap before the current swing."""
    candidates = [
        swing
        for swing in swings
        if abs(swing.t - leader_ref.t) <= tolerance
        and swing.t < other_curr.t
        and pivots_separated(swing.t, other_curr.t, timeframe)
    ]
    if candidates:
        return min(candidates, key=lambda swing: (abs((swing.t - leader_ref.t).total_seconds()), swing.t))
    if leader_ref.source != "session":
        return None
    window = [
        bar
        for bar in bars
        if abs(bar.t - leader_ref.t) <= tolerance
        and bar.t < other_curr.t
        and pivots_separated(bar.t, other_curr.t, timeframe)
    ]
    if not window:
        return None
    if leader_ref.kind == "high":
        bar = min(window, key=lambda item: (-item.h, item.t))
        price = bar.h
    else:
        bar = min(window, key=lambda item: (item.l, item.t))
        price = bar.l
    return Swing(bar.t, price, -1, leader_ref.kind, "session")


def _leg(symbol: str, current: Swing, reference: Swing, role: str) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "role": role,
        "kind": current.kind,
        "price": current.price,
        "time": current.t,
        "prior_price": reference.price,
        "prior_time": reference.t,
        "reference": reference.source,
    }


def _divergence_key(pair: str, direction: str, timeframe: str, legs: list[dict[str, Any]]) -> str:
    stamps = ",".join(
        f"{leg['symbol']}:{leg['prior_time'].isoformat()}>{leg['time'].isoformat()}" for leg in legs
    )
    return f"{pair}|{direction}|{timeframe}|{stamps}"


def _collect(
    swings_a: list[Swing],
    swings_b: list[Swing],
    bars_a: list[Bar],
    bars_b: list[Bar],
    *,
    kind: str,
    timeframe: str,
    symbol_a: str,
    symbol_b: str,
    direction: str,
) -> list[dict[str, Any]]:
    tolerance = timedelta(minutes=_BAR_MINUTES[timeframe])
    leader_role = "higher high" if kind == "high" else "lower low"
    other_role = "lower high" if kind == "high" else "higher low"
    found: list[dict[str, Any]] = []
    used: set[tuple[Any, ...]] = set()
    sides = (
        (swings_a, swings_b, bars_a, bars_b, symbol_a, symbol_b),
        (swings_b, swings_a, bars_b, bars_a, symbol_b, symbol_a),
    )
    for leader_swings, other_swings, leader_bars, other_bars, leader, other in sides:
        for current in leader_swings:
            reference = _reference(leader_swings, leader_bars, current, timeframe)
            if reference is None:
                continue
            if kind == "high" and not current.price > reference.price:
                continue
            if kind == "low" and not current.price < reference.price:
                continue
            other_current = _closest(other_swings, current.t, tolerance)
            if other_current is None:
                continue
            other_reference = _aligned_reference(
                other_swings, other_bars, reference, other_current, timeframe, tolerance
            )
            if other_reference is None:
                continue
            if kind == "high" and not other_current.price < other_reference.price:
                continue
            if kind == "low" and not other_current.price > other_reference.price:
                continue
            identity = tuple(
                sorted(
                    (
                        (leader, reference.t.isoformat(), current.t.isoformat()),
                        (other, other_reference.t.isoformat(), other_current.t.isoformat()),
                    )
                )
            )
            if identity in used:
                continue
            used.add(identity)
            by_symbol = {
                leader: _leg(leader, current, reference, leader_role),
                other: _leg(other, other_current, other_reference, other_role),
            }
            legs = [by_symbol[symbol_a], by_symbol[symbol_b]]
            pair = f"{symbol_a}/{symbol_b}"
            found.append(
                {
                    "pair": pair,
                    "direction": direction,
                    "timeframe": timeframe,
                    "symbol_a": symbol_a,
                    "symbol_b": symbol_b,
                    "legs": legs,
                    "key": _divergence_key(pair, direction, timeframe, legs),
                }
            )
    return found


def detect_divergences(
    bars_a: Iterable[Any] | None,
    bars_b: Iterable[Any] | None,
    *,
    timeframe: str,
    symbol_a: str,
    symbol_b: str,
    confirm: int = CONFIRM_BARS,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Confirmed bullish and bearish SMT divergences on one timeframe.

    ``bars_*`` are completed bars of ``timeframe`` (already aggregated when the
    feed is finer). Pass ``now`` to drop a bar that has not closed yet.
    """
    if timeframe not in _BAR_MINUTES:
        return []
    minutes = _BAR_MINUTES[timeframe]
    series_a = _prepare(bars_a, minutes, now)
    series_b = _prepare(bars_b, minutes, now)
    if len(series_a) < confirm * 2 + 1 or len(series_b) < confirm * 2 + 1:
        return []
    found = _collect(
        _swings(series_a, "high", confirm),
        _swings(series_b, "high", confirm),
        series_a,
        series_b,
        kind="high",
        timeframe=timeframe,
        symbol_a=symbol_a,
        symbol_b=symbol_b,
        direction="BEARISH",
    )
    found.extend(
        _collect(
            _swings(series_a, "low", confirm),
            _swings(series_b, "low", confirm),
            series_a,
            series_b,
            kind="low",
            timeframe=timeframe,
            symbol_a=symbol_a,
            symbol_b=symbol_b,
            direction="BULLISH",
        )
    )
    for signal in found:
        signal["current"] = {symbol_a: series_a[-1].c, symbol_b: series_b[-1].c}
    found.sort(key=lambda signal: (signal["legs"][0]["time"], signal["legs"][1]["time"]))
    return found


def _fmt_px(value: float) -> str:
    return f"${value:.2f}"


def _fmt_ts(moment: datetime) -> str:
    local = _as_ct(moment)
    hour = local.hour
    suffix = "AM" if hour < 12 else "PM"
    hour12 = hour % 12 or 12
    return f"{_MONTHS[local.month - 1]} {local.day}, {hour12}:{local.minute:02d} {suffix} CT"


def _reference_label(leg: Mapping[str, Any]) -> str:
    if leg.get("reference") == "session":
        return "session high" if leg.get("kind") == "high" else "session low"
    return "prior swing high" if leg.get("kind") == "high" else "prior swing low"


def format_alert(signal: Mapping[str, Any]) -> str:
    """Readable Telegram body: label, pair, direction, timeframe, pivots, current prices."""
    pair = str(signal.get("pair") or "")
    direction = str(signal.get("direction") or "")
    timeframe = str(signal.get("timeframe") or "")
    lines = [
        f"{LABEL} · {pair} · {direction} · {timeframe}",
        "ALERT ONLY — no order placed",
    ]
    for leg in signal.get("legs") or []:
        lines.append(
            f"{leg['symbol']} {leg['role']} {_fmt_px(float(leg['price']))} at {_fmt_ts(leg['time'])}"
            f" vs {_reference_label(leg)} {_fmt_px(float(leg['prior_price']))} at {_fmt_ts(leg['prior_time'])}"
        )
    current = signal.get("current") or {}
    symbol_a = str(signal.get("symbol_a") or "")
    symbol_b = str(signal.get("symbol_b") or "")
    if symbol_a in current and symbol_b in current:
        lines.append(f"Now: {symbol_a} {_fmt_px(float(current[symbol_a]))} · {symbol_b} {_fmt_px(float(current[symbol_b]))}")
    return "\n".join(lines)


# ================================================================= data (read only)


def _parse_tradier_bars(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        raw = row.get("time") or row.get("timestamp")
        try:
            moment = datetime.fromisoformat(str(raw))
        except (TypeError, ValueError):
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=ET)
        prices = [_num(row.get(key)) for key in ("open", "high", "low", "close")]
        if None in prices:
            continue
        out.append(
            {
                "t": moment.astimezone(CT),
                "o": prices[0],
                "h": prices[1],
                "l": prices[2],
                "c": prices[3],
                "v": _num(row.get("volume")) or 0.0,
            }
        )
    return out


def _bars_from_tradier(symbol: str, now: datetime) -> list[dict[str, Any]] | None:
    """Tradier timesales. 5-minute first, then 1-minute. Both are regular-session bars."""
    from odte_scanner.data.tradier import access_token_from_env, fetch_timesales

    if not access_token_from_env():
        return None
    et = _as_ct(now).astimezone(ET)
    start = (et - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d 09:30")
    end = et.strftime("%Y-%m-%d %H:%M")
    for interval in ("5min", "1min"):
        res = fetch_timesales(
            symbol,
            interval=interval,
            start=start,
            end=end,
            session_filter="open",
            timeout=10.0,
        )
        if not res.get("ok"):
            continue
        bars = _parse_tradier_bars(res.get("bars") or [])
        if bars:
            return bars
    return None


def _bars_from_yahoo(symbol: str, now: datetime) -> list[dict[str, Any]] | None:
    import requests

    response = requests.get(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
        params={"interval": "5m", "range": "5d"},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=10.0,
    )
    response.raise_for_status()
    result = ((response.json() or {}).get("chart") or {}).get("result") or []
    if not result:
        return None
    blob = result[0]
    quote = ((blob.get("indicators") or {}).get("quote") or [{}])[0]
    out: list[dict[str, Any]] = []
    for index, ts in enumerate(blob.get("timestamp") or []):
        prices = [_num((quote.get(key) or [None] * (index + 1))[index]) for key in ("open", "high", "low", "close")]
        if None in prices:
            continue
        moment = datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(CT)
        if not _in_rth(moment):
            continue
        volume = _num((quote.get("volume") or [None] * (index + 1))[index]) or 0.0
        out.append({"t": moment, "o": prices[0], "h": prices[1], "l": prices[2], "c": prices[3], "v": volume})
    return out or None


def fetch_bars(symbol: str, now: datetime) -> list[dict[str, Any]] | None:
    """Intraday bars for one symbol. Tradier 5m/1m, then Yahoo 5m. Read only."""
    try:
        bars = _bars_from_tradier(symbol, now)
        if bars:
            return bars
    except Exception as exc:  # noqa: BLE001
        logger.info("smt tradier bars %s: %s", symbol, exc)
    try:
        return _bars_from_yahoo(symbol, now)
    except Exception as exc:  # noqa: BLE001
        logger.info("smt yahoo bars %s: %s", symbol, exc)
        return None


# ================================================================= state


def read_state(path: Path | None = None) -> dict[str, Any]:
    from odte_scanner.json_util import load_json_state

    blob = load_json_state(path or DAY_STORE)
    return blob if isinstance(blob, dict) else {}


def write_state(state: dict[str, Any], path: Path | None = None) -> None:
    from odte_scanner.json_util import atomic_write_text, dumps_strict

    dest = path or DAY_STORE
    dest.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(dest, dumps_strict(state, default=str))


def _roll_day(state: dict[str, Any], day: str) -> dict[str, Any]:
    if state.get("day") == day:
        state["seen"] = [str(key) for key in (state.get("seen") or [])]
        if not isinstance(state.get("alerts"), list):
            state["alerts"] = []
        return state
    return {"day": day, "seen": [], "alerts": []}


def _record(signal: Mapping[str, Any], text: str, sent: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    pivots = []
    for leg in signal.get("legs") or []:
        pivots.append(
            {
                "symbol": leg["symbol"],
                "role": leg["role"],
                "price": leg["price"],
                "time": _as_ct(leg["time"]).isoformat(),
                "prior_price": leg["prior_price"],
                "prior_time": _as_ct(leg["prior_time"]).isoformat(),
                "reference": leg["reference"],
            }
        )
    return {
        "key": signal["key"],
        "pair": signal["pair"],
        "direction": signal["direction"],
        "timeframe": signal["timeframe"],
        "pivots": pivots,
        "current": dict(signal.get("current") or {}),
        "message": text,
        "alert_only": True,
        "orders": False,
        "telegram": {"ok": bool(sent.get("ok")), "skipped": bool(sent.get("skipped"))},
        "detected_ct": _as_ct(now).isoformat(),
    }


def _empty(*, enabled: bool, skipped: str) -> dict[str, Any]:
    return {
        "ok": True,
        "alert_only": True,
        "orders": False,
        "enabled": enabled,
        "alerts": [],
        "sent": 0,
        "skipped": skipped,
    }


def _default_send(text: str) -> dict[str, Any]:
    from odte_scanner.alerts.telegram import send_telegram_text

    return send_telegram_text(text, timeout=10.0)


def run_cycle(
    moment: datetime | None = None,
    *,
    pairs: list[tuple[str, str]] | None = None,
    bars_fn: Callable[[str, datetime], list[dict[str, Any]] | None] | None = None,
    send: Callable[[str], Mapping[str, Any]] | None = None,
    store_path: Path | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """One pass over the configured pairs. Alert only. Never places an order."""
    now = _as_ct(moment or datetime.now(timezone.utc))
    if config is not None and not smt_enabled(config):
        return _empty(enabled=False, skipped="disabled")
    pair_list = list(pairs) if pairs is not None else resolve_pairs(config)
    if not in_alert_window(now):
        return _empty(enabled=True, skipped="outside window")

    state = _roll_day(read_state(store_path), now.date().isoformat())
    seen = set(state.get("seen") or [])
    fetch = bars_fn or fetch_bars
    sender = send or _default_send
    symbols: list[str] = []
    for left, right in pair_list:
        for symbol in (left, right):
            if symbol not in symbols:
                symbols.append(symbol)
    cache: dict[str, list[Any]] = {}
    for symbol in symbols:
        try:
            cache[symbol] = list(fetch(symbol, now) or [])
        except Exception as exc:  # noqa: BLE001
            logger.info("smt bars %s: %s", symbol, exc)
            cache[symbol] = []
    frames = {symbol: bars_for_timeframes(cache[symbol], now) for symbol in symbols}

    alerts: list[dict[str, Any]] = []
    sent_n = 0
    for left, right in pair_list:
        left_frames = frames.get(left) or {}
        right_frames = frames.get(right) or {}
        for timeframe in TIMEFRAMES:
            found = detect_divergences(
                left_frames.get(timeframe) or [],
                right_frames.get(timeframe) or [],
                timeframe=timeframe,
                symbol_a=left,
                symbol_b=right,
                now=now,
            )
            for signal in found:
                key = str(signal["key"])
                if key in seen:
                    continue
                text = format_alert(signal)
                if telegram_enabled():
                    try:
                        result = dict(sender(text) or {})
                    except Exception as exc:  # noqa: BLE001
                        logger.info("smt telegram %s: %s", key, exc)
                        result = {"ok": False, "error": str(exc)[:200]}
                    if not result.get("ok"):
                        continue
                    sent_n += 1
                else:
                    result = {"ok": False, "skipped": True}
                seen.add(key)
                row = _record(signal, text, result, now)
                state.setdefault("alerts", []).append(row)
                alerts.append(row)
                logger.info("smt divergence %s %s %s (alert only)", signal["pair"], signal["direction"], timeframe)

    state["seen"] = sorted(seen)
    state["updated_at"] = now.isoformat()
    write_state(state, store_path)
    return {
        "ok": True,
        "alert_only": True,
        "orders": False,
        "enabled": True,
        "day": state["day"],
        "alerts": alerts,
        "sent": sent_n,
    }


def build_block(*, store_path: Path | None = None) -> dict[str, Any]:
    state = read_state(store_path)
    alerts = [row for row in (state.get("alerts") or []) if isinstance(row, dict)]
    return {
        "ok": True,
        "label": LABEL,
        "alert_only": True,
        "orders": False,
        "day": state.get("day"),
        "alerts": alerts,
        "telegram": telegram_enabled(),
        "updated_at": state.get("updated_at"),
        "note": NOTE,
    }


def public_block() -> dict[str, Any]:
    try:
        return build_block()
    except Exception as exc:  # noqa: BLE001
        logger.warning("smt divergence block failed: %s", exc)
        return {"ok": False, "label": LABEL, "alert_only": True, "orders": False, "alerts": [], "error": str(exc)[:200], "note": NOTE}


# ================================================================= worker thread

_worker_started = False
_worker_lock = threading.Lock()


def _sleep_for(moment: datetime) -> float:
    if in_alert_window(moment):
        return float(POLL_SEC)
    return float(QUIET_POLL_SEC)


def _worker_loop(config_path: str | None) -> None:
    logger.info("SMT Divergence started (alert only) telegram=%s", telegram_enabled())
    while True:
        started = time.monotonic()
        now = datetime.now(timezone.utc)
        if in_alert_window(now):
            try:
                from odte_scanner.config import load_config

                cfg = load_config(config_path)
                if smt_enabled(cfg):
                    run_cycle(now, pairs=resolve_pairs(cfg), config=cfg)
            except Exception as exc:  # noqa: BLE001
                logger.exception("smt divergence cycle failed: %s", exc)
        time.sleep(max(5.0, _sleep_for(now) - (time.monotonic() - started)))


def smt_loop_enabled(config_path: str | None = None) -> bool:
    if not env_flag("SMT_DIVERGENCE_LOOP", True):
        return False
    try:
        from odte_scanner.config import load_config

        return smt_enabled(load_config(config_path))
    except Exception:  # noqa: BLE001
        return True


def start_smt_divergence_worker(config_path: str | None = None) -> bool:
    """Start the alert loop once per process on its own daemon thread."""
    global _worker_started
    if (os.environ.get("SIGNAL_DESK_OFFLINE") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    if not smt_loop_enabled(config_path):
        logger.info("SMT Divergence disabled")
        return False
    with _worker_lock:
        if _worker_started:
            return False
        _worker_started = True
    threading.Thread(
        target=_worker_loop,
        args=(config_path,),
        name="smt-divergence-worker",
        daemon=True,
    ).start()
    return True
