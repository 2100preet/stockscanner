"""Retest + Astro swing scanner. Alert only.

Evaluates SPY daily bars for a strict double-bottom retest (DB) or a loose
retest (F2), tags AstroBoost from the NYSE astro engine, and formats a
Telegram alert. This module never places, sizes, routes, or cancels an order
and never imports a broker or auto-trader.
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

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

CT = ZoneInfo("America/Chicago")
ROOT = Path(__file__).resolve().parents[2]
STATE_PATH = ROOT / "outputs" / "retest_astro_state.json"
LOG_PATH = ROOT / "outputs" / "retest_astro_log.jsonl"
LATEST_PATH = ROOT / "outputs" / "retest_astro_latest.json"
LABEL = "🔁 Retest + Astro · alert only"
NOTE = (
    "Weekdays 2:45 PM CT Telegram alert. Uses the live quote as a provisional close. "
    "Never places orders."
)
EXIT_PLAN = "house-money runner — sell ~75% at +100%, let ~25% ride"

WARMUP = 60
COOLDOWN_SESSIONS = 5
VIX_SPIKE = 28.0
TIER1_CAP = 0.015
TIER2_CAP = 0.030
EMA_SPAN = 200
JUP_ORB = 3.0
STRONG_BULL = 2.0
SCAN_START = dtime(14, 40)
SCAN_END = dtime(15, 0)

BACKTEST_LINE = (
    "Backtest 2018–26: retest N=22, SPY 2d win 68%, call win 45%, "
    "call mean +15.8%; boosted N=7 (H1 flat). Small sample. Not financial advice."
)

_DAY_SCORE_CACHE: dict[date, float] = {}
_worker_started = False
_worker_lock = threading.Lock()


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _ensure_frame(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    if "date" in out.columns:
        out["date"] = pd.to_datetime(out["date"])
        out = out.sort_values("date").reset_index(drop=True)
    for col in ("open", "high", "low", "close"):
        if col not in out.columns:
            raise ValueError(f"SPY frame missing {col}")
        out[col] = pd.to_numeric(out[col], errors="coerce")
    if "vix" not in out.columns:
        raise ValueError("frame missing vix close")
    out["vix"] = pd.to_numeric(out["vix"], errors="coerce")
    return out


def green(df: pd.DataFrame) -> pd.Series:
    """close(t) > close(t-1) AND close(t) > open(t)."""
    frame = _ensure_frame(df)
    flag = (frame["close"] > frame["close"].shift(1)) & (frame["close"] > frame["open"])
    return flag.fillna(False).astype(bool)


def first_green(df: pd.DataFrame) -> pd.Series:
    g = green(df)
    prev = g.shift(1)
    prev = prev.where(prev.notna(), False).astype(bool)
    return (g & ~prev).astype(bool)


def db_retest_days(df: pd.DataFrame) -> pd.DataFrame:
    """Strict double-bottom retest days. Columns: db, j, L."""
    frame = _ensure_frame(df)
    n = len(frame)
    low = frame["low"].to_numpy(dtype=float)
    high = frame["high"].to_numpy(dtype=float)
    vix = frame["vix"].to_numpy(dtype=float)
    db = np.zeros(n, dtype=bool)
    j_idx = np.full(n, -1, dtype=int)
    ref = np.full(n, np.nan)
    for r in range(30, n):
        window = low[r - 30 : r - 4]  # [r-30, r-5]
        if window.size == 0 or not np.isfinite(window).any():
            continue
        j = (r - 30) + int(np.nanargmin(window))
        if not (j < r - 5):
            continue
        rally_slice = high[j + 1 : r - 4]  # [j+1, r-5]
        if rally_slice.size == 0:
            continue
        rally_high = float(np.nanmax(rally_slice))
        if not np.isfinite(rally_high) or rally_high / low[j] - 1.0 < 0.03:
            continue
        v0 = max(0, j - 3)
        v1 = min(n, j + 4)
        if float(np.nanmax(vix[v0:v1])) < VIX_SPIKE:
            continue
        if low[j] * (1.0 - 0.01) <= low[r] <= low[j] * (1.0 + 0.015):
            db[r] = True
            j_idx[r] = j
            ref[r] = low[j]
    out = frame[["date"]].copy() if "date" in frame.columns else pd.DataFrame(index=frame.index)
    out["db"] = db
    out["j"] = j_idx
    out["L"] = ref
    return out


def loose_retest_days(df: pd.DataFrame) -> pd.DataFrame:
    """Loose F2 retest days. Columns: f2, cap_low."""
    frame = _ensure_frame(df)
    n = len(frame)
    low = frame["low"].to_numpy(dtype=float)
    vix = frame["vix"].to_numpy(dtype=float)
    f2 = np.zeros(n, dtype=bool)
    cap = np.full(n, np.nan)
    for r in range(30, n):
        cap_low = float(np.nanmin(low[r - 30 : r - 4]))  # [r-30, r-5]
        cap[r] = cap_low
        if not (0.985 * cap_low <= low[r] <= 1.015 * cap_low):
            continue
        if float(np.nanmax(vix[r - 15 : r])) >= VIX_SPIKE:  # [r-15, r-1]
            f2[r] = True
    out = frame[["date"]].copy() if "date" in frame.columns else pd.DataFrame(index=frame.index)
    out["f2"] = f2
    out["cap_low"] = cap
    return out


def f12_flags(df: pd.DataFrame) -> pd.Series:
    """Deep selloff context: dd20 <= -5% on any of t-5..t-1 AND first_green(t)."""
    frame = _ensure_frame(df)
    close = frame["close"]
    dd20 = close / close.rolling(20, min_periods=20).max() - 1.0
    fg = first_green(frame)
    hit = []
    for t in range(len(frame)):
        if t < 5 or not bool(fg.iloc[t]):
            hit.append(False)
            continue
        window = dd20.iloc[t - 5 : t]
        hit.append(bool((window <= -0.05).any()))
    return pd.Series(hit, index=frame.index)


def ema200(close: pd.Series) -> pd.Series:
    return close.ewm(span=EMA_SPAN, adjust=False).mean()


def next_trading_days(t0: date, n: int = 2) -> list[date]:
    from odte_scanner.astro.astro_report import is_trading_day

    out: list[date] = []
    cursor = t0
    while len(out) < n:
        cursor += timedelta(days=1)
        if is_trading_day(cursor):
            out.append(cursor)
    return out


def cached_day_score(day: date) -> float:
    day = _as_date(day)
    if day not in _DAY_SCORE_CACHE:
        from odte_scanner.astro.astro_report import day_score

        _DAY_SCORE_CACHE[day] = float(day_score(day))
    return _DAY_SCORE_CACHE[day]


def _wrap180(x: float) -> float:
    return (float(x) + 180.0) % 360.0 - 180.0


def _sep(a: float, b: float) -> float:
    return abs(_wrap180(a - b))


def _jup_aspect(sep: float) -> tuple[str, float] | None:
    best: tuple[str, float] | None = None
    for name, ang in (("conjunction", 0.0), ("sextile", 60.0), ("trine", 120.0)):
        orb = abs(sep - ang)
        if best is None or orb < best[1]:
            best = (name, orb)
    if best is None or best[1] > JUP_ORB:
        return None
    return best


def jup_benefic(t0: date, t2: date, *, step_minutes: int = 30) -> tuple[bool, str]:
    """Applying Sun/Venus–Jupiter conj/sextile/trine with orb <= 3° in the CT window."""
    from odte_scanner.astro.astro_report import longitudes, to_t

    t0 = _as_date(t0)
    t2 = _as_date(t2)
    start = datetime.combine(t0, dtime(0, 0), CT)
    end = datetime.combine(t2 + timedelta(days=1), dtime(0, 0), CT)
    stamps: list[datetime] = []
    cursor = start
    while cursor <= end:
        stamps.append(cursor)
        cursor += timedelta(minutes=step_minutes)
    if stamps[-1] != end:
        stamps.append(end)
    later = [s + timedelta(hours=3) for s in stamps]
    lon = longitudes(to_t(stamps))
    lon2 = longitudes(to_t(later))
    for i, when in enumerate(stamps):
        for planet in ("Sun", "Venus"):
            sep = _sep(float(lon[planet][i]), float(lon["Jupiter"][i]))
            hit = _jup_aspect(sep)
            if hit is None:
                continue
            name, orb = hit
            sep2 = _sep(float(lon2[planet][i]), float(lon2["Jupiter"][i]))
            orb2 = abs(sep2 - {"conjunction": 0.0, "sextile": 60.0, "trine": 120.0}[name])
            applying = orb2 < orb - 1e-6 or orb <= 0.05
            if applying:
                label = f"{planet} {name} Jupiter"
                if orb <= 0.15:
                    label += " ~exact"
                return True, label
    return False, ""


def astro_flags(t0: date, t1: date | None = None, t2: date | None = None) -> dict[str, Any]:
    t0 = _as_date(t0)
    if t1 is None or t2 is None:
        t1, t2 = next_trading_days(t0, 2)
    else:
        t1, t2 = _as_date(t1), _as_date(t2)
    s1 = cached_day_score(t1)
    s2 = cached_day_score(t2)
    strong = (s1 >= STRONG_BULL) or (s2 >= STRONG_BULL)
    jb, detail = jup_benefic(t0, t2)
    return {
        "t0": t0.isoformat(),
        "t1": t1.isoformat(),
        "t2": t2.isoformat(),
        "s1": round(s1, 4),
        "s2": round(s2, 4),
        "JupBenefic": bool(jb),
        "StrongBull": bool(strong),
        "AstroBoost": bool(jb or strong),
        "jb_desc": detail,
    }


def _recent(flags: np.ndarray, t: int) -> bool:
    return bool(flags[t] or (t >= 1 and flags[t - 1]) or (t >= 2 and flags[t - 2]))


def _last_true(flags: np.ndarray, t: int) -> int | None:
    for k in (t, t - 1, t - 2):
        if k >= 0 and flags[k]:
            return k
    return None


def signal_frame(df: pd.DataFrame, *, warmup: int = WARMUP, cooldown: int = COOLDOWN_SESSIONS) -> pd.DataFrame:
    """Replay DB/F2/F12 with independent 5-session cooldowns after warmup."""
    frame = _ensure_frame(df)
    fg = first_green(frame).to_numpy()
    db_days = db_retest_days(frame)
    f2_days = loose_retest_days(frame)
    db = db_days["db"].to_numpy()
    f2 = f2_days["f2"].to_numpy()
    f12 = f12_flags(frame).to_numpy()
    n = len(frame)
    db_sig = np.zeros(n, dtype=bool)
    f2_sig = np.zeros(n, dtype=bool)
    f12_sig = np.zeros(n, dtype=bool)
    last_db = last_f2 = last_f12 = -(10**9)
    rows = []
    for t in range(n):
        raw_db = bool(fg[t] and _recent(db, t))
        raw_f2 = bool(fg[t] and _recent(f2, t))
        raw_f12 = bool(f12[t])
        fire_db = fire_f2 = fire_f12 = False
        if t >= warmup:
            if raw_db and t - last_db > cooldown:
                fire_db = True
                last_db = t
            if raw_f2 and t - last_f2 > cooldown:
                fire_f2 = True
                last_f2 = t
            if raw_f12 and t - last_f12 > cooldown:
                fire_f12 = True
                last_f12 = t
        db_sig[t] = fire_db
        f2_sig[t] = fire_f2
        f12_sig[t] = fire_f12
        db_i = _last_true(db, t) if fire_db else None
        f2_i = _last_true(f2, t) if fire_f2 else None
        L = float(db_days["L"].iloc[db_i]) if db_i is not None else None
        cap = float(f2_days["cap_low"].iloc[f2_i]) if f2_i is not None else (
            float(f2_days["cap_low"].iloc[t]) if np.isfinite(f2_days["cap_low"].iloc[t]) else None
        )
        rows.append(
            {
                "date": _as_date(frame["date"].iloc[t]) if "date" in frame.columns else t,
                "DB": fire_db,
                "F2": fire_f2,
                "F12": fire_f12,
                "first_green": bool(fg[t]),
                "L": L,
                "cap_low": cap,
                "close": float(frame["close"].iloc[t]),
                "vix": float(frame["vix"].iloc[t]),
                "open": float(frame["open"].iloc[t]),
            }
        )
    return pd.DataFrame(rows)


def size_cap(tier: int, spy_close: float, ema: float | None) -> tuple[float, bool]:
    below = ema is not None and spy_close < ema
    if tier >= 2 and not below:
        return TIER2_CAP, below
    return TIER1_CAP, below


def evaluate_frame(
    df: pd.DataFrame,
    today: date | str | None = None,
    *,
    with_astro: bool = True,
    warmup: int = WARMUP,
    cooldown: int = COOLDOWN_SESSIONS,
) -> dict[str, Any]:
    frame = _ensure_frame(df)
    if today is None:
        today_d = _as_date(frame["date"].iloc[-1])
    else:
        today_d = _as_date(today)
    dates = [_as_date(x) for x in frame["date"]]
    if today_d not in dates:
        raise ValueError(f"{today_d} is not in the SPY frame")
    cut = dates.index(today_d) + 1
    frame = frame.iloc[:cut].reset_index(drop=True)
    replay = signal_frame(frame, warmup=warmup, cooldown=cooldown)
    row = replay.iloc[-1]
    ema = float(ema200(frame["close"]).iloc[-1]) if len(frame) else None
    prev_close = float(frame["close"].iloc[-2]) if len(frame) >= 2 else float(row["close"])
    chg = (float(row["close"]) / prev_close - 1.0) * 100.0 if prev_close else 0.0
    db = bool(row["DB"])
    f2 = bool(row["F2"])
    f12 = bool(row["F12"])
    tier1 = db or f2
    astro = {
        "JupBenefic": False,
        "StrongBull": False,
        "AstroBoost": False,
        "jb_desc": "",
        "s1": None,
        "s2": None,
        "t1": None,
        "t2": None,
    }
    if with_astro and tier1:
        astro = astro_flags(today_d)
    boost = bool(astro.get("AstroBoost"))
    tier = 2 if tier1 and boost else (1 if tier1 else 0)
    cap, below = size_cap(tier, float(row["close"]), ema)
    if db and row["L"] is not None:
        stop = float(row["L"])
        setup = "Strict double-bottom"
        ref_low = float(row["L"])
    elif f2 and row["cap_low"] is not None:
        stop = float(row["cap_low"]) * 0.985
        setup = "Loose retest"
        ref_low = float(row["cap_low"])
    else:
        stop = None
        setup = "Deep selloff" if f12 else ""
        ref_low = row["cap_low"]
    if db and f2:
        setup = "Strict double-bottom"
    return {
        "date": today_d.isoformat(),
        "DB": db,
        "F2": f2,
        "F12": f12,
        "tier": tier,
        "tier1": tier1,
        "setup": setup,
        "close": float(row["close"]),
        "chg_pct": chg,
        "vix": float(row["vix"]),
        "L": ref_low,
        "stop": stop,
        "ema200": ema,
        "below_ema200": below,
        "size_cap": cap,
        "alert": tier1,
        "log_only": bool(f12 and not tier1),
        **{k: astro.get(k) for k in ("JupBenefic", "StrongBull", "AstroBoost", "jb_desc", "s1", "s2", "t1", "t2")},
    }


def evaluate(today: date | str, df: pd.DataFrame | None = None, **kwargs: Any) -> dict[str, Any]:
    if df is None:
        raise ValueError("evaluate(today) needs a SPY/VIX frame in this alert-only scanner")
    return evaluate_frame(df, today, **kwargs)


def format_alert(result: dict[str, Any], contract: dict[str, Any] | None = None) -> str:
    tier = int(result.get("tier") or 0)
    tier_label = "2 GO BIG" if tier == 2 else "1 Standard"
    setup = result.get("setup") or "Loose retest"
    px = float(result["close"])
    chg = float(result.get("chg_pct") or 0.0)
    vix = float(result["vix"])
    ref = result.get("L")
    stop = result.get("stop")
    jb = result.get("JupBenefic")
    sb = result.get("StrongBull")
    jb_txt = f"yes: {result.get('jb_desc')}" if jb else "no"
    if sb:
        sb_txt = f"yes (T+1 {float(result['s1']):.2f} / T+2 {float(result['s2']):.2f})"
    else:
        sb_txt = "no"
    ask = None
    if contract:
        ask = contract.get("ask")
    ask_txt = f"{float(ask):.2f}" if ask not in (None, "") else "n/a"
    cap_pct = 3.0 if float(result.get("size_cap") or 0) >= 0.029 else 1.5
    size_line = f"Size cap: {cap_pct:.1f}% of strategy bankroll in premium"
    if result.get("below_ema200") and tier == 2:
        size_line += " | SPY < 200EMA: use 1.5%"
    elif result.get("below_ema200"):
        size_line += " | SPY < 200EMA: use 1.5%"
    ref_txt = f"{float(ref):.2f}" if ref is not None else "n/a"
    stop_txt = f"{float(stop):.2f}" if stop is not None else "n/a"
    return "\n".join(
        [
            f"🔁 RETEST SWING — TIER {tier_label} (alert only, provisional 2:45 PM CT)",
            f"Setup: {setup} + first green | SPY {px:.2f} ({chg:+.2f}%), VIX {vix:.2f}",
            f"Retest low L {ref_txt} | invalidation: SPY close < {stop_txt}",
            f"Astro: JupBenefic {jb_txt} | StrongBull {sb_txt}",
            f"Idea: SPY/QQQ call ~1–1.5% OTM, 3–7 DTE, ask ${ask_txt}",
            size_line,
            "Exit plan: house-money runner — sell ~75% at +100%, let ~25% ride",
            BACKTEST_LINE,
        ]
    )


def merge_spy_vix(spy_bars: list[dict[str, Any]], vix_bars: list[dict[str, Any]]) -> pd.DataFrame:
    spy = pd.DataFrame(spy_bars)
    vix = pd.DataFrame(vix_bars)
    if spy.empty or vix.empty:
        raise ValueError("SPY or VIX history is empty")
    spy["date"] = pd.to_datetime(spy["date"])
    vix["date"] = pd.to_datetime(vix["date"])
    vix = vix.rename(columns={"close": "vix"})[["date", "vix"]]
    keep = [c for c in ("date", "open", "high", "low", "close", "volume") if c in spy.columns]
    out = spy[keep].merge(vix, on="date", how="inner").sort_values("date").reset_index(drop=True)
    return out


def apply_provisional_bar(
    df: pd.DataFrame,
    today: date,
    spy_quote: dict[str, Any],
    vix_quote: dict[str, Any] | None = None,
) -> pd.DataFrame:
    """Replace or append today's bar using the live quote as a provisional close."""
    frame = _ensure_frame(df)
    last = float(spy_quote.get("last") or spy_quote.get("close") or 0.0)
    opn = float(spy_quote.get("open") or last)
    high = float(spy_quote.get("high") or last)
    low = float(spy_quote.get("low") or last)
    high = max(high, last, opn)
    low = min(x for x in (low, last, opn) if x > 0) if last > 0 else low
    vix_last = None
    if vix_quote:
        vix_last = float(vix_quote.get("last") or vix_quote.get("close") or 0.0) or None
    today_ts = pd.Timestamp(today)
    if len(frame) and pd.Timestamp(frame["date"].iloc[-1]).date() == today:
        idx = frame.index[-1]
        frame.loc[idx, ["open", "high", "low", "close"]] = [opn, high, low, last]
        if vix_last:
            frame.loc[idx, "vix"] = vix_last
        return frame
    row = {
        "date": today_ts,
        "open": opn,
        "high": high,
        "low": low,
        "close": last,
        "vix": vix_last if vix_last else float(frame["vix"].iloc[-1]),
    }
    return pd.concat([frame, pd.DataFrame([row])], ignore_index=True)


