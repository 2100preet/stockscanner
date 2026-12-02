"""MWF Reversal (0DTE mean reversal on Mon/Wed/Fri expiry days): SHADOW desk (alerts only, never an order).

Pre-registered rule (/workspace/mwf_reversal/strategy/PREREG.md, Dec 2 2026), built only from
features that held in both halves of the Sep-Dec 2026 study. On 5-minute RTH bars (CT):

Universe: SPY QQQ IWM + the Monday/Wednesday-expiry names. A ticker is eligible only on a
Mon/Wed/Fri that has a SAME-DAY listed expiry (checked against the live expirations list, so
earnings-day Mon/Wed gaps such as AVGO Dec 9 are skipped automatically).
1. Gap down: session open <= prior close - 0.5 x ATR(20).
2. Extension cap: (open - session low so far) <= 1.0 x ATR at the signal bar.
3. Trigger: the first completed bar that either (a) closes above session VWAP after closing
   at/below it on the previous bar, or (b) breaks out of a higher low (a low that holds
   >= 0.1 ATR above the session low, then a close above the bounce high).
4. Signal-bar start 8:35-9:25 AM CT (closes by 9:30); nothing after that.
5. SPY's same 5-minute bar closes above SPY's session VWAP.
6. Confluence: RSI(14, 5m) at the low bar <= 20, OR the session low swept the prior-day low.
One signal per ticker per day.

Shadow trade: the same-day expiry call, first listed strike at/above the signal-bar close (ATM).
The next strike up (1 OTM) is logged for reference. Entry = Tradier ask ("Limit"). Exits, first hit:
+100% at the bid (target), a completed 5m close below the session low at the signal (stop),
or 1:00 PM CT at the bid (time stop). Size 1.0 on Mon/Wed, 0.5 on Fri (shadow bookkeeping only).

The backtest FAILED its pre-registered pass criteria (see BACKTEST_LINE). This desk exists to
collect live evidence, nothing more. 30 trading days from 2026-12-03; promotion is never
automatic and needs owner approval.

Data: read-only Tradier market data. Never touches Bullflow (no SSE, no REST) or Polygon.
Imports no broker, router or order path. Kill switch ``MWF_REVERSAL_SHADOW_OFF=1``.
Ledger ``outputs/mwf_reversal_shadow.json``. Endpoint ``/api/mwf_reversal_shadow``.
"""
from __future__ import annotations

import logging
import math
import threading
from datetime import date, datetime, time, timedelta
from typing import Any, Callable

from odte_scanner.ext_hours.common import (
    CT,
    JsonLedger,
    default_sender,
    env_flag,
    is_trading_day,
    money,
    now_ct,
    resolve_path,
)
from odte_scanner.signals.morning_sweep_shadow import tally, trading_days_between
from odte_scanner.signals.reversal_shadow import TradierMarket, atr20, occ

logger = logging.getLogger(__name__)

KILL_ENV = "MWF_REVERSAL_SHADOW_OFF"
LEDGER_ENV = "MWF_REVERSAL_SHADOW_PATH"
SHADOW_LABEL = "MWF Reversal (shadow)"
UNIVERSE = ("SPY", "QQQ", "IWM", "TSLA", "AAPL", "AMZN", "META", "MSFT", "GOOGL", "NVDA", "AMD", "AVGO",
            "MU", "SPCX", "SMH", "XLF", "TQQQ", "GLD", "IBIT", "SLV", "GDX", "XLE")
GAP_ATR = 0.5
EXT_CAP_ATR = 1.0
HL_ATR = 0.1
RSI_MAX = 20.0
RSI_N = 14
TARGET = 1.0  # +100% (2x)
SIGNAL_START, SIGNAL_END = time(8, 35), time(9, 25)  # CT, signal-bar start
SESSION_OPEN = time(8, 30)
TIME_STOP = time(13, 0)
BAR = timedelta(minutes=5)
ENTRY_GIVE_UP = timedelta(minutes=10)
EXIT_GIVE_UP = timedelta(minutes=30)
BAR_REFRESH = timedelta(seconds=60)
COMMISSION = 0.0065
SHADOW_DAYS = 30
GATE = {"min_trades": 30, "min_t": 2.0, "max_ticker_share": 0.5}
START_DAY = "2026-12-03"
SIZE = {0: 1.0, 2: 1.0, 4: 0.5}

