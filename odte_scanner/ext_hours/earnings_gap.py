"""📈 Earnings Gap desk — SHADOW (alerts only, never orders).

Covers EVERY name in the Nasdaq earnings calendar whose reaction trades today
(previous trading day after the close + today before the open), filtered for
liquidity: price >= $5 and average dollar volume >= $20M. Not limited to the
focus list.

Setups (evaluated on completed 5-minute RTH bars, 9:45 ET onwards):
* GAP_GO       |gap| >= 3%, early RVOL >= 2, last 5m close beyond the 15-minute
               opening range AND on the right side of VWAP (long for gap-ups,
               short for gap-downs). 9:45-10:30 ET.
* DIP_RECLAIM  |gap| >= 3%, an early flush >= 1.5% below the open, then a 5m
               close back above VWAP AND the 15-minute high. Long. 9:45-12:00 ET.
               (The Dec 2 2026 CRDO $105 -> $111 case.)
* GAP_FADE     gap-up >= 3% that fails: 5m close below VWAP AND the 15-minute
               low. Tagged short/fade. 9:45-11:00 ET.

Outcomes are logged at +1h, the close, next-day close and 3-day close.
Every price shown is a reference "Limit" for a shadow entry; nothing is routed.
This module never imports a broker, router, or order path.
Kill switch: ``EARNINGS_GAP_OFF=1``. Ledger: ``outputs/earnings_gap_shadow.json``.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Callable

from odte_scanner.ext_hours.common import (
    CT,
    ET,
    JsonLedger,
    default_sender,
    env_flag,
    in_window,
    is_trading_day,
    money,
    now_ct,
    prev_trading_day,
    resolve_path,
)

logger = logging.getLogger(__name__)

KILL_ENV = "EARNINGS_GAP_OFF"
LABEL = "📈 EARNINGS GAP — SHADOW (alerts only, no order placed)"
NOTE = "Alert only: this desk never places, sizes, routes, or exits an order."

MIN_PRICE = 5.0
MIN_DOLLAR_VOL = 20_000_000.0
GAP_MIN = 0.03
RVOL_MIN = 2.0
FLUSH_MIN = 0.015
MAX_ALERTS_PER_DAY = 15
EVAL_EVERY_SEC = 120
MAX_CANDIDATES = 60

# CT windows
WINDOW_REFRESH = (time(6, 30), time(8, 20))
TAPE1 = (time(8, 20), time(8, 30))      # 9:20 ET pre-open tape + watch list
TAPE2 = (time(8, 35), time(8, 45))      # 9:35 ET tape
EVAL = (time(8, 45), time(11, 5))       # 9:45 ET -> 12:05 ET
SETTLE = (time(15, 5), time(17, 0))     # close marks
EVENING_WINDOW = (time(16, 0), time(18, 0))  # tomorrow's list

# ET bar windows per setup (bar END times)
GO_END = time(10, 30)
RECLAIM_END = time(12, 0)
FADE_END = time(11, 0)

BACKTEST_LINE = "Backtest: see /api/earnings_gap (shadow until validated)"


def is_off() -> bool:
    return env_flag(KILL_ENV)


# --------------------------------------------------------------------------- pure logic
@dataclass
class Bar:
    t: datetime  # bar START, ET
    o: float
    h: float
    l: float
    c: float
    v: float
    vwap: float | None = None

    @property
    def end(self) -> datetime:
        return self.t + timedelta(minutes=5)


# Share of a normal day's volume traded by N minutes after the open (U-shaped curve).
_VOL_CURVE = [(0, 0.0), (15, 0.10), (30, 0.16), (60, 0.25), (120, 0.40), (240, 0.65), (390, 1.0)]


def expected_volume_frac(minutes: float) -> float:
    for (m0, f0), (m1, f1) in zip(_VOL_CURVE, _VOL_CURVE[1:]):
        if minutes <= m1:
            return f0 + (f1 - f0) * (max(minutes, m0) - m0) / (m1 - m0)
    return 1.0


def scan_bars(
    bars: list[Bar],
    prev_close: float,
    avg_volume: float | None,
    *,
    gap_min: float = GAP_MIN,
    rvol_min: float = RVOL_MIN,
    flush_min: float = FLUSH_MIN,
    reclaim: str = "vwap_orh",
    short_reclaim_guard: bool = True,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """First trigger per setup, walking completed 5m RTH bars (shared with the backtest).

    ``bars`` must be today's regular-session 5-minute bars in time order.
    Only bars whose end is at or before ``now`` are used. Tradier timesales includes the
    in-progress 5-minute bucket with last as close; evaluating that bucket can fire a
    dip-reclaim or gap-and-go on a wick, then the completed bar closes back through the
    trigger (CRM Dec 3 2026: partial 08:55 CT last 173.75 vs completed close 172.66,
    below the 15-minute high 173.25). The first *completed* close above the high was 09:35.
    """
    rth = [b for b in bars if time(9, 30) <= b.t.time() < time(16, 0)]
    if now is not None:
        asof = now.astimezone(ET) if now.tzinfo else now.replace(tzinfo=ET)
        rth = [b for b in rth if b.end <= asof]
    if len(rth) < 3 or not prev_close:
        return []
    o = rth[0].o
    gap = o / prev_close - 1.0
    if abs(gap) < gap_min:
        return []
    or_bars = rth[:3]
    orh = max(b.h for b in or_bars)
    orl = min(b.l for b in or_bars)
    out: dict[str, dict[str, Any]] = {}
    pv = vol = 0.0
    low = float("inf")
    flushed = False
    flush_low = None
    # Gap-and-go SHORT guard (backtested Dec 2 2026, improved +1h and close in both halves): if price already
    # traded back above the 15-min high after the range formed (a reclaim attempt, the CRDO Dec 2 case), skip it.
    reclaim_attempt = False
    for i, b in enumerate(rth):
        tp = b.vwap if b.vwap else (b.h + b.l + b.c) / 3.0
        pv += tp * b.v
        vol += b.v
        vwap = pv / vol if vol > 0 else b.c
        low = min(low, b.l)
        if low <= o * (1 - flush_min):
            flushed = True
            flush_low = low
        if i < 2:
            continue  # need the 15-minute range complete (bar ending 9:45)
        end = b.end.time()
        mins = (b.end - rth[0].t).total_seconds() / 60.0
        rvol = None
        if avg_volume:
            exp = avg_volume * expected_volume_frac(mins)
            rvol = vol / exp if exp > 0 else None
        ctx = {"gap": gap, "open": o, "orh": orh, "orl": orl, "vwap": vwap, "rvol": rvol,
               "entry": b.c, "bar_end": b.end, "prev_close": prev_close, "idx": i}
        if "GAP_GO" not in out and end <= GO_END and rvol is not None and rvol >= rvol_min:
            if gap > 0 and b.c > orh and b.c > vwap:
                out["GAP_GO"] = {**ctx, "setup": "GAP_GO", "side": "LONG"}
            elif gap < 0 and b.c < orl and b.c < vwap and not (short_reclaim_guard and reclaim_attempt):
                out["GAP_GO"] = {**ctx, "setup": "GAP_GO", "side": "SHORT"}
        if "DIP_RECLAIM" not in out and end <= RECLAIM_END and flushed:
            ok = b.c > vwap
            if reclaim == "vwap_orh":
                ok = ok and b.c > orh
            elif reclaim == "vwap_open":
                ok = ok and b.c > o
            if ok:
                out["DIP_RECLAIM"] = {**ctx, "setup": "DIP_RECLAIM", "side": "LONG", "flush_low": flush_low}
        if "GAP_FADE" not in out and end <= FADE_END and gap > 0 and b.c < vwap and b.c < orl:
            out["GAP_FADE"] = {**ctx, "setup": "GAP_FADE", "side": "SHORT"}
        if i >= 3 and b.h > orh:
            reclaim_attempt = True  # seen on this bar -> applies from the next bar on
    return list(out.values())


def liquid(q: dict[str, Any]) -> tuple[bool, str]:
    prev = float(q.get("prevclose") or 0)
    avg = float(q.get("average_volume") or 0)
    if prev < MIN_PRICE:
        return False, f"price ${prev:.2f} < ${MIN_PRICE:.0f}"
    if avg * prev < MIN_DOLLAR_VOL:
        return False, f"avg $ volume ${avg * prev / 1e6:.1f}M < ${MIN_DOLLAR_VOL / 1e6:.0f}M"
    return True, "liquid"


FADE_WARNING = "⚠️ Backtest: this setup lost money (-3% avg 3-day) - informational only"

SETUP_TEXT = {
    ("GAP_GO", "LONG"): "Gap-and-go LONG",
    ("GAP_GO", "SHORT"): "Gap-and-go SHORT (gap-down continuation)",
    ("DIP_RECLAIM", "LONG"): "Post-earnings dip-reclaim LONG",
    ("GAP_FADE", "SHORT"): "Failed gap-up FADE (short)",
}


def _ct_hm(dt: datetime) -> str:
    return dt.astimezone(CT).strftime("%-I:%M %p CT")


def build_alert_text(sig: dict[str, Any], meta: dict[str, Any] | None = None, stats_line: str | None = None) -> str:
    meta = meta or {}
    when = "after the close" if str(meta.get("session") or "").startswith("amc") else (
        "before the open" if str(meta.get("session") or "").startswith("bmo") else "(time not supplied)")
    lines = [LABEL, f"{sig['symbol']} · {SETUP_TEXT.get((sig['setup'], sig['side']), sig['setup'])}"]
    lines.append(
        f"Earnings {meta.get('report_date') or ''} {when} · gap {sig['gap'] * 100:+.1f}% "
        f"(prev close {money(sig['prev_close'])} → open {money(sig['open'])})"
    )
    if sig["setup"] == "DIP_RECLAIM" and sig.get("flush_low"):
        lines.append(
            f"Flushed to {money(sig['flush_low'])} ({(sig['flush_low'] / sig['open'] - 1) * 100:+.1f}% vs open), "
            f"reclaimed VWAP {money(sig['vwap'])} and 15-min high {money(sig['orh'])}"
        )
    else:
        lines.append(f"15-min range {money(sig['orl'])}–{money(sig['orh'])} · VWAP {money(sig['vwap'])}")
    rv = f" · RVOL {sig['rvol']:.1f}×" if sig.get("rvol") else ""
    lines.append(f"Shadow entry ref: Limit {money(sig['entry'])} at {_ct_hm(sig['bar_end'])}{rv}")
    if sig["side"] == "LONG":
        inval = sig.get("flush_low") or sig["orl"]
        lines.append(f"Invalidation ref: below {money(inval)}")
    else:
        lines.append(f"Invalidation ref: above {money(max(sig['orh'], sig['vwap']))}")
    lines.append("Tracked: +1h, close, next-day close, 3-day close.")
    if sig["setup"] == "GAP_FADE":
        lines.append(FADE_WARNING)
    lines.append(stats_line or BACKTEST_LINE)
    lines.append("Shadow log only — no order placed.")
    text = "\n".join(lines)
    return text.replace("Sure Winner", "Gold Setup").replace("sure winner", "Gold Setup")


def build_watch_text(rows: list[dict[str, Any]]) -> str:
    lines = [LABEL, "Pre-open earnings gappers (9:20 ET tape, liquid names):"]
    for r in rows[:15]:
        lines.append(f"{r['symbol']} {r['gap'] * 100:+.1f}% · pre {money(r['last'])} vs close {money(r['prevclose'])}")
    lines.append("Watching for gap-and-go, dip-reclaim and failed-gap fade from 9:45 ET. Alerts only.")
    return "\n".join(lines)


# --------------------------------------------------------------------------- data
def _bars_tradier(symbol: str, day: date) -> list[Bar]:
    from odte_scanner.data import tradier

    res = tradier.fetch_timesales(symbol, interval="5min", start=f"{day} 09:30", end=f"{day} 16:00",
                                  session_filter="open")
    out = []
    for row in res.get("bars") or []:
        try:
            ts = datetime.fromisoformat(str(row.get("time"))).replace(tzinfo=ET)
            out.append(Bar(ts, float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]),
                           float(row.get("volume") or 0), float(row["vwap"]) if row.get("vwap") else None))
        except Exception:  # noqa: BLE001
            continue
    return out


def _bars_yahoo(symbol: str, day: date) -> list[Bar]:
    import yfinance as yf

    df = yf.download(symbol, period="5d", interval="5m", prepost=False, progress=False, multi_level_index=False)
    out = []
    for ts, r in (df if df is not None else []).iterrows():
        t = ts.tz_convert(ET).to_pydatetime()
        if t.date() == day:
            out.append(Bar(t, float(r["Open"]), float(r["High"]), float(r["Low"]), float(r["Close"]), float(r["Volume"] or 0)))
    return out


class DataSource:
    """Read-only. Tradier first (configured on Fly), Yahoo bars as a fallback. No Polygon."""

    def quotes(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        try:
            from odte_scanner.data import tradier

            return (tradier.fetch_quotes(list(symbols)) or {}).get("quotes") or {}
        except Exception as exc:  # noqa: BLE001
            logger.warning("earnings gap quotes failed: %s", type(exc).__name__)
            return {}

    def bars(self, symbol: str, day: date) -> list[Bar]:
        for fn in (_bars_tradier, _bars_yahoo):
            try:
                b = fn(symbol, day)
                if b:
                    return b
            except Exception as exc:  # noqa: BLE001
                logger.warning("earnings gap bars %s failed: %s", symbol, type(exc).__name__)
        return []


def focus_symbols() -> list[str]:
    syms: list[str] = []
    try:
        from odte_scanner.calendars import resolve_universe
        from odte_scanner.config import load_config

        syms = resolve_universe(load_config())
    except Exception:  # noqa: BLE001
        pass
    if not syms:
        try:
            from odte_scanner.data.universe import FOCUS_DEFAULT

            syms = list(FOCUS_DEFAULT)
        except Exception:  # noqa: BLE001
            syms = []
    return [s for s in syms if s not in {"SPX", "XSP"} and s.isascii()]


# --------------------------------------------------------------------------- desk
class EarningsGapShadow:
    def __init__(
        self,
        *,
        data: Any | None = None,
        sender: Callable[[str], Any] | None = None,
        clock: Callable[[], datetime] | None = None,
        ledger_path=None,
        window_fetch: Callable[[date], list[dict[str, str]]] | None = None,
        window_path=None,
    ) -> None:
        self.data = data if data is not None else DataSource()
        self.sender = sender if sender is not None else default_sender
        self.clock = clock
        self.window_fetch = window_fetch
        self.window_path = window_path
        self.ledger = JsonLedger(
            ledger_path or resolve_path("EARNINGS_GAP_SHADOW_PATH", "outputs/earnings_gap_shadow.json"),
            {"desk": "earnings_gap", "shadow": True, "days": {}, "signals": [], "runs": {}},
        )
        self._lock = threading.RLock()
        self._last_eval: datetime | None = None
        self.last_error: str | None = None

    # ------------------------------------------------------------ calendar
    def _window(self, today: date, force: bool = False) -> dict[str, Any]:
        from odte_scanner.ext_hours import earnings_calendar as EC

        if force:
            return EC.refresh_window(today, path=self.window_path, fetch=self.window_fetch)
        return EC.load_window(self.window_path)

    def reporters(self, day: date, window: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        from odte_scanner.ext_hours import earnings_calendar as EC

        return EC.reaction_day_reporters(day, window if window is not None else self._window(day))

    # ------------------------------------------------------------ ticks
    def tick(self, now: datetime | None = None) -> None:
        if is_off():
            return
        now = now.astimezone(CT) if now else now_ct(self.clock)
        d = now.date()
        with self._lock:
            data = self.ledger.load()
            runs = data.setdefault("runs", {})
            try:
                if not is_trading_day(d):
                    return
                if in_window(now, *WINDOW_REFRESH) and runs.get("window") != d.isoformat():
                    self._window(d, force=True)
                    runs["window"] = d.isoformat()
                    self.ledger.save(data)
                if in_window(now, *TAPE1) and runs.get("tape1") != d.isoformat():
                    self.tape(d, data, now, "tape1", send_watch=True)
                    runs["tape1"] = d.isoformat()
                    self.ledger.save(data)
                if in_window(now, *TAPE2) and runs.get("tape2") != d.isoformat():
                    self.tape(d, data, now, "tape2", send_watch=False)
                    runs["tape2"] = d.isoformat()
                    self.ledger.save(data)
                if in_window(now, *EVAL) and (
                    self._last_eval is None or (now - self._last_eval).total_seconds() >= EVAL_EVERY_SEC
                ):
                    self._last_eval = now
                    if self.evaluate(d, data, now):
                        pass
                    self._mark_1h(data, now)
                    self.ledger.save(data)
                if in_window(now, *SETTLE) and runs.get("settle") != d.isoformat():
                    self._mark_1h(data, now)
                    self.settle(d, data)
                    runs["settle"] = d.isoformat()
                    self.ledger.save(data)
                if in_window(now, *EVENING_WINDOW) and runs.get("evening") != d.isoformat():
                    self._window(d, force=True)
                    runs["evening"] = d.isoformat()
                    self.ledger.save(data)
                self.last_error = None
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
                logger.warning("earnings gap tick failed: %s", self.last_error)

    def _day(self, data: dict[str, Any], d: date) -> dict[str, Any]:
        days = data.setdefault("days", {})
        day = days.setdefault(d.isoformat(), {"candidates": [], "skipped": [], "alerts_sent": 0})
        for old in sorted(days)[:-10]:
            days.pop(old, None)
        return day

    # ------------------------------------------------------------ 9:20 / 9:35 ET tape
    def tape(self, d: date, data: dict[str, Any], now: datetime, name: str, *, send_watch: bool) -> dict[str, Any]:
        reps = self.reporters(d)
        meta = {r["symbol"]: r for r in reps}
        syms = sorted(set(meta) | set(focus_symbols()))
        quotes = self.data.quotes(syms) or {}
        day = self._day(data, d)
        cands, skipped = [], []
        tape_rows: dict[str, dict[str, Any]] = {}
        for sym in syms:
            q = quotes.get(sym) or {}
            last, prev = float(q.get("last") or 0), float(q.get("prevclose") or 0)
            gap = (last / prev - 1.0) if last and prev else None
            tape_rows[sym] = {"last": last or None, "prevclose": prev or None, "gap": None if gap is None else round(gap, 4),
                              "average_volume": q.get("average_volume"), "reporter": sym in meta}
            if sym not in meta:
                continue
            ok, why = liquid(q) if q else (False, "no quote")
            if not ok:
                skipped.append({"symbol": sym, "why": why})
                continue
            row = {"symbol": sym, "gap": round(gap or 0.0, 4), "last": last, "prevclose": prev,
                   "average_volume": q.get("average_volume"), "report_date": meta[sym].get("report_date"),
                   "session": meta[sym].get("session")}
            if gap is not None and abs(gap) >= GAP_MIN:
                cands.append(row)
        cands.sort(key=lambda r: -abs(r["gap"]))
        day["reporters"] = sorted(meta)
        day["candidates"] = cands[:MAX_CANDIDATES]
        day["skipped"] = skipped[-200:]
        day[name] = {"at": now.isoformat(timespec="seconds"), "n_quotes": len(quotes), "n_symbols": len(syms)}
        data["tape"] = {"date": d.isoformat(), "name": name, "at": now.isoformat(timespec="seconds"), "rows": tape_rows}
        if send_watch and cands:
            day["watch_sent"] = bool((self._send(build_watch_text(cands)) or {}).get("ok"))
        return day

    # ------------------------------------------------------------ 9:45 ET+
    def evaluate(self, d: date, data: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
        day = self._day(data, d)
        if not day.get("candidates") and not day.get("eval_seeded"):
            # Late start (e.g. deploy after the open): seed the list from live quotes.
            self.tape(d, data, now, "tape_late", send_watch=False)
            day["eval_seeded"] = True
        fired: list[dict[str, Any]] = []
        have = {(s["date"], s["symbol"], s["setup"]) for s in data.get("signals", [])}
        stats_line = self.stats_line(data)
        for c in day.get("candidates") or []:
            bars = self.data.bars(c["symbol"], d)
            if not bars:
                continue
            for sig in scan_bars(bars, c["prevclose"], c.get("average_volume"), now=now):
                key = (d.isoformat(), c["symbol"], sig["setup"])
                if key in have:
                    continue
                sig["symbol"] = c["symbol"]
                rec = {
                    "id": f"{d.isoformat()}-{c['symbol']}-{sig['setup']}",
                    "date": d.isoformat(), "symbol": c["symbol"], "setup": sig["setup"], "side": sig["side"],
                    "gap": round(sig["gap"], 4), "prev_close": sig["prev_close"], "open": sig["open"],
                    "orh": sig["orh"], "orl": sig["orl"], "vwap": round(sig["vwap"], 4),
                    "rvol": None if sig.get("rvol") is None else round(sig["rvol"], 2),
                    "flush_low": sig.get("flush_low"), "entry": sig["entry"],
                    "entry_ct": sig["bar_end"].astimezone(CT).strftime("%Y-%m-%d %H:%M"),
                    "report_date": c.get("report_date"), "session": c.get("session"),
                    "late": (now - sig["bar_end"]).total_seconds() > 15 * 60,
                    "shadow": True, "orders_placed": 0, "status": "open",
                }
                sent = False
                if not rec["late"] and day.get("alerts_sent", 0) < MAX_ALERTS_PER_DAY:
                    sent = bool((self._send(build_alert_text(sig, c, stats_line)) or {}).get("ok"))
                    day["alerts_sent"] = day.get("alerts_sent", 0) + 1
                rec["telegram_ok"] = sent
                data.setdefault("signals", []).append(rec)
                have.add(key)
                fired.append(rec)
        data["signals"] = data.get("signals", [])[-500:]
        return fired

    def _price_now(self, sym: str) -> float | None:
        q = (self.data.quotes([sym]) or {}).get(sym) or {}
        v = q.get("last") or q.get("close")
        return float(v) if v else None

    def _mark_1h(self, data: dict[str, Any], now: datetime) -> None:
        for s in data.get("signals", []):
            if s.get("px_1h") is not None or s.get("date") != now.date().isoformat():
                continue
            t0 = datetime.strptime(s["entry_ct"], "%Y-%m-%d %H:%M").replace(tzinfo=CT)
            if now - t0 < timedelta(minutes=60):
                continue
            bars = self.data.bars(s["symbol"], now.date())
            target = t0 + timedelta(minutes=60)
            px = None
            for b in bars:
                if b.end <= target.astimezone(ET):
                    px = b.c
            s["px_1h"] = px if px is not None else self._price_now(s["symbol"])

    # ------------------------------------------------------------ 3:05 PM CT
    def settle(self, d: date, data: dict[str, Any]) -> None:
        opens = [s for s in data.get("signals", []) if s.get("status") == "open"]
        if not opens:
            return
        quotes = self.data.quotes(sorted({s["symbol"] for s in opens})) or {}
        for s in opens:
            q = quotes.get(s["symbol"]) or {}
            px = q.get("last") or q.get("close")
            if not px:
                continue
            px = float(px)
            age = _trading_days_between(date.fromisoformat(s["date"]), d)
            if age == 0:
                s["px_close"] = px
            elif age == 1:
                s["px_next"] = px
            elif age >= 3:
                s["px_3d"] = px
                s["status"] = "closed"
            for k in ("px_1h", "px_close", "px_next", "px_3d"):
                if s.get(k) is not None:
                    s["ret_" + k[3:]] = round(_ret(s, s[k]), 5)

    # ------------------------------------------------------------ views
    def stats(self, data: dict[str, Any] | None = None) -> dict[str, Any]:
        data = data or self.ledger.load()
        out: dict[str, Any] = {}
        for s in data.get("signals", []):
            k = f"{s['setup']}_{s['side']}"
            row = out.setdefault(k, {"n": 0})
            row["n"] += 1
            for h in ("1h", "close", "next", "3d"):
                v = s.get("ret_" + h)
                if v is None:
                    continue
                acc = row.setdefault(h, {"n": 0, "sum": 0.0, "wins": 0})
                acc["n"] += 1
                acc["sum"] += v
                acc["wins"] += v > 0
        for row in out.values():
            for h in ("1h", "close", "next", "3d"):
                acc = row.get(h)
                if acc:
                    row[h] = {"n": acc["n"], "avg_pct": round(acc["sum"] / acc["n"] * 100, 2),
                              "win_pct": round(acc["wins"] / acc["n"] * 100, 1)}
        return out

    def stats_line(self, data: dict[str, Any]) -> str:
        bt = data.get("backtest_line")
        return bt or BACKTEST_LINE

    def status(self) -> dict[str, Any]:
        data = self.ledger.load()
        today = now_ct(self.clock).date().isoformat()
        days = data.get("days") or {}
        return {
            "ok": True,
            "label": LABEL,
            "note": NOTE,
            "alert_only": True,
            "shadow": True,
            "orders_placed": 0,
            "enabled": not is_off(),
            "kill_switch_env": KILL_ENV,
            "rules": {"min_price": MIN_PRICE, "min_avg_dollar_volume": MIN_DOLLAR_VOL, "gap_min": GAP_MIN,
                      "rvol_min": RVOL_MIN, "flush_min": FLUSH_MIN, "setups": sorted({v for v in SETUP_TEXT.values()})},
            "today": days.get(today) or {},
            "recent_days": {k: {kk: v.get(kk) for kk in ("reporters", "candidates", "alerts_sent")} for k, v in sorted(days.items())[-3:]},
            "signals": list(reversed(data.get("signals", [])))[:100],
            "stats": self.stats(data),
            "runs": data.get("runs") or {},
            "last_error": self.last_error,
        }

    def gappers(self, min_gap: float = GAP_MIN, limit: int = 40) -> list[str]:
        """Symbols gapping >= min_gap on the latest tape (feeds the app's live-quote list)."""
        data = self.ledger.load()
        tape = data.get("tape") or {}
        if tape.get("date") != now_ct(self.clock).date().isoformat():
            return []
        rows = [(s, r) for s, r in (tape.get("rows") or {}).items() if r.get("gap") is not None and abs(r["gap"]) >= min_gap]
        rows.sort(key=lambda x: (not x[1].get("reporter"), -abs(x[1]["gap"])))
        cands = [c["symbol"] for c in ((data.get("days") or {}).get(tape["date"]) or {}).get("candidates") or []]
        out = list(dict.fromkeys(cands + [s for s, _ in rows]))
        return out[:limit]

    def _send(self, text: str) -> dict[str, Any]:
        try:
            return self.sender(text) or {}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": type(exc).__name__}


def _ret(s: dict[str, Any], px: float) -> float:
    r = px / s["entry"] - 1.0
    return r if s["side"] == "LONG" else -r


def _trading_days_between(a: date, b: date) -> int:
    n, d = 0, a
    while d < b:
        d += timedelta(days=1)
        if is_trading_day(d):
            n += 1
    return n


def upcoming_reporters(today: date, window: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Tomorrow's reaction list (today AMC + next trading day BMO)."""
    from odte_scanner.ext_hours import earnings_calendar as EC
    from odte_scanner.ext_hours.common import next_trading_day

    return EC.reaction_day_reporters(next_trading_day(today), window)


__all__ = ["EarningsGapShadow", "scan_bars", "Bar", "build_alert_text", "liquid", "upcoming_reporters", "prev_trading_day"]