def pick_call_contract(
    symbol: str,
    spot: float,
    today: date,
    *,
    expirations: list[str],
    chain_for: Callable[[str], list[dict[str, Any]]],
) -> dict[str, Any] | None:
    """Read-only: SPY/QQQ call ~1–1.5% OTM, expiry 3–7 calendar days out."""
    target_lo = spot * 1.01
    target_hi = spot * 1.015
    target = spot * 1.0125
    best = None
    for exp in expirations:
        try:
            exp_d = date.fromisoformat(str(exp)[:10])
        except ValueError:
            continue
        dte = (exp_d - today).days
        if dte < 3 or dte > 7:
            continue
        for opt in chain_for(exp):
            right = str(opt.get("option_type") or opt.get("type") or "").lower()
            if right not in {"call", "c"}:
                continue
            try:
                strike = float(opt.get("strike"))
            except (TypeError, ValueError):
                continue
            if strike < target_lo - 1e-9 or strike > target_hi + 1e-9:
                # allow nearest listed strike inside a slightly wider 1-2% band
                if strike < spot * 1.005 or strike > spot * 1.025:
                    continue
            ask = opt.get("ask")
            try:
                ask_f = float(ask) if ask is not None else None
            except (TypeError, ValueError):
                ask_f = None
            dist = abs(strike - target)
            cand = {
                "symbol": symbol,
                "expiry": exp_d.isoformat(),
                "dte": dte,
                "strike": strike,
                "ask": ask_f,
                "contract": opt.get("symbol") or opt.get("contract"),
                "dist": dist,
            }
            if best is None or (cand["dist"], cand["dte"]) < (best["dist"], best["dte"]):
                best = cand
    if best:
        best.pop("dist", None)
    return best