BACKTEST_LINE = ("Backtest Sep 1-Dec 2 2026 (modeled 0DTE prices): 70 trades, +13%/trade, but Nov 25 alone carried it. "
                 "Ex-Nov 25: 52 trades, +1%/trade (Sep-Oct +19%, Oct-Dec -9%), walk-forward -16%/trade, day-clustered t -0.2")
WARNING_LINE = "⚠️ Failed the pre-registered test. Shadow only, not a trade signal; no order is placed."
GATE_LINE = "30-trading-day shadow test · gate: 30+ trades, t ≥ 2.0, no ticker > 50% of profit · never auto-promotes"
HEADER = "🔄 " + SHADOW_LABEL + " — alerts only, no order placed"


def is_off() -> bool:
    return env_flag(KILL_ENV)


def _f(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


# ------------------------------------------------------------------ pure rule
def prior_day(daily: list[dict[str, Any]], today: date) -> dict[str, float] | None:
    """Close and low of the last regular-session daily bar strictly before ``today``."""
    rows = []
    for b in daily:
        try:
            d = date.fromisoformat(str(b.get("date"))[:10])
        except ValueError:
            continue
        c, lo = _f(b.get("close")), _f(b.get("low"))
        if d < today and c is not None and lo is not None:
            rows.append((d, c, lo))
    if not rows:
        return None
    rows.sort()
    return {"close": rows[-1][1], "low": rows[-1][2]}


def rsi_series(closes: list[float], n: int = RSI_N) -> list[float | None]:
    """Wilder-style RSI (EWM alpha = 1/n), same as the backtest's pandas version."""
    out: list[float | None] = []
    up = dn = None
    for i, c in enumerate(closes):
        if i == 0:
            out.append(None)
            continue
        d = c - closes[i - 1]
        u, w = max(d, 0.0), max(-d, 0.0)
        if up is None:
            up, dn = u, w
        else:
            up = up + (u - up) / n
            dn = dn + (w - dn) / n
        out.append(100.0 if dn == 0 else 100.0 - 100.0 / (1.0 + up / dn))
    return out


def vwap_series(bars: list[dict[str, Any]]) -> list[float]:
    pv = vv = 0.0
    out = []
    for b in bars:
        tp = (b["h"] + b["l"] + b["c"]) / 3.0
        pv += tp * b["v"]
        vv += b["v"]
        out.append(pv / vv if vv > 0 else b["c"])
    return out


def spy_above_vwap(spy_bars: list[dict[str, Any]]) -> dict[str, bool]:
    vw = vwap_series(spy_bars)
    return {b["t"].astimezone(CT).strftime("%H:%M"): b["c"] > v for b, v in zip(spy_bars, vw)}


def detect(bars: list[dict[str, Any]], hist_closes: list[float], atr: float, prev: dict[str, float],
           spy_ok: dict[str, bool], ticker: str = "") -> dict[str, Any] | None:
    """First MWF-reversal signal on COMPLETED 5-minute RTH bars of one session (oldest first).

    ``hist_closes``: prior sessions' 5m closes (RSI warm-up). ``spy_ok``: 'HH:MM' -> SPY close > VWAP.
    """
    if not bars or not atr or atr <= 0 or not prev:
        return None
    o0 = bars[0]["o"]
    if o0 > prev["close"] - GAP_ATR * atr:
        return None
    h = [b["h"] for b in bars]
    lo_ = [b["l"] for b in bars]
    c = [b["c"] for b in bars]
    vw = vwap_series(bars)
    rs_all = rsi_series(list(hist_closes) + c)
    rs = rs_all[len(hist_closes):]
    tm = [b["t"].astimezone(CT) for b in bars]
    low, iL = math.inf, -1
    for i in range(len(bars)):
        if lo_[i] < low:
            low, iL = lo_[i], i
        t = tm[i].time()
        if t < SIGNAL_START:
            continue
        if t > SIGNAL_END:
            break
        if (o0 - low) > EXT_CAP_ATR * atr:
            continue
        trig = None
        if c[i] > vw[i] and (i == 0 or c[i - 1] <= vw[i - 1]):
            trig = "VWAP reclaim"
        if trig is None and i - iL >= 3:
            seg = h[iL + 1:i]
            if len(seg) >= 2:
                jb = iL + 1 + max(range(len(seg)), key=lambda k: seg[k])
                bounce = h[jb]
                if jb < i - 1 and min(lo_[jb + 1:i]) > low + HL_ATR * atr and c[i] > bounce and c[i - 1] <= bounce:
                    trig = "higher-low breakout"
        if trig is None:
            continue
        slot = tm[i].strftime("%H:%M")
        if ticker != "SPY" and not spy_ok.get(slot, False):
            continue
        rl = [r for r in rs[max(0, iL - 1):iL + 1] if r is not None]
        rsi_low = min(rl) if rl else None
        swept = low < prev["low"]
        if not ((rsi_low is not None and rsi_low <= RSI_MAX) or swept):
            continue
        return {"trigger": trig, "signal_bar": tm[i].isoformat(), "ref_price": c[i], "session_low": low,
                "low_bar": tm[iL].isoformat(), "gap_atr": round((o0 - prev["close"]) / atr, 3),
                "extension_atr": round((o0 - low) / atr, 3),
                "rsi_at_low": None if rsi_low is None else round(rsi_low, 1), "swept_prior_low": bool(swept)}
    return None


def pick_strikes(strikes: list[float], ref: float) -> tuple[float | None, float | None]:
    ks = sorted(float(k) for k in strikes)
    up = [k for k in ks if k >= ref - 1e-9]
    return (up[0] if up else None, up[1] if len(up) > 1 else None)


def stop_hit(bars: list[dict[str, Any]], after_iso: str, level: float) -> bool:
    after = datetime.fromisoformat(after_iso)
    return any(b["t"] > after and b["c"] < level for b in bars)


def gate(t: dict[str, Any], today: date) -> dict[str, Any]:
    start = date.fromisoformat(START_DAY)
    days = trading_days_between(start, today) if today >= start else 0
    checks = {
        "trades": t["trades"] >= GATE["min_trades"],
        "t_stat": (t.get("t_stat") or -99) >= GATE["min_t"],
        "concentration": t.get("max_ticker_share") is not None and t["max_ticker_share"] <= GATE["max_ticker_share"],
    }
    if days < SHADOW_DAYS:
        verdict = "collecting"
    elif t["trades"] < GATE["min_trades"]:
        verdict = "extend (fewer than 30 trades)"
    else:
        verdict = "pass (needs owner approval)" if all(checks.values()) else "fail"
    return {**GATE, "shadow_days": SHADOW_DAYS, "start_day": START_DAY, "trading_days_elapsed": days,
            "checks": checks, "verdict": verdict, "auto_promote": False}


# ------------------------------------------------------------------ copy
def _label(t: dict[str, Any]) -> str:
    exp = t.get("expiry") or ""
    md = f"{exp[5:7]}/{exp[8:10]}" if len(exp) == 10 else exp
    k = t.get("strike")
    return f"{t['ticker']} {md} ${'' if k is None else f'{k:g}'}C 0DTE"


def _clock(iso: str | None) -> str:
    if not iso:
        return "—"
    return datetime.fromisoformat(iso).astimezone(CT).strftime("%a %-I:%M %p CT")


def build_alert_text(t: dict[str, Any]) -> str:
    conf = []
    if t.get("rsi_at_low") is not None and t["rsi_at_low"] <= RSI_MAX:
        conf.append(f"RSI {t['rsi_at_low']} at the low")
    if t.get("swept_prior_low"):
        conf.append("swept the prior-day low")
    lines = [HEADER,
             f"{_label(t)} · gap-down {t['trigger']} on the 5-min bar at {_clock(t['signal_bar'])} "
             f"(gap {t.get('gap_atr')} ATR, low {money(t.get('session_low'))}, {', '.join(conf)}; SPY above VWAP)",
             f"Shadow entry Limit {money(t['entry_ask'])} (ask) at {_clock(t['entry_at'])} · size {t.get('size')}",
             f"Target +100%: Limit {money(t['target_bid'])} or better (bid) · stop: 5-min close below "
             f"{money(t.get('session_low'))} · time stop 1:00 PM CT at the bid (Limit)",
             GATE_LINE, BACKTEST_LINE, WARNING_LINE]
    return "\n".join(lines)


def tally_text(tl: dict[str, Any]) -> str:
    avg = "—" if tl["avg_ret"] is None else f"{tl['avg_ret'] * 100:+.1f}%"
    return f"Shadow tally: {tl['trades']} trades, {tl['wins']}W/{tl['losses']}L, {avg} avg."


def build_result_text(t: dict[str, Any], tl: dict[str, Any]) -> str:
    if t["status"] == "no_exit_quote":
        return f"{_label(t)} {SHADOW_LABEL}: no exit quote, not counted. {tally_text(tl)}"
    why = {"target": "target +100% hit", "stop": "stop: 5-min close below the low", "time": "1:00 PM CT time stop"}.get(
        t.get("exit_reason"), t.get("exit_reason"))
    return (f"{_label(t)} {SHADOW_LABEL} result ({why}): Limit entry {money(t['entry_ask'])} (ask) → "
            f"Limit exit {money(t['exit_bid'])} (bid) = {t['ret'] * 100:+.1f}%. {tally_text(tl)}")


# ------------------------------------------------------------------ desk
class MwfReversalShadow:
    def __init__(self, *, market: Any | None = None, sender: Callable[[str], Any] | None = None,
                 path: Any | None = None) -> None:
        self.market = market if market is not None else TradierMarket()
        self.sender = sender if sender is not None else default_sender
        self.ledger = JsonLedger(path or resolve_path(LEDGER_ENV, "outputs/mwf_reversal_shadow.json"),
                                 {"trades": [], "orders_placed": 0})
        self._lock = threading.RLock()
        self.last_error: str | None = None
        self._prep: dict[str, dict[str, Any] | None] = {}
        self._prep_day: date | None = None
        self._last_fetch: dict[str, datetime] = {}
        self._bars: dict[str, list[dict[str, Any]]] = {}
        self.scans = 0

    def _prepare(self, ticker: str, today: date) -> dict[str, Any] | None:
        if self._prep_day != today:
            self._prep, self._prep_day = {}, today
        if ticker in self._prep:
            return self._prep[ticker]
        try:
            exps = [str(e) for e in self.market.expirations(ticker)]
            if today.isoformat() not in exps:
                self._prep[ticker] = None  # no same-day expiry today
                return None
            daily = self.market.daily(ticker, today - timedelta(days=45), today - timedelta(days=1))
            hist = self.market.bars5(ticker, today - timedelta(days=7), today - timedelta(days=1))
        except Exception as exc:  # noqa: BLE001
            self.last_error = type(exc).__name__
            return None
        info = {"atr": atr20(daily, today), "prev": prior_day(daily, today),
                "hist_closes": [b["c"] for b in hist if b["t"].date() < today][-120:]}
        if not info["atr"] or not info["prev"]:
            self._prep[ticker] = None
            return None
        self._prep[ticker] = info
        return info

    def _today_bars(self, ticker: str, now: datetime) -> list[dict[str, Any]] | None:
        last = self._last_fetch.get(ticker)
        if last is not None and now - last < BAR_REFRESH:
            return self._bars.get(ticker)
        today = now.date()
        try:
            bars = self.market.bars5(ticker, today, today)
        except Exception as exc:  # noqa: BLE001
            self.last_error = type(exc).__name__
            return None
        self._last_fetch[ticker] = now
        bars = [b for b in bars if b["t"].date() == today and b["t"].time() >= SESSION_OPEN and b["t"] + BAR <= now]
        self._bars[ticker] = bars
        return bars

    def _scan(self, now: datetime, data: dict[str, Any]) -> bool:
        today = now.date()
        changed = False
        spy = self._today_bars("SPY", now) or []
        spy_ok = spy_above_vwap(spy)
        for ticker in UNIVERSE:
            if any(t["ticker"] == ticker and t["date"] == today.isoformat() for t in data["trades"]):
                continue
            prep = self._prepare(ticker, today)
            if prep is None:
                continue
            bars = self._today_bars(ticker, now)
            if not bars:
                continue
            self.scans += 1
            sig = detect(bars, prep["hist_closes"], prep["atr"], prep["prev"], spy_ok, ticker)
            if sig:
                data["trades"].append(self._open(ticker, sig, prep["atr"], now))
                changed = True
        return changed

    def _open(self, ticker: str, sig: dict[str, Any], atr: float, now: datetime) -> dict[str, Any]:
        today = now.date()
        t: dict[str, Any] = {"id": f"{today.isoformat()}:{ticker}:MWF", "date": today.isoformat(), "ticker": ticker,
                             "side": "C", "atr": round(atr, 4), "detected_at": now.isoformat(), **sig,
                             "size": SIZE.get(today.weekday(), 0.5), "status": "signal",
                             "rule": "MWF gap-down reversal, 0DTE ATM call, +100% / stop below low / 1:00 PM CT"}
        try:
            atm, otm1 = pick_strikes(self.market.strikes(ticker, today.isoformat(), "C"), sig["ref_price"])
        except Exception as exc:  # noqa: BLE001
            self.last_error = type(exc).__name__
            atm = otm1 = None
        if atm is None:
            t["status"] = "no_contract"
            return t
        t.update(expiry=today.isoformat(), strike=atm, contract=occ(ticker, today.isoformat(), "C", atm), dte=0,
                 otm1_strike=otm1, otm1_contract=occ(ticker, today.isoformat(), "C", otm1) if otm1 else None)
        return t

    def tick(self, now: datetime | None = None) -> None:
        if is_off():
            return
        now = now_ct(lambda: now) if now else now_ct()
        today = now.date()
        with self._lock:
            data = self.ledger.load()
            changed = False
            if is_trading_day(today) and today.weekday() in SIZE and today.isoformat() >= START_DAY:
                in_scan = (datetime.combine(today, SIGNAL_START, CT) + BAR <= now
                           <= datetime.combine(today, SIGNAL_END, CT) + 3 * BAR)
                if in_scan:
                    changed |= self._scan(now, data)
            changed |= self._manage(now, data)
            if changed:
                data["orders_placed"] = 0
                self.ledger.save(data)

    def _manage(self, now: datetime, data: dict[str, Any]) -> bool:
        live = [t for t in data["trades"] if t["status"] in ("signal", "open")]
        if not live:
            return False
        try:
            book = self.market.quotes(sorted({t["contract"] for t in live}))
        except Exception as exc:  # noqa: BLE001
            self.last_error = type(exc).__name__
            book = {}
        changed = False
        for t in live:
            q = book.get(t["contract"].upper()) or {}
            bid, ask = _f(q.get("bid")), _f(q.get("ask"))
            if t["status"] == "signal":
                if now > datetime.fromisoformat(t["detected_at"]) + ENTRY_GIVE_UP:
                    t["status"] = "no_entry_quote"
                    changed = True
                    continue
                if not ask or ask <= 0 or bid is None or bid < 0:
                    continue
                t["entry_bid"], t["entry_ask"], t["entry_at"] = bid, ask, now.isoformat()
                t["target_bid"] = round(ask * (1 + TARGET) + 2 * COMMISSION, 2)
                t["time_stop"] = datetime.combine(date.fromisoformat(t["date"]), TIME_STOP, CT).isoformat()
                t["status"] = "open"
                t["alert"] = self._send(build_alert_text(t))
                changed = True
                continue
            due = datetime.fromisoformat(t["time_stop"])
            bars = self._today_bars(t["ticker"], now) if now.date().isoformat() == t["date"] else None
            stopped = bool(bars) and stop_hit(bars, t["signal_bar"], float(t["session_low"]))
            if bid is not None and bid >= 0:
                ret = (bid - t["entry_ask"] - 2 * COMMISSION) / t["entry_ask"]
                t["last_bid"], t["last_mark_at"] = bid, now.isoformat()
                t["max_ret"] = max(_f(t.get("max_ret")) or -1.0, ret)
                why = "target" if ret >= TARGET else "stop" if stopped else "time" if now >= due else None
                if why:
                    self._close(t, bid, now, why, data)
                    changed = True
                    continue
            if now > due + EXIT_GIVE_UP:
                t["status"] = "no_exit_quote"
                t["result_alert"] = self._send(build_result_text(t, tally(data["trades"])))
                changed = True
        return changed

    def _close(self, t: dict[str, Any], bid: float, now: datetime, why: str, data: dict[str, Any]) -> None:
        t["exit_bid"], t["exit_at"], t["exit_reason"] = bid, now.isoformat(), why
        t["ret"] = (bid - t["entry_ask"] - 2 * COMMISSION) / t["entry_ask"]
        t["pnl_per_1k"] = round(t["ret"] * 1000.0 * float(t.get("size") or 1.0), 2)
        t["status"] = "closed"
        t["result_alert"] = self._send(build_result_text(t, tally(data["trades"])))

    def _send(self, text: str) -> dict[str, Any]:
        assert "sure winner" not in text.lower()
        try:
            res = self.sender(text) or {}
            return {"ok": bool(res.get("ok")) if isinstance(res, dict) else False}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": type(exc).__name__}

    def status(self, today: date | None = None) -> dict[str, Any]:
        data = self.ledger.load()
        trades = data.get("trades") or []
        tl = tally(trades)
        d = today or now_ct().date()
        return {
            "ok": True, "shadow_only": True, "orders_enabled": False, "orders_placed": 0,
            "enabled": not is_off(), "kill_switch": KILL_ENV, "label": SHADOW_LABEL,
            "test": "30-trading-day shadow test (alerts only, no live orders)",
            "source": "Tradier read-only market data (5-min bars, daily history, expirations, chains, quotes). No Bullflow, no Polygon.",
            "rules": {
                "universe": list(UNIVERSE), "days": "Mon/Wed/Fri with a same-day listed expiry",
                "gap_down_atr": GAP_ATR, "extension_cap_atr": EXT_CAP_ATR,
                "trigger": "first VWAP reclaim or higher-low breakout", "signal_window_ct": "08:35-09:25 bar start",
                "spy_filter": "SPY 5m close above SPY VWAP", "confluence": "RSI(14,5m) <= 20 at the low OR prior-day-low sweep",
                "strike": "0DTE ATM call (first strike >= signal close); 1 OTM logged", "entry": "Tradier ask (Limit)",
                "target": "+100% at the bid", "stop": "5-min close below the session low", "time_stop_ct": "13:00",
                "size": "Mon/Wed 1.0, Fri 0.5", "commission_per_side": 0.65,
            },
            "backtest": BACKTEST_LINE, "warning": WARNING_LINE, "promotion_gate_text": GATE_LINE,
            "tally": tl, "gate": gate(tl, d),
            "open_positions": [t for t in trades if t.get("status") in ("signal", "open")][::-1],
            "closed": [t for t in trades if t.get("status") not in ("signal", "open")][-50:][::-1],
            "scans": self.scans, "last_error": self.last_error,
        }


# --------------------------------------------------------------- worker
TICK_SEC = 20
_LOCK = threading.Lock()
_STOP = threading.Event()
_DESK: MwfReversalShadow | None = None
_THREAD: threading.Thread | None = None


def _loop() -> None:
    while not _STOP.is_set():
        desk = _DESK
        if desk is not None:
            try:
                desk.tick()
            except Exception as exc:  # noqa: BLE001
                logger.warning("mwf reversal shadow tick failed: %s", type(exc).__name__)
        _STOP.wait(TICK_SEC)


def start_mwf_reversal_shadow() -> bool:
    global _DESK, _THREAD
    if env_flag("SIGNAL_DESK_OFFLINE") or is_off():
        return False
    with _LOCK:
        if _THREAD is not None:
            return False
        _DESK = MwfReversalShadow()
        _STOP.clear()
        _THREAD = threading.Thread(target=_loop, name="mwf-reversal-shadow", daemon=True)
        _THREAD.start()
    return True


def reset_for_tests() -> None:
    global _DESK, _THREAD
    _STOP.set()
    _DESK = _THREAD = None


def block() -> dict[str, Any]:
    try:
        if _DESK is not None:
            out = _DESK.status()
            out["running"] = True
        else:
            out = MwfReversalShadow(market=object(), sender=lambda _t: {"ok": False}).status()
            out["running"] = False
        return out
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "shadow_only": True, "orders_enabled": False, "orders_placed": 0,
                "enabled": not is_off(), "last_error": type(exc).__name__}
