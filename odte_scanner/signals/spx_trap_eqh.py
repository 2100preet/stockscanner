"""SPX Trap + Equal-Highs (EQH) Liquidity Scalp. Alert only.

Quick SPX call-scalp research card:

1. Trap: a failed breakdown below a weak-but-real support shelf, then a
   5-minute close back above that shelf.
2. Higher lows / higher highs after the reclaim are shown as minor confluence.
   Entry waits for the first confirmed higher low. Trend is not a separate gate.
3. Session POC / volume-profile reclaim is never an entry trigger.
4. Main confluence: untaken 1-minute equal-highs buy-side liquidity overhead.
   Touches sit within about 1–2 SPX points, with a real pullback between them.
   The most significant untaken EQH in reach beats the nearest minor cluster.
5. Target is that EQH. Stop is below the most recent higher low, or below the
   trap low. Time exit is about 60 minutes. Suggested contracts are SPXW 0DTE
   calls near the EQH or about 10 points out of the money.

This module never places, sizes, routes, or cancels an order and never imports
a broker or auto-trader. SPX stays alert-only.
"""
from __future__ import annotations

import ast
import json
import logging
import os
import threading
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

CT = ZoneInfo("America/Chicago")
ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parents[2]
STATE_PATH = ROOT / "outputs" / "spx_trap_eqh_state.json"
LOG_PATH = ROOT / "outputs" / "spx_trap_eqh_log.jsonl"
LATEST_PATH = ROOT / "outputs" / "spx_trap_eqh_latest.json"

LABEL = "SPX Trap + EQH · ALERT-ONLY"
NOTE = (
    "ALERT-ONLY / research. Never places orders. SPX stays alert-only. "
    "Intraday scan every few minutes during regular hours on trading days."
)
BACKTEST_NOTE = (
    "A 5-minute-bar backtest over Dec 2024 to Dec 2026 showed no edge over "
    "random entries, but that test could not see 1-minute equal highs, so the "
    "strategy is unproven and alert-only."
)
POC_NOTE = (
    "Session POC / volume-profile reclaim is not an entry trigger. High-volume "
    "areas can be noted later; they do not arm this scalp."
)

EQH_TOL = 2.0
EQH_PULLBACK = 3.0
EQH_MIN_REACH = 6.0
EQH_MAX_REACH = 45.0
SUPPORT_BAND = 3.0
TRAP_MIN_UNDERCUT = 0.35
TRAP_MAX_UNDERCUT = 8.0
TIME_EXIT_MIN = 60
POLL_SEC = 180
QUIET_POLL_SEC = 300
RTH_START = dtime(8, 35)
RTH_END = dtime(15, 5)
EOD_RECAP = dtime(15, 5)

FORBIDDEN_IMPORT_MARKERS = (
    "webull",
    "auto_trader",
    "sniper_live",
    "manual_stops",
    "place_stock",
    "place_option",
    "place_order",
)

_worker_started = False
_worker_lock = threading.Lock()


def _env_path(name: str, default: Path) -> Path:
    raw = (os.environ.get(name) or "").strip()
    return Path(raw) if raw else default


def state_path(path: Path | None = None) -> Path:
    return Path(path) if path is not None else _env_path("SPX_TRAP_EQH_STATE_PATH", STATE_PATH)


def log_path(path: Path | None = None) -> Path:
    return Path(path) if path is not None else _env_path("SPX_TRAP_EQH_LOG_PATH", LOG_PATH)


def latest_path(path: Path | None = None) -> Path:
    return Path(path) if path is not None else _env_path("SPX_TRAP_EQH_LATEST_PATH", LATEST_PATH)


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text())
        return data
    except Exception:  # noqa: BLE001
        return default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, default=str))


def append_log(row: dict[str, Any], path: Path | None = None) -> None:
    p = log_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as fh:
        fh.write(json.dumps(row, default=str) + "\n")


def read_log(path: Path | None = None, *, limit: int = 80) -> list[dict[str, Any]]:
    p = log_path(path)
    if not p.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in p.read_text().splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            row = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows[-max(1, int(limit)) :]


def _as_ct(value: Any) -> datetime:
    if isinstance(value, datetime):
        ts = value
    else:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=CT)
    return ts.astimezone(CT)


def _fmt_ct(value: Any) -> str:
    if not value:
        return "—"
    try:
        return _as_ct(value).strftime("%-I:%M %p CT")
    except Exception:  # noqa: BLE001
        return str(value)


def _num(value: Any) -> float | None:
    try:
        if value is None:
            return None
        out = float(value)
        if out != out:  # NaN
            return None
        return out
    except (TypeError, ValueError):
        return None