def state_path(path: Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    env = (os.environ.get("RETEST_ASTRO_STATE_PATH") or "").strip()
    return Path(env) if env else STATE_PATH


def log_path(path: Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    env = (os.environ.get("RETEST_ASTRO_LOG_PATH") or "").strip()
    return Path(env) if env else LOG_PATH


def latest_path(path: Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    env = (os.environ.get("RETEST_ASTRO_LATEST_PATH") or "").strip()
    return Path(env) if env else LATEST_PATH


def load_state(path: Path | None = None) -> dict[str, Any]:
    p = state_path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_state(state: dict[str, Any], path: Path | None = None) -> None:
    p = state_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, indent=2, default=str))


def append_log(row: dict[str, Any], path: Path | None = None) -> None:
    p = log_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as fh:
        fh.write(json.dumps(row, default=str) + "\n")


def save_latest(row: dict[str, Any], path: Path | None = None) -> None:
    p = latest_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(row, indent=2, default=str))


def load_latest(path: Path | None = None) -> dict[str, Any]:
    p = latest_path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def read_log(path: Path | None = None, *, limit: int = 40) -> list[dict[str, Any]]:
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


def _tier_label(tier: Any) -> str:
    try:
        n = int(tier or 0)
    except (TypeError, ValueError):
        n = 0
    if n >= 2:
        return "Tier 2 Go Big"
    if n == 1:
        return "Tier 1 Standard"
    return "No signal"


def _size_label(result: dict[str, Any]) -> str:
    cap = float(result.get("size_cap") or TIER1_CAP)
    pct = "3.0%" if cap >= 0.029 else "1.5%"
    if result.get("below_ema200"):
        return f"{pct} · SPY < 200EMA: use 1.5%"
    return pct


def public_block(
    *,
    log_file: Path | None = None,
    latest_file: Path | None = None,
    state_file: Path | None = None,
) -> dict[str, Any]:
    """Portal snapshot: last evaluation + recent log. Read-only, never an order."""
    latest = load_latest(latest_file)
    history = read_log(log_file, limit=40)
    if not latest and history:
        latest = dict(history[-1])
    state = load_state(state_file)
    latest = dict(latest or {})
    latest.setdefault("alert_only", True)
    latest.setdefault("orders", False)
    return {
        "ok": True,
        "label": LABEL,
        "alert_only": True,
        "orders": False,
        "schedule": "weekdays 2:45 PM CT",
        "note": NOTE,
        "exit_plan": EXIT_PLAN,
        "latest": latest,
        "history": list(reversed(history)),
        "state": {
            "last_alert": state.get("last_alert"),
            "last_db": state.get("last_db"),
            "last_f2": state.get("last_f2"),
            "last_tier": state.get("last_tier"),
        },
        "tier_label": _tier_label(latest.get("tier")),
        "size_label": _size_label(latest) if latest else "1.5%",
    }