def normalize_bars(rows: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows or []:
        t = row.get("t") or row.get("time") or row.get("timestamp")
        o = _num(row.get("o", row.get("open")))
        h = _num(row.get("h", row.get("high")))
        l = _num(row.get("l", row.get("low")))
        c = _num(row.get("c", row.get("close")))
        if t is None or None in (o, h, l, c):
            continue
        out.append({"t": _as_ct(t), "o": o, "h": h, "l": l, "c": c})
    out.sort(key=lambda b: b["t"])
    return out


def session_bars(bars: list[dict[str, Any]], day: date) -> list[dict[str, Any]]:
    start = datetime.combine(day, dtime(8, 30), tzinfo=CT)
    end = datetime.combine(day, dtime(15, 0), tzinfo=CT)
    return [b for b in bars if start <= b["t"] <= end]


def closed_bars(bars: list[dict[str, Any]], now: datetime, *, minutes: int) -> list[dict[str, Any]]:
    cutoff = now.astimezone(CT) - timedelta(minutes=minutes)
    # A bar stamped at T covers [T, T+minutes). It is closed once now >= T+minutes.
    return [b for b in bars if b["t"] + timedelta(minutes=minutes) <= now.astimezone(CT) + timedelta(seconds=5)]


def aggregate_5m(bars_1m: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[datetime, dict[str, Any]] = {}
    order: list[datetime] = []
    for bar in bars_1m:
        stamp = bar["t"].replace(minute=(bar["t"].minute // 5) * 5, second=0, microsecond=0)
        if stamp not in groups:
            groups[stamp] = {"t": stamp, "o": bar["o"], "h": bar["h"], "l": bar["l"], "c": bar["c"]}
            order.append(stamp)
        else:
            g = groups[stamp]
            g["h"] = max(g["h"], bar["h"])
            g["l"] = min(g["l"], bar["l"])
            g["c"] = bar["c"]
    return [groups[k] for k in order]


def _swing_indices(bars: list[dict[str, Any]], *, kind: str, left: int, right: int) -> list[int]:
    n = len(bars)
    out: list[int] = []
    key = "h" if kind == "high" else "l"
    for i in range(n):
        lv = min(left, i)
        rv = min(right, n - 1 - i)
        if lv < 1 or rv < 1:
            continue
        v = bars[i][key]
        if kind == "high":
            if all(v >= bars[i - j][key] for j in range(1, lv + 1)) and all(
                v >= bars[i + j][key] for j in range(1, rv + 1)
            ):
                if any(v > bars[i - j][key] for j in range(1, lv + 1)) or any(
                    v > bars[i + j][key] for j in range(1, rv + 1)
                ):
                    out.append(i)
        else:
            if all(v <= bars[i - j][key] for j in range(1, lv + 1)) and all(
                v <= bars[i + j][key] for j in range(1, rv + 1)
            ):
                if any(v < bars[i - j][key] for j in range(1, lv + 1)) or any(
                    v < bars[i + j][key] for j in range(1, rv + 1)
                ):
                    out.append(i)
    return out


def find_eqh_clusters(bars_1m: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Untaken/taken equal-high clusters on 1-minute swing highs."""
    pivots = _swing_indices(bars_1m, kind="high", left=2, right=2)
    clusters: list[dict[str, Any]] = []
    used: set[int] = set()
    for a, i in enumerate(pivots):
        if a in used:
            continue
        members = [i]
        used.add(a)
        for b, j in enumerate(pivots):
            if b <= a or b in used:
                continue
            highs = [bars_1m[k]["h"] for k in members] + [bars_1m[j]["h"]]
            if max(highs) - min(highs) > EQH_TOL:
                continue
            last = members[-1]
            between = bars_1m[last + 1 : j]
            if len(between) < 2:
                continue
            pullback = min(x["l"] for x in between)
            if min(bars_1m[last]["h"], bars_1m[j]["h"]) - pullback < EQH_PULLBACK:
                continue
            span = bars_1m[j]["t"] - bars_1m[members[0]]["t"]
            if span > timedelta(minutes=90):
                continue
            members.append(j)
            used.add(b)
        if len(members) < 2:
            continue
        level = max(bars_1m[k]["h"] for k in members)
        tightness = max(bars_1m[k]["h"] for k in members) - min(bars_1m[k]["h"] for k in members)
        # Extra tags: local retests of the same pool (Dec 22 9:23 AM CT 7319.43).
        tags = list(members)
        for i in range(members[0], min(len(bars_1m), members[-1] + 3)):
            if i in tags or i <= 0 or i >= len(bars_1m) - 1:
                continue
            bar = bars_1m[i]
            if abs(bar["h"] - level) <= 0.4 and bar["h"] >= bars_1m[i - 1]["h"] and bar["h"] >= bars_1m[i + 1]["h"]:
                tags.append(i)
        tags = sorted(set(tags))
        last = members[-1]
        established = members[1]
        clusters.append(
            {
                "level": round(level, 2),
                "touches": len(tags),
                "tightness": round(tightness, 2),
                "pullback_ok": True,
                "touch_times": [_fmt_ct(bars_1m[k]["t"]) for k in tags],
                "touch_prices": [round(bars_1m[k]["h"], 2) for k in tags],
                "first_ct": bars_1m[members[0]]["t"].isoformat(),
                "last_ct": bars_1m[last]["t"].isoformat(),
                "last_index": last,
                "established_index": established,
                "significance": round(
                    len(tags) * 8 - tightness * 12 + (6.0 if tightness <= 0.5 else 0.0) + level / 500.0,
                    3,
                ),
            }
        )
    clusters.sort(key=lambda c: (-c["significance"], -c["level"]))
    return clusters


def mark_eqh_status(
    clusters: list[dict[str, Any]],
    bars_1m: list[dict[str, Any]],
    *,
    price: float | None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for cluster in clusters:
        established = int(cluster.get("established_index") or cluster["last_index"])
        after = bars_1m[established + 1 :]
        # Buy-side EQH is taken once price trades through the pool after it forms.
        taken = any(b["h"] > cluster["level"] + 0.01 for b in after)
        dist = None if price is None else round(cluster["level"] - price, 2)
        overhead = price is not None and cluster["level"] > price + 0.05
        in_reach = bool(overhead and dist is not None and EQH_MIN_REACH <= dist <= EQH_MAX_REACH)
        row = dict(cluster)
        row["taken"] = taken
        row["untaken"] = not taken
        row["overhead"] = overhead
        row["distance"] = dist
        row["in_reach"] = in_reach
        out.append(row)
    return out


def pick_eqh_target(clusters: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Most significant untaken EQH overhead in reach, not the nearest minor cluster."""
    eligible = [c for c in clusters if c.get("untaken") and c.get("in_reach")]
    if not eligible:
        overhead = [c for c in clusters if c.get("untaken") and c.get("overhead")]
        eligible = overhead
    if not eligible:
        return None
    # Most significant first; a higher pool beats a nearby minor cluster.
    eligible.sort(key=lambda c: (-float(c.get("significance") or 0), -float(c.get("level") or 0)))
    return eligible[0]


def find_trap(bars_5m: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Failed breakdown of a weak-but-real support shelf, then a 5-minute reclaim."""
    best: dict[str, Any] | None = None
    for j in range(6, len(bars_5m)):
        prior = bars_5m[j - 8 : j]
        if len(prior) < 4:
            continue
        support_low = min(x["l"] for x in prior)
        shelf = [x for x in prior if x["l"] <= support_low + SUPPORT_BAND]
        if len(shelf) < 2:
            continue
        support_high = max(x["l"] for x in shelf)
        undercut = support_low - bars_5m[j]["l"]
        if not (TRAP_MIN_UNDERCUT <= undercut <= TRAP_MAX_UNDERCUT):
            continue
        reclaim = None
        for k in range(j, min(j + 4, len(bars_5m))):
            if bars_5m[k]["c"] > support_high:
                reclaim = bars_5m[k]
                break
        if reclaim is None:
            continue
        # Prefer the deepest trap of the session (the failed breakdown that matters).
        candidate = {
            "detected": True,
            "support_low": round(support_low, 2),
            "support_high": round(support_high, 2),
            "support_label": f"{support_low:.2f}–{support_high:.2f}",
            "tests": len(shelf),
            "trap_low": round(bars_5m[j]["l"], 2),
            "trap_ct": bars_5m[j]["t"].isoformat(),
            "trap_time": _fmt_ct(bars_5m[j]["t"]),
            "reclaim_ct": reclaim["t"].isoformat(),
            "reclaim_time": _fmt_ct(reclaim["t"]),
            "reclaim_close": round(reclaim["c"], 2),
            "reclaim_index": next(i for i, b in enumerate(bars_5m) if b["t"] == reclaim["t"]),
            "trap_index": j,
        }
        if best is None or candidate["trap_low"] < best["trap_low"]:
            best = candidate
    return best


def find_structure(
    bars_5m: list[dict[str, Any]],
    trap: dict[str, Any] | None,
) -> dict[str, Any]:
    """Higher lows / higher highs after the reclaim. Shown even when incomplete."""
    empty = {
        "higher_lows": [],
        "higher_highs": [],
        "forming": False,
        "first_higher_low": None,
        "confirmed": False,
    }
    if not trap:
        return empty
    start = int(trap["reclaim_index"])
    after = bars_5m[start:]
    if len(after) < 3:
        return empty
    lows = []
    highs = []
    for i in range(1, len(after) - 1):
        bar = after[i]
        if bar["l"] <= after[i - 1]["l"] and bar["l"] <= after[i + 1]["l"] and bar["l"] > trap["trap_low"]:
            if lows and abs(lows[-1]["price"] - bar["l"]) < 0.02:
                continue
            lows.append(
                {
                    "price": round(bar["l"], 2),
                    "ct": bar["t"].isoformat(),
                    "time": _fmt_ct(bar["t"]),
                    "index": start + i,
                }
            )
        if bar["h"] >= after[i - 1]["h"] and bar["h"] >= after[i + 1]["h"]:
            highs.append(
                {
                    "price": round(bar["h"], 2),
                    "ct": bar["t"].isoformat(),
                    "time": _fmt_ct(bar["t"]),
                }
            )
    first = None
    confirmed = False
    if lows:
        hl = lows[0]
        # Confirmed on the next completed 5-minute bar that holds above the swing low.
        nxt = hl["index"] + 1
        if nxt < len(bars_5m) and bars_5m[nxt]["l"] >= hl["price"] - 0.05:
            confirm_bar = bars_5m[nxt]
            first = {
                **hl,
                "confirmed_ct": confirm_bar["t"].isoformat(),
                "confirmed_time": _fmt_ct(confirm_bar["t"]),
                "confirm_close": round(confirm_bar["c"], 2),
                "confirm_high": round(confirm_bar["h"], 2),
            }
            confirmed = True
        else:
            first = dict(hl)
    forming = bool(lows) and (len(lows) >= 2 or (highs and lows and highs[-1]["price"] > (highs[0]["price"] if highs else 0)))
    if len(lows) >= 2 and lows[-1]["price"] > lows[0]["price"]:
        forming = True
    if len(highs) >= 2 and highs[-1]["price"] > highs[0]["price"]:
        forming = True
    return {
        "higher_lows": lows,
        "higher_highs": highs[-8:],
        "forming": forming,
        "first_higher_low": first,
        "confirmed": confirmed,
    }


def score_outcome(
    bars_1m: list[dict[str, Any]],
    *,
    entry_ct: datetime,
    entry: float,
    target: float,
    stop: float,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Walk 1-minute bars after entry. Target, stop, or 60-minute time exit."""
    deadline = entry_ct + timedelta(minutes=TIME_EXIT_MIN)
    horizon = now.astimezone(CT) if now is not None else (bars_1m[-1]["t"] if bars_1m else entry_ct)
    path = [b for b in bars_1m if b["t"] > entry_ct]
    mfe = 0.0
    mae = 0.0
    for bar in path:
        mfe = max(mfe, bar["h"] - entry)
        mae = min(mae, bar["l"] - entry)
        hit_target = bar["h"] >= target
        hit_stop = bar["l"] <= stop
        if hit_target and hit_stop:
            # Same bar: treat as stop first (conservative).
            return {
                "status": "stopped",
                "exit_ct": bar["t"].isoformat(),
                "exit_time": _fmt_ct(bar["t"]),
                "exit_price": round(stop, 2),
                "mfe": round(mfe, 2),
                "mae": round(mae, 2),
            }
        if hit_stop:
            return {
                "status": "stopped",
                "exit_ct": bar["t"].isoformat(),
                "exit_time": _fmt_ct(bar["t"]),
                "exit_price": round(stop, 2),
                "mfe": round(mfe, 2),
                "mae": round(mae, 2),
            }
        if hit_target:
            return {
                "status": "target_hit",
                "exit_ct": bar["t"].isoformat(),
                "exit_time": _fmt_ct(bar["t"]),
                "exit_price": round(target, 2),
                "mfe": round(mfe, 2),
                "mae": round(mae, 2),
            }
        if bar["t"] >= deadline:
            return {
                "status": "time_exit",
                "exit_ct": bar["t"].isoformat(),
                "exit_time": _fmt_ct(bar["t"]),
                "exit_price": round(bar["c"], 2),
                "mfe": round(mfe, 2),
                "mae": round(mae, 2),
            }
    if horizon >= deadline and path:
        last = path[-1]
        return {
            "status": "time_exit",
            "exit_ct": last["t"].isoformat(),
            "exit_time": _fmt_ct(last["t"]),
            "exit_price": round(last["c"], 2),
            "mfe": round(mfe, 2),
            "mae": round(mae, 2),
        }
    last_px = path[-1]["c"] if path else entry
    return {
        "status": "open",
        "exit_ct": None,
        "exit_time": None,
        "exit_price": round(last_px, 2),
        "mfe": round(mfe, 2),
        "mae": round(mae, 2),
    }


def suggest_contract(spot: float, target: float, day: date) -> dict[str, Any]:
    """SPXW 0DTE call near the EQH target or about 10 points OTM. Text only."""
    near = round(target / 5.0) * 5.0
    otm = round((spot + 10.0) / 5.0) * 5.0
    strike = near if abs(near - target) <= abs(otm - target) else otm
    yymmdd = day.strftime("%y%m%d")
    occ = f"SPXW{yymmdd}C{int(strike * 1000):08d}"
    return {
        "root": "SPXW",
        "expiry": day.isoformat(),
        "right": "C",
        "strike": strike,
        "near_eqh_strike": near,
        "otm_10_strike": otm,
        "occ": occ,
        "label": f"SPXW 0DTE {int(strike)}C",
        "note": "Suggested contract only. Alert-only research. No order is placed.",
    }


def evaluate_bars(
    bars_1m: list[dict[str, Any]],
    *,
    day: date | None = None,
    now: datetime | None = None,
    bars_5m: list[dict[str, Any]] | None = None,
    source: str = "1m",
) -> dict[str, Any]:
    """Evaluate one SPX session. Pure function: no I/O, no orders, no POC trigger."""
    now = (now or datetime.now(CT)).astimezone(CT)
    day = day or now.date()
    bars_1m = [b for b in session_bars(normalize_bars(bars_1m), day) if b["t"] <= now]
    if bars_5m is None:
        bars_5m = aggregate_5m(bars_1m)
        # Drop the in-progress 5-minute bar so a reclaim/higher-low uses a close.
        bars_5m = [b for b in bars_5m if b["t"] + timedelta(minutes=5) <= now + timedelta(seconds=5)]
    else:
        bars_5m = [b for b in session_bars(normalize_bars(bars_5m), day) if b["t"] <= now]
    last = bars_1m[-1] if bars_1m else (bars_5m[-1] if bars_5m else None)
    price = None if last is None else round(last["c"], 2)
    trap = find_trap(bars_5m) if bars_5m else None
    structure = find_structure(bars_5m, trap)
    hl = structure.get("first_higher_low") or {}
    # Freeze EQH selection at the entry confirmation so a later spike cannot rewrite the target.
    eqh_bars = bars_1m
    eqh_price = price
    if structure.get("confirmed") and hl.get("confirmed_ct"):
        confirm_at = _as_ct(hl["confirmed_ct"]) + timedelta(minutes=5)
        frozen = [b for b in bars_1m if b["t"] < confirm_at]
        if frozen:
            eqh_bars = frozen
            eqh_price = round(frozen[-1]["c"], 2)
    clusters_live = mark_eqh_status(find_eqh_clusters(bars_1m), bars_1m, price=price) if bars_1m else []
    clusters_entry = mark_eqh_status(find_eqh_clusters(eqh_bars), eqh_bars, price=eqh_price) if eqh_bars else []
    target_eqh = pick_eqh_target(clusters_entry if structure.get("confirmed") else clusters_live)
    untaken = [c for c in clusters_live if c.get("untaken") and c.get("overhead")]
    entry = None
    stop = None
    target = None
    setup = False
    if trap and structure.get("confirmed") and target_eqh and hl.get("confirm_close"):
        setup = True
        entry = float(hl["confirm_close"])
        recent_hl = hl["price"]
        stop = round(float(recent_hl) - 0.05, 2)
        # Stop is below the higher low; trap low is the wider invalidation.
        trap_stop = round(float(trap["trap_low"]) - 0.05, 2)
        target = float(target_eqh["level"])
        # The 12:00 5-minute bar is confirmed at its close (12:05 CT on Yahoo stamps).
        entry_ct = _as_ct(hl["confirmed_ct"]) + timedelta(minutes=5)
    else:
        trap_stop = None
        entry_ct = None
        recent_hl = None
    outcome = None
    status_locked = None
    if setup and entry is not None and target is not None and stop is not None and entry_ct is not None:
        outcome = score_outcome(
            bars_1m,
            entry_ct=entry_ct,
            entry=entry,
            target=target,
            stop=stop,
            now=now,
        )
        if outcome and outcome.get("status") != "open":
            status_locked = outcome.get("status")
    contract = suggest_contract(price or 0.0, target or ((price or 0.0) + 10.0), day) if price else None
    status = "watching"
    if trap and not structure.get("confirmed"):
        status = "trap_reclaimed"
    if setup and outcome and outcome.get("status") == "open":
        status = "entry_open"
    elif setup and outcome:
        status = str(outcome.get("status"))
    if status_locked:
        status = str(status_locked)
    return {
        "ok": True,
        "date": day.isoformat(),
        "symbol": "SPX",
        "source": source,
        "price": price,
        "asof_ct": None if last is None else last["t"].isoformat(),
        "asof_time": None if last is None else _fmt_ct(last["t"]),
        "trap": trap or {"detected": False},
        "higher_lows": structure.get("higher_lows") or [],
        "higher_highs": structure.get("higher_highs") or [],
        "trend_forming": bool(structure.get("forming")),
        "first_higher_low": structure.get("first_higher_low"),
        "eqh_clusters": [
            {k: v for k, v in c.items() if k not in {"last_index", "established_index"}} for c in clusters_live
        ],
        "untaken_eqh": [
            {k: v for k, v in c.items() if k not in {"last_index", "established_index"}} for c in untaken
        ],
        "target_eqh": None if not target_eqh else {
            k: v for k, v in target_eqh.items() if k not in {"last_index", "established_index"}
        },
        "setup": setup,
        "entry": None if entry is None else round(entry, 2),
        "entry_ct": None if not hl.get("confirmed_ct") else hl.get("confirmed_ct"),
        "entry_time": None if not hl.get("confirmed_time") else hl.get("confirmed_time"),
        "target": None if target is None else round(target, 2),
        "stop": stop,
        "stop_trap": trap_stop,
        "recent_higher_low": recent_hl,
        "time_exit_min": TIME_EXIT_MIN,
        "outcome": outcome,
        "status": status,
        "contract": contract,
        "poc_used": False,
        "alert_only": True,
        "orders": False,
        "note": NOTE,
        "backtest_note": BACKTEST_NOTE,
        "poc_note": POC_NOTE,
        "n_1m": len(bars_1m),
        "n_5m": len(bars_5m),
    }


def format_alert(result: dict[str, Any], *, kind: str = "entry") -> str:
    trap = result.get("trap") or {}
    eqh = result.get("target_eqh") or {}
    contract = result.get("contract") or {}
    outcome = result.get("outcome") or {}
    lines = [
        f"{LABEL} · {kind.upper()}",
        "ALERT-ONLY / research · no orders · SPX stays alert-only",
        f"SPX {result.get('price')} · {result.get('date')} · {result.get('asof_time') or ''}".strip(),
    ]
    if trap.get("detected"):
        lines.append(
            f"Trap: support {trap.get('support_label')} · low {trap.get('trap_low')} at {trap.get('trap_time')} · "
            f"5m reclaim {trap.get('reclaim_close')} at {trap.get('reclaim_time')}"
        )
    hl = result.get("first_higher_low") or {}
    if hl:
        lines.append(
            f"Higher low {hl.get('price')} at {hl.get('time')}"
            + (f" · confirmed {hl.get('confirmed_time')} close {hl.get('confirm_close')}" if hl.get("confirmed_time") else "")
        )
    if eqh:
        lines.append(
            f"EQH target {eqh.get('level')} · {eqh.get('touches')} touches · "
            f"{', '.join(eqh.get('touch_times') or [])}"
        )
    if result.get("entry") is not None:
        lines.append(
            f"Entry {result.get('entry')} · target {result.get('target')} · "
            f"stop {result.get('stop')} (trap invalidation {result.get('stop_trap')}) · "
            f"time exit {TIME_EXIT_MIN}m"
        )
    if contract:
        lines.append(f"Suggested: {contract.get('label')} · {contract.get('occ')} · no order")
    if kind == "outcome" and outcome:
        lines.append(
            f"Outcome: {outcome.get('status')} at {outcome.get('exit_time')} · "
            f"px {outcome.get('exit_price')} · MFE {outcome.get('mfe')} · MAE {outcome.get('mae')}"
        )
    if kind == "daily":
        lines.append(f"Day status: {result.get('status')} · alerts logged for scoring")
    lines.append(BACKTEST_NOTE)
    lines.append("Not financial advice.")
    return "\n".join(lines)


def fetch_spx_bars(day: date | None = None) -> tuple[list[dict[str, Any]], str]:
    """Read-only SPX bars. Prefer 1-minute Tradier, then Yahoo ^GSPC 1m, then 5m."""
    day = day or datetime.now(CT).date()
    tradier_bars = _tradier_spx_bars(day, interval="1min")
    if tradier_bars:
        return tradier_bars, "tradier_1m"
    yahoo_1m = _yahoo_spx_bars(day, interval="1m")
    if yahoo_1m:
        return yahoo_1m, "yahoo_1m"
    tradier_5 = _tradier_spx_bars(day, interval="5min")
    if tradier_5:
        return tradier_5, "tradier_5m"
    yahoo_5 = _yahoo_spx_bars(day, interval="5m")
    if yahoo_5:
        return yahoo_5, "yahoo_5m"
    return [], "none"


def _tradier_spx_bars(day: date, *, interval: str) -> list[dict[str, Any]]:
    try:
        from odte_scanner.data.tradier import access_token_from_env, fetch_timesales
    except Exception:  # noqa: BLE001
        return []
    if not access_token_from_env():
        return []
    start = f"{day.isoformat()} 09:30"
    end_clock = datetime.now(ET)
    end = f"{day.isoformat()} 16:00" if day < end_clock.date() else end_clock.strftime("%Y-%m-%d %H:%M")
    for symbol in ("SPX", "$SPX.X"):
        res = fetch_timesales(symbol, interval=interval, start=start, end=end, session_filter="open", timeout=12.0)
        rows = []
        for row in res.get("bars") or []:
            raw = row.get("time") or row.get("timestamp")
            try:
                ts = datetime.fromisoformat(str(raw))
            except (TypeError, ValueError):
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=ET)
            rows.append(
                {
                    "t": ts.astimezone(CT),
                    "o": row.get("open") or row.get("price"),
                    "h": row.get("high") or row.get("price"),
                    "l": row.get("low") or row.get("price"),
                    "c": row.get("close") or row.get("price"),
                }
            )
        bars = normalize_bars(rows)
        if bars:
            return bars
    return []


def _yahoo_spx_bars(day: date, *, interval: str) -> list[dict[str, Any]]:
    import requests

    rng = "1d" if day == datetime.now(CT).date() else "5d"
    try:
        r = requests.get(
            "https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC",
            params={"interval": interval, "range": rng, "includePrePost": "false"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=12.0,
        )
        r.raise_for_status()
        blob = ((r.json() or {}).get("chart") or {}).get("result") or []
        if not blob:
            return []
        quote = ((blob[0].get("indicators") or {}).get("quote") or [{}])[0]
        rows = []
        for i, ts in enumerate(blob[0].get("timestamp") or []):
            t = datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(CT)
            if t.date() != day:
                continue
            rows.append(
                {
                    "t": t,
                    "o": (quote.get("open") or [None])[i],
                    "h": (quote.get("high") or [None])[i],
                    "l": (quote.get("low") or [None])[i],
                    "c": (quote.get("close") or [None])[i],
                }
            )
        return normalize_bars(rows)
    except Exception as exc:  # noqa: BLE001
        logger.info("yahoo SPX %s bars failed: %s", interval, exc)
        return []


def _alert_key(day: str, kind: str, stamp: str | None) -> str:
    return f"{day}:{kind}:{stamp or ''}"


def run_scan(
    *,
    today: date | None = None,
    dry_run: bool = False,
    send: Callable[[str], Any] | None = None,
    bars: list[dict[str, Any]] | None = None,
    source: str | None = None,
    now: datetime | None = None,
    state_file: Path | None = None,
    log_file: Path | None = None,
    latest_file: Path | None = None,
    force_daily: bool = False,
) -> dict[str, Any]:
    """Evaluate SPX and optionally send Telegram. Never places orders."""
    now = (now or datetime.now(CT)).astimezone(CT)
    today = today or now.date()
    if bars is None:
        bars, source = fetch_spx_bars(today)
    source = source or "provided"
    result = evaluate_bars(bars, day=today, now=now, source=source)
    result["dry_run"] = dry_run
    result["alert"] = False
    result["alerts_sent"] = []
    state = load_json(state_path(state_file), {})
    if not isinstance(state, dict):
        state = {}
    sent_keys = set(state.get("sent_keys") or [])
    messages: list[tuple[str, str]] = []
    if result.get("setup"):
        key = _alert_key(result["date"], "entry", result.get("entry_ct"))
        if key not in sent_keys:
            messages.append(("entry", format_alert(result, kind="entry")))
            result["alert"] = True
    outcome = result.get("outcome") or {}
    if result.get("setup") and outcome.get("status") in {"target_hit", "stopped", "time_exit"}:
        key = _alert_key(result["date"], "outcome", outcome.get("exit_ct"))
        if key not in sent_keys:
            messages.append(("outcome", format_alert(result, kind="outcome")))
            result["alert"] = True
    daily_due = force_daily or (now.time() >= EOD_RECAP and now.date() == today)
    if daily_due:
        key = _alert_key(result["date"], "daily", result["date"])
        if key not in sent_keys:
            messages.append(("daily", format_alert(result, kind="daily")))
            result["alert"] = True
    sender = send
    if sender is None and not dry_run:
        from odte_scanner.alerts.telegram import send_telegram_text

        sender = send_telegram_text
    for kind, message in messages:
        result.setdefault("messages", []).append(message)
        key = _alert_key(
            result["date"],
            kind,
            result.get("entry_ct") if kind == "entry" else (
                (result.get("outcome") or {}).get("exit_ct") if kind == "outcome" else result["date"]
            ),
        )
        telegram = {"ok": False, "skipped": True, "dry_run": True}
        if not dry_run and sender is not None:
            telegram = sender(message)
            sent_keys.add(key)
        result["alerts_sent"].append({"kind": kind, "key": key, "telegram": telegram, "dry_run": dry_run})
        log_row = {
            "date": result["date"],
            "kind": kind,
            "logged_at": datetime.now(timezone.utc).isoformat(),
            "ct": now.isoformat(),
            "time_ct": _fmt_ct(now),
            "alert_only": True,
            "orders": False,
            "dry_run": dry_run,
            "status": result.get("status"),
            "entry": result.get("entry"),
            "target": result.get("target"),
            "stop": result.get("stop"),
            "outcome": result.get("outcome"),
            "price": result.get("price"),
            "message": message,
        }
        if not dry_run:
            append_log(log_row, log_file)
    snapshot = dict(result)
    snapshot["history"] = read_log(log_file, limit=40)
    snapshot["label"] = LABEL
    if not dry_run:
        save_json(latest_path(latest_file), snapshot)
        state["sent_keys"] = sorted(sent_keys)
        state["last_status"] = result.get("status")
        state["last_date"] = result.get("date")
        save_json(state_path(state_file), state)
    else:
        # Dry-run still refreshes the portal snapshot so the tab can show today.
        save_json(latest_path(latest_file), snapshot)
    result["message"] = (result.get("messages") or [""])[0]
    return result


def public_block(
    *,
    log_file: Path | None = None,
    latest_file: Path | None = None,
    state_file: Path | None = None,
) -> dict[str, Any]:
    latest = load_json(latest_path(latest_file), {})
    if not isinstance(latest, dict):
        latest = {}
    history = read_log(log_file, limit=40)
    today = datetime.now(CT).date().isoformat()
    today_alerts = [r for r in history if r.get("date") == today and not r.get("dry_run")]
    latest.setdefault("alert_only", True)
    latest.setdefault("orders", False)
    return {
        "ok": True,
        "label": LABEL,
        "alert_only": True,
        "orders": False,
        "schedule": "trading days, every few minutes during regular hours",
        "note": NOTE,
        "backtest_note": BACKTEST_NOTE,
        "poc_note": POC_NOTE,
        "latest": latest,
        "today_alerts": list(reversed(today_alerts)),
        "history": list(reversed(history)),
        "state": load_json(state_path(state_file), {}),
    }


def portal_check(
    *,
    today: date | None = None,
    bars: list[dict[str, Any]] | None = None,
    state_file: Path | None = None,
    log_file: Path | None = None,
    latest_file: Path | None = None,
) -> dict[str, Any]:
    """Read-only dry-run evaluation. Never sends Telegram and never places orders."""
    try:
        result = run_scan(
            today=today,
            dry_run=True,
            bars=bars,
            state_file=state_file,
            log_file=log_file,
            latest_file=latest_file,
        )
        block = public_block(log_file=log_file, latest_file=latest_file, state_file=state_file)
        block["check"] = {
            "ok": True,
            "dry_run": True,
            "alert": bool(result.get("alert")),
            "date": result.get("date"),
            "status": result.get("status"),
        }
        block["latest"] = {k: v for k, v in result.items() if k != "history"}
        return block
    except Exception as exc:  # noqa: BLE001
        block = public_block(log_file=log_file, latest_file=latest_file, state_file=state_file)
        block["check"] = {"ok": False, "dry_run": True, "error": str(exc)[:200]}
        block["note"] = f"{NOTE} Dry-run check unavailable: {str(exc)[:160]}"
        return block


def in_scan_window(now: datetime | None = None) -> bool:
    current = (now or datetime.now(CT)).astimezone(CT)
    if current.weekday() >= 5:
        return False
    try:
        from odte_scanner.ext_hours.common import is_trading_day

        if not is_trading_day(current.date()):
            return False
    except Exception:  # noqa: BLE001
        pass
    return RTH_START <= current.time() <= RTH_END


def _worker_loop() -> None:
    logger.info("SPX Trap + EQH scanner started (ALERT-ONLY, no orders)")
    while True:
        now = datetime.now(CT)
        try:
            if in_scan_window(now):
                run_scan(today=now.date(), dry_run=False, now=now)
        except Exception as exc:  # noqa: BLE001
            logger.exception("spx trap eqh cycle failed: %s", exc)
        sleep_for = POLL_SEC if in_scan_window(now) else QUIET_POLL_SEC
        time.sleep(float(sleep_for))


def start_spx_trap_eqh_worker() -> bool:
    """Start the alert-only intraday loop once per process."""
    global _worker_started
    if (os.environ.get("SIGNAL_DESK_OFFLINE") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    if (os.environ.get("SPX_TRAP_EQH_OFF") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    with _worker_lock:
        if _worker_started:
            return False
        _worker_started = True
    threading.Thread(target=_worker_loop, name="spx-trap-eqh-worker", daemon=True).start()
    return True


def module_imports(path: str | Path) -> set[str]:
    tree = ast.parse(Path(path).read_text())
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            mods.add(node.module or "")
    return mods