def portal_check(
    *,
    today: date | None = None,
    frame: pd.DataFrame | None = None,
    state_file: Path | None = None,
    log_file: Path | None = None,
    latest_file: Path | None = None,
) -> dict[str, Any]:
    """Read-only dry-run evaluation for the portal. Never sends Telegram or places orders."""
    try:
        result = run_scan(
            today=today,
            dry_run=True,
            frame=frame,
            state_path=state_file,
            log_path=log_file,
            latest_path=latest_file,
            provisional=frame is None,
            skip_contract=True,
        )
        block = public_block(log_file=log_file, latest_file=latest_file, state_file=state_file)
        block["check"] = {
            "ok": True,
            "dry_run": True,
            "alert": bool(result.get("alert")),
            "date": result.get("date"),
        }
        return block
    except Exception as exc:  # noqa: BLE001
        block = public_block(log_file=log_file, latest_file=latest_file, state_file=state_file)
        block["check"] = {"ok": False, "dry_run": True, "error": str(exc)[:200]}
        block["note"] = f"{NOTE} Dry-run check unavailable: {str(exc)[:160]}"
        return block


def cooldown_blocks(result: dict[str, Any], state: dict[str, Any], session_dates: list[date]) -> bool:
    """Live cooldown: independent DB / F2, 5 sessions, matching the 2018–26 replay."""
    today = _as_date(result["date"])
    idx = {d: i for i, d in enumerate(session_dates)}
    if today not in idx:
        return False

    def recent(key: str) -> bool:
        raw = state.get(key)
        if not raw:
            return False
        prev = _as_date(raw)
        if prev not in idx:
            return False
        return idx[today] - idx[prev] <= COOLDOWN_SESSIONS

    blocked_db = bool(result.get("DB")) and recent("last_db")
    blocked_f2 = bool(result.get("F2")) and recent("last_f2")
    # Fire if any unblocked setup remains.
    db_ok = bool(result.get("DB")) and not blocked_db
    f2_ok = bool(result.get("F2")) and not blocked_f2
    return not (db_ok or f2_ok)


def _history_symbol(fetch_history: Callable[..., dict[str, Any]], symbols: list[str], start: str, end: str) -> list[dict[str, Any]]:
    last_err = None
    for sym in symbols:
        blob = fetch_history(sym, start=start, end=end)
        bars = blob.get("bars") or []
        if blob.get("ok") and bars:
            return bars
        last_err = blob.get("error") or blob
    raise RuntimeError(f"Tradier history failed for {symbols}: {last_err}")


def fetch_live_frame(
    today: date,
    *,
    fetch_history: Callable[..., dict[str, Any]] | None = None,
    fetch_quotes: Callable[..., dict[str, Any]] | None = None,
    provisional: bool = True,
) -> pd.DataFrame:
    from odte_scanner.data import tradier

    fetch_history = fetch_history or tradier.fetch_history
    fetch_quotes = fetch_quotes or tradier.fetch_quotes
    start = (today - timedelta(days=420)).isoformat()
    end = today.isoformat()
    spy_bars = _history_symbol(fetch_history, ["SPY"], start, end)
    vix_bars = _history_symbol(fetch_history, ["VIX", "$VIX"], start, end)
    frame = merge_spy_vix(spy_bars, vix_bars)
    if provisional:
        quotes = fetch_quotes(["SPY", "VIX", "$VIX"])
        q = quotes.get("quotes") or {}
        spy_q = q.get("SPY") or {}
        vix_q = q.get("VIX") or q.get("$VIX") or {}
        if spy_q.get("last"):
            frame = apply_provisional_bar(frame, today, spy_q, vix_q)
    return frame


def lookup_contract(today: date, spot: float, symbol: str = "SPY") -> dict[str, Any] | None:
    from odte_scanner.data import tradier

    exp = tradier.fetch_expirations(symbol)
    dates = list(exp.get("dates") or [])

    def chain_for(expiry: str) -> list[dict[str, Any]]:
        blob = tradier.fetch_option_chain(symbol, expiry)
        return list(blob.get("options") or [])

    picked = pick_call_contract(symbol, spot, today, expirations=dates, chain_for=chain_for)
    if picked:
        return picked
    if symbol != "QQQ":
        return lookup_contract(today, spot, "QQQ")
    return None


def run_scan(
    *,
    today: date | None = None,
    dry_run: bool = False,
    send: Callable[[str], Any] | None = None,
    frame: pd.DataFrame | None = None,
    state_path: Path | None = None,
    log_path: Path | None = None,
    latest_path: Path | None = None,
    provisional: bool = True,
    contract: dict[str, Any] | None = None,
    skip_contract: bool = False,
) -> dict[str, Any]:
    """Evaluate today and optionally send one Telegram alert. Never places orders."""
    now = datetime.now(CT)
    today = today or now.date()
    if frame is None:
        frame = fetch_live_frame(today, provisional=provisional)
    result = evaluate_frame(frame, today, with_astro=True)
    session_dates = [_as_date(x) for x in frame["date"]]
    state = load_state(state_path)
    already = str(state.get("last_alert") or "") == result.get("date")
    blocked = already or (cooldown_blocks(result, state, session_dates) if result.get("alert") else False)
    if blocked:
        result["alert"] = False
        result["cooldown"] = True
    else:
        result["cooldown"] = False
    if result.get("alert") and contract is None and not skip_contract:
        try:
            contract = lookup_contract(today, float(result["close"]))
        except Exception as exc:  # noqa: BLE001
            logger.info("option chain lookup failed: %s", exc)
            contract = None
    result["contract"] = contract
    message = format_alert(result, contract) if result.get("alert") else ""
    result["message"] = message
    result["dry_run"] = dry_run
    sent = None
    if result.get("alert") and message and not dry_run:
        sender = send
        if sender is None:
            from odte_scanner.alerts.telegram import send_telegram_text

            sender = send_telegram_text
        sent = sender(message)
        result["telegram"] = sent
        if result.get("DB"):
            state["last_db"] = result["date"]
        if result.get("F2"):
            state["last_f2"] = result["date"]
        state["last_alert"] = result["date"]
        state["last_tier"] = result["tier"]
        save_state(state, state_path)
    elif result.get("alert") and dry_run:
        result["telegram"] = {"ok": False, "skipped": True, "dry_run": True}
    log_row = {k: result.get(k) for k in (
        "date", "DB", "F2", "F12", "tier", "alert", "cooldown", "JupBenefic",
        "StrongBull", "AstroBoost", "jb_desc", "s1", "s2", "t1", "t2",
        "close", "chg_pct", "vix", "setup", "L", "stop", "ema200",
        "size_cap", "below_ema200", "log_only", "dry_run",
    )}
    log_row["alert_only"] = True
    log_row["orders"] = False
    log_row["tier_label"] = _tier_label(result.get("tier"))
    log_row["size_label"] = _size_label(result)
    log_row["exit_plan"] = EXIT_PLAN
    log_row["logged_at"] = datetime.now(timezone.utc).isoformat()
    try:
        append_log(log_row, log_path)
        save_latest(log_row, latest_path)
    except Exception as exc:  # noqa: BLE001
        logger.info("retest astro log failed: %s", exc)
    return result


def in_scan_window(now: datetime | None = None) -> bool:
    current = now or datetime.now(CT)
    if current.tzinfo is None:
        current = current.replace(tzinfo=CT)
    local = current.astimezone(CT)
    if local.weekday() >= 5:
        return False
    from odte_scanner.astro.astro_report import is_trading_day

    if not is_trading_day(local.date()):
        return False
    return SCAN_START <= local.time() <= SCAN_END


def _worker_loop() -> None:
    logger.info("Retest astro scanner started (alert only)")
    last_run: date | None = None
    while True:
        now = datetime.now(CT)
        try:
            if in_scan_window(now) and last_run != now.date():
                run_scan(today=now.date(), dry_run=False)
                last_run = now.date()
        except Exception as exc:  # noqa: BLE001
            logger.exception("retest astro cycle failed: %s", exc)
        time.sleep(30.0)


def start_retest_astro_worker() -> bool:
    """Start the 2:45 PM CT alert-only loop once per process."""
    global _worker_started
    if (os.environ.get("SIGNAL_DESK_OFFLINE") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    if (os.environ.get("RETEST_ASTRO_OFF") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    with _worker_lock:
        if _worker_started:
            return False
        _worker_started = True
    threading.Thread(target=_worker_loop, name="retest-astro-worker", daemon=True).start()
    return True


FORBIDDEN_IMPORT_MARKERS = (
    "webull",
    "auto_trader",
    "sniper_live",
    "manual_stops",
    "place_stock",
    "place_option",
    "place_order",
)


def module_imports(path: str | Path) -> set[str]:
    tree = ast.parse(Path(path).read_text())
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            mods.add(node.module or "")
    return mods
