"""MWF Intraday desk: pre-registered 0DTE / 1DTE rules (A–D Mon/Wed/Fri; Rule E also weekday ETFs).

Pre-registration: /workspace/mwf_reversal/intraday/PREREG.md (written 08:27 AM CT Dec 3 2026,
before any backtest). Backtest Sep 1 - Dec 2 2026 on MODELED option prices (no real put prints
were cached; Polygon is not pulled during market hours). All times CT, 5-minute RTH bars.

Rule A  Mon/Wed early-low CALL (TSLA AAPL MSFT AMZN SPY): first VWAP reclaim (signal bar 8:40-10:25)
        while the day low was set by 9:25, SPY above its VWAP. Stop: 5m close below that low.
Rule B  Friday early-high PUT (NVDA GOOGL META SPCX TSLA): first VWAP loss (8:45-10:25) while the
        day high was set by 9:25. Stop: 5m close above that high.
Rule C  11-12 continuation PUT (MU AMD TQQQ SPCX NVDA AVGO): down >= 1% from the open at 11:00 and
        below VWAP; first 11:05-11:55 close below the 11:00+ range low. Stop: close above the range high.
Rule D  Noon VWAP-rejection PUT (same names): 11:00-12:25 bar tags VWAP from below and closes under it
        after 3 closes below. Stop: close above that bar's high.
Rule E  V-Reversal early-flush CALL (SPY QQQ IWM every weekday; TQQQ and singles when a same-day or
        next listed expiry exists): running low by 9:25 CT, below the 8:30 opening-range low or >=0.25%
        under the 8:30 open and printed on the signal bar or the prior 3 bars; first 5-min VWAP reclaim
        8:40-10:25, SPY above its VWAP (except when the name is SPY). Stop: 5m close below that low.
        CHEAP call (mid in $0.30–$0.50 when available). Uses 0DTE when listed, else the nearest later
        expiry (typically 1DTE). Volume is logged, not a hard filter.
Universe expansion (PREREG_EXPANSION.md, Dec 3 2026): the SAME rules were tested on 13 added names (G1 PLTR COIN MSTR SMCI HOOD SHOP ARM SOFI,
G2 NFLX ORCL CRM UBER INTC) plus IWM/TQQQ/GLD/SLV: 17 names, 18 group tests, 79 name tests. None cleared the group bar (P1-P3 + clustered t >= 2.0 + breadth)
or the single-name bar (t >= 3.2). G1/G2 join A, D and E as ALERT-ONLY (already-failed rules). C (paper) is not widened.
B/G2 (NFLX ORCL CRM UBER INTC) is a forward shadow on Rule B, locked in PREREG_B_G2_FORWARD.md: alert-only, never paper; original B names keep
Webull PAPER. Promotion later needs >= 20 live Limit trades, day-clustered t >= 2.0, positive mean net of spread, both halves positive, AND Nikita's
explicit approval — meeting the bar does not auto-promote. Added names use 0DTE when listed, else the nearest later weekly. Stale-alert guard: a
signal whose 5-min bar closed more than one bar ago is recorded as ``stale_suppressed`` (no Telegram, no paper) so a restart/deploy never retro-posts old signals.
Exits: +100% at the bid, the stop, or the time stop (A/B/E 1:00 PM CT, C/D 2:00 PM CT). A–D are ATM
same-day expiry; E uses the CHEAP strike and 0DTE or the next listed expiry.

PASS (all of P1 both halves, P2 walk-forward, P3 full period, with and without Nov 25): B and C.
FAIL: A, D, and E (0DTE primary and the 1DTE nearest-weekly comparison both failed). Failing rules are ALERT-ONLY with a backtest warning line. Passing rules may place
Webull PAPER orders only: 1 contract, at most 2 per rule and 3 per desk per day, through the
isolated sandbox path (``desks.webull_desk``) on the desk's OWN account ``MWF_INTRADAY_ACCOUNT_ID``.
Without that id the paper trades stay on this desk's internal paper ledger (simulated fills).
Never Webull LIVE, never Sniper LIVE, never the shared main account, never SPX.

Data: read-only Tradier (bars, chains, quotes). No Bullflow, no Polygon.
Kill switches: ``MWF_INTRADAY_OFF=1`` (whole desk), ``MWF_INTRADAY_PAPER_OFF=1`` (paper orders only).
Ledger ``outputs/mwf_intraday.json``; paper book ``outputs/mwf_intraday_paper.json``.
Endpoint ``/api/mwf_intraday``. Telegram label "MWF Intraday (shadow)".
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
from odte_scanner.signals.em_bands import EM_TICKERS, EmBands, target_line
from odte_scanner.signals.morning_sweep_shadow import tally
from odte_scanner.signals.mwf_reversal_shadow import spy_above_vwap, vwap_series
from odte_scanner.signals.reversal_shadow import TradierMarket, occ

logger = logging.getLogger(__name__)

KILL_ENV = "MWF_INTRADAY_OFF"
PAPER_KILL_ENV = "MWF_INTRADAY_PAPER_OFF"
LEDGER_ENV = "MWF_INTRADAY_PATH"
PAPER_ENV = "MWF_INTRADAY_PAPER_PATH"
DESK = "mwf_intraday"
LABEL = "MWF Intraday (shadow)"
SUBSET = {"A": "V-Reversal", "B": "High-to-Low", "C": "High-to-Low", "D": "High-to-Low", "E": "V-Reversal"}
START_DAY = "2026-12-03"
TARGET = 1.0  # +100%
COMMISSION = 0.0065
BAR = timedelta(minutes=5)
SESSION_OPEN = time(8, 30)
BAR_REFRESH = timedelta(seconds=60)
ENTRY_GIVE_UP = timedelta(minutes=10)
EXIT_GIVE_UP = timedelta(minutes=30)
PAPER_PER_RULE = 2
PAPER_PER_DAY = 3
PAPER_QTY = 1
STALE_AFTER = BAR  # a signal bar that closed more than one bar ago is stale (restart / deploy / outage)
EXP_G1 = ("PLTR", "COIN", "MSTR", "SMCI", "HOOD", "SHOP", "ARM", "SOFI")
EXP_G2 = ("NFLX", "ORCL", "CRM", "UBER", "INTC")
EXPANSION = EXP_G1 + EXP_G2
FORWARD_B = EXP_G2  # Rule B forward shadow; never paper. Promotion locked in PREREG_B_G2_FORWARD.md
FORWARD_SUBSET = "High-to-Low · Forward test (alert-only)"
FORWARD_B_BACKTEST = (
    "Forward test (MODELED, did not pass the expansion bar): B/G2 +25.7%/trade on 41 trades ex-Nov 25, "
    "53.7% win, day-clustered t 1.66 (bar was 2.0). H1 +4.5% on 21, H2 +47.8% on 20, walk-forward +47.3% on 28. "
    "Alert only, no order is placed. Promotion later needs >= 20 live Limit trades, t >= 2.0, positive mean net of "
    "spread, both halves positive, and Nikita's explicit approval."
)
MAX_LATER_DAYS = 5  # added names with no same-day expiry use the nearest later listed expiry within this many days
EXPANSION_NOTE = {
    "A": "Added name (Dec 3 expansion test, MODELED): group G1 -12.2%/trade on 84, G2 -10.7% on 55 ex-Nov 25; FAILED. Alert only.",
    "B": FORWARD_B_BACKTEST,
    "D": "Added name (Dec 3 expansion test, MODELED): group G1 -12.2%/trade on 40, G2 -20.5% on 28 ex-Nov 25; FAILED. Alert only.",
    "E": "Added name (Dec 3 expansion test, MODELED): group G1 -19.8%/trade on 102, G2 -22.5% on 70 ex-Nov 25; FAILED. Alert only.",
}

RULES: dict[str, dict[str, Any]] = {
    "A": {"name": "Mon/Wed early-low call", "days": (0, 2), "right": "C",
          "tickers": ("TSLA", "AAPL", "MSFT", "AMZN", "SPY") + EXPANSION, "scan": (time(8, 40), time(10, 25)),
          "base_tickers": ("TSLA", "AAPL", "MSFT", "AMZN", "SPY"),
          "time_stop": time(13, 0), "passed": False,
          "backtest": "Backtest Sep 1-Dec 2 2026 (MODELED): 65 trades, 38% win, -1.1%/trade; ex-Nov 25 60 trades -3.8% "
                      "(Sep-Oct +5.4%, Oct-Dec -11.3%), walk-forward +8.3% on 39. FAILED split-half."},
    "B": {"name": "Friday early-high put", "days": (4,), "right": "P",
          "tickers": ("NVDA", "GOOGL", "META", "SPCX", "TSLA") + FORWARD_B, "scan": (time(8, 45), time(10, 25)),
          "base_tickers": ("NVDA", "GOOGL", "META", "SPCX", "TSLA"),
          "forward_tickers": FORWARD_B,
          "time_stop": time(13, 0), "passed": True,
          "backtest": "Backtest Sep 1-Dec 2 2026 (MODELED): 40 trades on 12 Fridays, 53% win, +17.3%/trade "
                      "(Sep-Oct +14.4%, Oct-Dec +22.6%), walk-forward +23.2% on 26, no Nov 25 trade. PASSED (modeled only)."},
    "C": {"name": "11-12 CT continuation put", "days": (0, 2, 4), "right": "P",
          "tickers": ("MU", "AMD", "TQQQ", "SPCX", "NVDA", "AVGO"), "scan": (time(11, 5), time(11, 55)),
          "base_tickers": ("MU", "AMD", "TQQQ", "SPCX", "NVDA", "AVGO"),
          "time_stop": time(14, 0), "passed": True,
          "backtest": "Backtest Sep 1-Dec 2 2026 (MODELED): 28 trades on 16 days, 50% win, +18.7%/trade "
                      "(Sep-Oct +20.8%, Oct-Dec +16.6%), walk-forward +41.7% on 20, no Nov 25 trade. PASSED (modeled only; "
                      "gains concentrated on 3 days, day-clustered t 0.1)."},
    "D": {"name": "Noon VWAP-rejection put", "days": (0, 2, 4), "right": "P",
          "tickers": ("MU", "AMD", "TQQQ", "SPCX", "NVDA", "AVGO") + EXPANSION, "scan": (time(11, 0), time(12, 25)),
          "base_tickers": ("MU", "AMD", "TQQQ", "SPCX", "NVDA", "AVGO"),
          "time_stop": time(14, 0), "passed": False,
          "backtest": "Backtest Sep 1-Dec 2 2026 (MODELED): 33 trades, 18% win, -19.5%/trade "
                      "(Sep-Oct -24.8%, Oct-Dec -9.0%), walk-forward -14.2%. FAILED."},
    "E": {"name": "V-Reversal early-flush call", "days": (0, 1, 2, 3, 4), "right": "C",
          "tickers": ("SPY", "QQQ", "IWM", "TQQQ", "TSLA", "AAPL", "MSFT", "AMZN", "NVDA",
                      "META", "AVGO", "GOOGL", "AMD", "MU", "SPCX", "SMH", "XLF") + EXPANSION,
          "base_tickers": ("SPY", "QQQ", "IWM", "TQQQ", "TSLA", "AAPL", "MSFT", "AMZN", "NVDA",
                           "META", "AVGO", "GOOGL", "AMD", "MU", "SPCX", "SMH", "XLF"),
          "scan": (time(8, 40), time(10, 25)),
          "time_stop": time(13, 0), "passed": False,
          "backtest": "Backtest Sep 1-Dec 2 2026 (MODELED). 0DTE PRIMARY CHEAP TP 2x 13:00 CT: 176 trades, "
                      "38.6% win, -11.8%/trade; ex-Nov 25 162 trades -15.8% (H1 -15.7, H2 -15.8), walk-forward "
                      "-13.0%. 1DTE nearest-weekly comparison (same days): 176 trades, 28.4% win, -10.7%/trade; "
                      "ex-Nov 25 162 trades -15.8% (H1 -10.8, H2 -19.5), walk-forward -10.6%. Both FAILED all of "
                      "P1-P3 (ATM also failed). Alert only."},
}
UNIVERSE = tuple(sorted({t for r in RULES.values() for t in r["tickers"]} | {"SPY"}))
FAIL_LINE = "⚠️ This rule FAILED its pre-registered backtest. Alert only, not a trade signal; no order is placed."
PASS_LINE = "Passed its pre-registered backtest on MODELED prices only. Webull PAPER only (1 contract), never live money."
FORWARD_LINE = ("⚠️ Forward shadow test. Alert only, not a trade signal; no order is placed. "
                "Promotion needs a later pass of PREREG_B_G2_FORWARD.md and Nikita's explicit approval.")


def is_off() -> bool:
    return env_flag(KILL_ENV)


def paper_off() -> bool:
    if env_flag(PAPER_KILL_ENV):
        return True
    # Dec 11 demotion: alerts-only desks send the alert and place no paper order.
    from odte_scanner.trading.alerts_only import config_alerts_only

    return config_alerts_only(DESK)


def _f(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def is_added(rule: str, ticker: str) -> bool:
    r = RULES[rule]
    return ticker in r["tickers"] and ticker not in r.get("base_tickers", r["tickers"])


def is_forward(rule: str, ticker: str) -> bool:
    return rule == "B" and ticker in FORWARD_B


def subset_label(rule: str, ticker: str | None = None) -> str:
    if ticker and is_forward(rule, ticker):
        return FORWARD_SUBSET
    return SUBSET[rule]


def _hm(b: dict[str, Any]) -> str:
    return b["t"].astimezone(CT).strftime("%H:%M")


# ------------------------------------------------------------------ pure rules (match intraday/bt.py)
def detect_a(bars: list[dict[str, Any]], spy_ok: dict[str, bool], ticker: str) -> dict[str, Any] | None:
    lo, iL = math.inf, -1
    vw = vwap_series(bars)
    for i, b in enumerate(bars):
        if b["l"] < lo:
            lo, iL = b["l"], i
        tm = _hm(b)
        if tm < "08:40":
            continue
        if tm > "10:25":
            return None
        if b["c"] > vw[i] and bars[i - 1]["c"] <= vw[i - 1]:
            if _hm(bars[iL]) <= "09:25" and (ticker == "SPY" or spy_ok.get(tm, False)):
                return {"signal_bar": b["t"].isoformat(), "ref_price": b["c"], "level": lo, "stop_dir": "below",
                        "why": f"first VWAP reclaim, day low {money(lo)} set at {_hm(bars[iL])} CT, SPY above VWAP"}
            return None  # only the day's first reclaim counts
    return None


def detect_b(bars: list[dict[str, Any]]) -> dict[str, Any] | None:
    hi, iH, above = -math.inf, -1, False
    vw = vwap_series(bars)
    for i, b in enumerate(bars):
        if b["h"] > hi:
            hi, iH = b["h"], i
        if i > 0 and bars[i - 1]["c"] >= vw[i - 1]:
            above = True
        tm = _hm(b)
        if tm < "08:45":
            continue
        if tm > "10:25":
            return None
        if above and b["c"] < vw[i] and bars[i - 1]["c"] >= vw[i - 1]:
            if _hm(bars[iH]) <= "09:25":
                return {"signal_bar": b["t"].isoformat(), "ref_price": b["c"], "level": hi, "stop_dir": "above",
                        "why": f"first VWAP loss, day high {money(hi)} set at {_hm(bars[iH])} CT"}
            return None
    return None


def detect_c(bars: list[dict[str, Any]], day_open: float) -> dict[str, Any] | None:
    vw = vwap_series(bars)
    j = next((i for i, b in enumerate(bars) if _hm(b) == "11:00"), None)
    if j is None or j < 1:
        return None
    if not (bars[j]["o"] <= day_open * 0.99 and bars[j]["o"] < vw[j - 1]):
        return None
    for i in range(j + 1, len(bars)):
        tm = _hm(bars[i])
        if tm > "11:55":
            return None
        rng_lo = min(b["l"] for b in bars[j:i])
        if bars[i]["c"] < rng_lo:
            hi = max(b["h"] for b in bars[j:i + 1])
            down = (bars[j]["o"] / day_open - 1) * 100
            return {"signal_bar": bars[i]["t"].isoformat(), "ref_price": bars[i]["c"], "level": hi, "stop_dir": "above",
                    "why": f"{down:.1f}% from the open at 11:00 and below VWAP; broke the 11:00 range low {money(rng_lo)}"}
    return None


def detect_d(bars: list[dict[str, Any]]) -> dict[str, Any] | None:
    vw = vwap_series(bars)
    for i in range(3, len(bars)):
        tm = _hm(bars[i])
        if tm < "11:00":
            continue
        if tm > "12:25":
            return None
        b = bars[i]
        if b["h"] >= vw[i] and b["c"] < vw[i] and all(bars[i - k]["c"] < vw[i - k] for k in (1, 2, 3)):
            return {"signal_bar": b["t"].isoformat(), "ref_price": b["c"], "level": b["h"], "stop_dir": "above",
                    "why": f"noon VWAP retest rejected (VWAP {money(vw[i])})"}
    return None



def detect_e(bars: list[dict[str, Any]], spy_ok: dict[str, bool], ticker: str) -> dict[str, Any] | None:
    """First 5-min VWAP reclaim after an early flush (Rule E). First reclaim only."""
    j0 = next((i for i, b in enumerate(bars) if _hm(b) == "08:30"), None)
    if j0 is None:
        return None
    or_lo, day_open = bars[j0]["l"], bars[j0]["o"]
    lo, iL = math.inf, -1
    vw = vwap_series(bars)
    for i, b in enumerate(bars):
        if b["l"] < lo:
            lo, iL = b["l"], i
        tm = _hm(b)
        if tm < "08:40":
            continue
        if tm > "10:25":
            return None
        if i < 1:
            continue
        if b["c"] > vw[i] and bars[i - 1]["c"] <= vw[i - 1]:
            flush = (lo < or_lo - 1e-9) or (lo <= day_open * 0.9975)
            close_to = (i - iL) <= 3
            spy = True if ticker == "SPY" else bool(spy_ok.get(tm, False))
            if _hm(bars[iL]) <= "09:25" and flush and close_to and spy:
                return {"signal_bar": b["t"].isoformat(), "ref_price": b["c"], "level": lo, "stop_dir": "below",
                        "why": (f"V-Reversal: first VWAP reclaim after early flush, running low {money(lo)} "
                                f"set at {_hm(bars[iL])} CT, SPY above VWAP")}
            return None  # only the day's first reclaim counts
    return None


def pick_strike(strikes: list[float], ref: float, right: str) -> float | None:
    ks = sorted(float(k) for k in strikes)
    if right == "C":
        up = [k for k in ks if k >= ref - 1e-9]
        return up[0] if up else None
    dn = [k for k in ks if k <= ref + 1e-9]
    return dn[-1] if dn else None


def pick_cheap_strike(strikes: list[float], mids: dict[float, float], ref: float) -> float | None:
    """Highest strike whose modeled/live mid is in [$0.30, $0.50]; else nearest mid below $0.50; else None."""
    atm = pick_strike(strikes, ref, "C")
    if atm is None:
        return None
    ks = sorted(float(k) for k in strikes if k >= atm - 1e-9)
    inband = [k for k in ks if 0.30 <= float(mids.get(k) or mids.get(float(k)) or -1) <= 0.50]
    if inband:
        return max(inband)
    below = [(k, float(mids[k])) for k in ks if k in mids and 0 < mids[k] < 0.50]
    if not below:
        below = [(k, float(mids[float(k)])) for k in ks if float(k) in mids and 0 < mids[float(k)] < 0.50]
    if below:
        return max(below, key=lambda z: z[1])[0]
    return None


def stop_hit(bars: list[dict[str, Any]], after_iso: str, level: float, direction: str) -> bool:
    after = datetime.fromisoformat(after_iso)
    if direction == "below":
        return any(b["t"] > after and b["c"] < level for b in bars)
    return any(b["t"] > after and b["c"] > level for b in bars)


# ------------------------------------------------------------------ copy
def _label(t: dict[str, Any]) -> str:
    exp = t.get("expiry") or ""
    md = f"{exp[5:7]}/{exp[8:10]}" if len(exp) == 10 else exp
    k = t.get("strike")
    dte = t.get("dte")
    tag = "0DTE" if dte in (None, 0) else ("1DTE" if dte == 1 else f"{dte}DTE")
    return f"{t['ticker']} {md} ${'' if k is None else f'{k:g}'}{t.get('right', 'C')} {tag}"


def _clock(iso: str | None) -> str:
    if not iso:
        return "—"
    return datetime.fromisoformat(iso).astimezone(CT).strftime("%a %-I:%M %p CT")


def build_alert_text(t: dict[str, Any]) -> str:
    r = RULES[t["rule"]]
    stop_word = "below" if t["stop_dir"] == "below" else "above"
    ts = r["time_stop"].strftime("%-I:%M %p")
    mode = t.get("paper_mode")
    subset = subset_label(t["rule"], t["ticker"])
    head = f"📈 {LABEL} · {subset} · Rule {t['rule']} {r['name']}" + (" — PAPER order" if mode else " — alert only, no order placed")
    forward = is_forward(t["rule"], t["ticker"])
    backtest = EXPANSION_NOTE.get(t["rule"], r["backtest"]) if (forward or is_added(t["rule"], t["ticker"])) else r["backtest"]
    footer = FORWARD_LINE if forward else (PASS_LINE if r["passed"] else FAIL_LINE)
    lines = [head,
             f"{_label(t)} · {t['why']} (5-min bar {_clock(t['signal_bar'])})",
             f"Entry Limit {money(t['entry_ask'])} (ask) at {_clock(t['entry_at'])}",
             f"Target +100%: Limit {money(t['target_bid'])} or better (bid) · stop: 5-min close {stop_word} "
             f"{money(t['level'])} · time stop {ts} CT at the bid (Limit)",
             backtest, footer]
    band = target_line(t.get("em_bands"), t.get("right", "C"))
    if band:
        lines.insert(4, band)
    if mode:
        lines.insert(3, f"Webull PAPER x{PAPER_QTY} ({mode}) · no live money")
    return "\n".join(lines)


def build_result_text(t: dict[str, Any], tl: dict[str, Any]) -> str:
    avg = "—" if tl["avg_ret"] is None else f"{tl['avg_ret'] * 100:+.1f}%"
    tail = f"Rule {t['rule']} tally: {tl['trades']} trades, {tl['wins']}W/{tl['losses']}L, {avg} avg."
    if t["status"] == "no_exit_quote":
        return f"{_label(t)} {LABEL} {subset_label(t['rule'], t['ticker'])}: no exit quote, not counted. {tail}"
    why = {"target": "target +100% hit", "stop": "stop hit", "time": "time stop"}.get(t.get("exit_reason"), t.get("exit_reason"))
    return (f"{_label(t)} {LABEL} {subset_label(t['rule'], t['ticker'])} Rule {t['rule']} result ({why}): Limit entry {money(t['entry_ask'])} (ask) → "
            f"Limit exit {money(t['exit_bid'])} (bid) = {t['ret'] * 100:+.1f}%. {tail}")


# ------------------------------------------------------------------ paper orders (passing rules only)
class PaperRouter:
    """Webull PAPER for passing rules. Sandbox path on the desk's own account, else an internal paper ledger."""

    def __init__(self, path: Any | None = None, broker: Any | None = None, environ: dict[str, str] | None = None) -> None:
        self.book = JsonLedger(path or resolve_path(PAPER_ENV, "outputs/mwf_intraday_paper.json"),
                               {"cash": 0.0, "trades": [], "alerts": []})
        self._broker = broker
        self._environ = environ

    def _live_trading(self) -> dict[str, Any]:
        try:
            from odte_scanner.config import load_config

            return dict((load_config(None) or {}).get("live_trading") or {})
        except Exception:  # noqa: BLE001
            return {}

    def broker(self) -> tuple[Any | None, str]:
        if self._broker is not None:
            return self._broker, "webull_sandbox"
        from odte_scanner.desks import webull_desk
        from odte_scanner.desks.routing import resolve_route

        lt = self._live_trading()
        route = resolve_route(DESK, live_trading=lt, environ=self._environ)
        if route.get("mode") != "sandbox":
            return None, "internal_paper"
        b = webull_desk.desk_broker(DESK, route, live_trading=lt)
        return (b, "webull_sandbox") if b is not None else (None, "internal_paper")

    def spec(self, send: Callable[[str], Any]) -> dict[str, Any]:
        def alert(side: str, trade: dict[str, Any], text: str, kind: str) -> dict[str, Any]:
            return {"side": side, "id": trade.get("id"), "text": text, "kind": kind}

        return {"desk": DESK, "instrument": "OPTION", "qty_key": "contracts", "mult": 100, "slippage": 0.10,
                "step_sec": 15, "entry_chase_sec": 90, "alert": alert,
                "head": lambda t: f"📈 {LABEL} {subset_label(t.get('rule'), t.get('ticker'))} Rule {t.get('rule')}",
                "text": lambda t: _label(t)}

    def can_open(self, rule: str, today: str) -> bool:
        trades = [t for t in self.book.load().get("trades") or [] if t.get("date") == today]
        return len(trades) < PAPER_PER_DAY and sum(1 for t in trades if t.get("rule") == rule) < PAPER_PER_RULE

    def open(self, t: dict[str, Any], bid: float, ask: float, now: datetime, send: Callable[[str], Any]) -> str | None:
        if paper_off() or not RULES[t["rule"]]["passed"] or is_added(t["rule"], t["ticker"]):
            return None
        if t["ticker"] == "SPX" or not self.can_open(t["rule"], t["date"]):
            return None
        broker, mode = self.broker()
        book = self.book.load()
        row = {"id": f"mwi:{t['id']}", "shadow_id": t["id"], "date": t["date"], "rule": t["rule"], "ticker": t["ticker"],
               "symbol": t["ticker"], "right": t["right"], "contract": t["contract"], "expiry": t["expiry"],
               "strike": t["strike"], "contracts": PAPER_QTY, "source": f"{LABEL} {subset_label(t['rule'], t['ticker'])} Rule {t['rule']}", "mode": mode}
        if broker is None:
            row.update(status="open", route="internal", entry=ask, entry_at=now.isoformat(), cost=ask * 100 * PAPER_QTY)
            book.setdefault("trades", []).append(row)
            self.book.save(book)
            return mode
        from odte_scanner.desks import webull_desk

        alert = webull_desk.open_entry(book, broker, self.spec(send), row, bid=bid, ask=ask, now=now)
        self.book.save(book)
        if alert:
            send(alert["text"])
        return mode

    def close(self, shadow: dict[str, Any], bid: float | None, ask: float | None, now: datetime,
              send: Callable[[str], Any]) -> None:
        book = self.book.load()
        row = next((r for r in book.get("trades") or [] if r.get("shadow_id") == shadow["id"]), None)
        if row is None or row.get("status") not in ("open", "pending"):
            return
        reason = {"target": "take_profit", "stop": "stop", "time": "time_stop"}.get(shadow.get("exit_reason"), "exit")
        if row.get("route") == "internal":
            px = bid if bid is not None else 0.0
            row.update(status="closed", exit=px, exit_at=now.isoformat(), exit_reason=reason,
                       pnl=round((px - float(row["entry"])) * 100 * PAPER_QTY, 2))
            self.book.save(book)
            return
        broker, _mode = self.broker()
        if broker is None:
            return
        from odte_scanner.desks import webull_desk

        alert = webull_desk.open_exit(book, broker, self.spec(send), row, reason, bid=bid, ask=ask, now=now)
        self.book.save(book)
        if alert:
            send(alert["text"])

    def advance(self, quote_fn: Callable[[dict[str, Any]], dict[str, Any]], now: datetime,
                send: Callable[[str], Any]) -> None:
        book = self.book.load()
        from odte_scanner.desks import webull_desk

        if not any(r.get("status") in webull_desk.WORKING for r in book.get("trades") or []):
            return
        broker, _mode = self.broker()
        if broker is None:
            return
        for a in webull_desk.advance(book, broker, self.spec(send), quote_fn=quote_fn, now=now):
            send(a["text"])
        self.book.save(book)

    def summary(self) -> dict[str, Any]:
        trades = self.book.load().get("trades") or []
        closed = [t for t in trades if t.get("status") == "closed" and t.get("pnl") is not None]
        return {"trades": len(trades), "open": sum(1 for t in trades if t.get("status") in ("open", "pending", "closing")),
                "closed": len(closed), "pnl": round(sum(float(t["pnl"]) for t in closed), 2), "recent": trades[-10:][::-1]}


# ------------------------------------------------------------------ desk
class MwfIntraday:
    def __init__(self, *, market: Any | None = None, sender: Callable[[str], Any] | None = None,
                 path: Any | None = None, paper: PaperRouter | None = None, bands: EmBands | None = None) -> None:
        self.market = market if market is not None else TradierMarket()
        # Display-only expected-move levels (SPY/QQQ/SPX). Never used for entries, exits or muting.
        if bands is None:
            bands = EmBands() if isinstance(self.market, TradierMarket) else EmBands(fetch=lambda _s: {})
        self.bands = bands
        self.sender = sender if sender is not None else default_sender
        self.ledger = JsonLedger(path or resolve_path(LEDGER_ENV, "outputs/mwf_intraday.json"),
                                 {"trades": [], "orders_placed": 0})
        self.paper = paper if paper is not None else PaperRouter()
        self._lock = threading.RLock()
        self.last_error: str | None = None
        self._exp: dict[str, bool] = {}
        self._exp_day: date | None = None
        self._last_fetch: dict[str, datetime] = {}
        self._bars: dict[str, list[dict[str, Any]]] = {}
        self.scans = 0

    def _expirations(self, ticker: str, today: date) -> list[str]:
        if self._exp_day != today:
            self._exp, self._exp_day = {}, today
        if ticker not in self._exp:
            try:
                self._exp[ticker] = sorted({str(e)[:10] for e in self.market.expirations(ticker)})
            except Exception as exc:  # noqa: BLE001
                self.last_error = type(exc).__name__
                self._exp[ticker] = []
        return list(self._exp[ticker])

    def _has_0dte(self, ticker: str, today: date) -> bool:
        return today.isoformat() in self._expirations(ticker, today)

    def _pick_expiry(self, ticker: str, today: date, rk: str) -> tuple[date, int] | None:
        """A–D require same-day expiry. Rule E uses 0DTE when listed, else the next listed expiry."""
        today_s = today.isoformat()
        exps = self._expirations(ticker, today)
        if rk != "E" and not is_added(rk, ticker):
            return (today, 0) if today_s in exps else None
        if today_s in exps:
            return today, 0
        later = [e for e in exps if e > today_s]
        if not later:
            return None
        exp = date.fromisoformat(later[0])
        if rk != "E" and (exp - today).days > MAX_LATER_DAYS:
            return None
        return exp, (exp - today).days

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
        spy_ok: dict[str, bool] | None = None
        for rk, r in RULES.items():
            if today.weekday() not in r["days"]:
                continue
            start, end = r["scan"]
            if not (datetime.combine(today, start, CT) + BAR <= now <= datetime.combine(today, end, CT) + 3 * BAR):
                continue
            for ticker in r["tickers"]:
                tid = f"{today.isoformat()}:{ticker}:{rk}"
                if any(t["id"] == tid for t in data["trades"]):
                    continue
                expiry = self._pick_expiry(ticker, today, rk)
                if expiry is None:
                    continue
                bars = self._today_bars(ticker, now)
                if not bars or len(bars) < 2:
                    continue
                self.scans += 1
                if rk in ("A", "E"):
                    if spy_ok is None:
                        spy_ok = spy_above_vwap(self._today_bars("SPY", now) or [])
                    sig = detect_e(bars, spy_ok, ticker) if rk == "E" else detect_a(bars, spy_ok, ticker)
                elif rk == "B":
                    sig = detect_b(bars)
                elif rk == "C":
                    sig = detect_c(bars, bars[0]["o"])
                else:
                    sig = detect_d(bars)
                if sig:
                    if now - (datetime.fromisoformat(sig["signal_bar"]) + BAR) > STALE_AFTER:
                        data["trades"].append(self._stale(tid, rk, ticker, sig, now))
                    else:
                        data["trades"].append(self._open(tid, rk, ticker, sig, now, expiry))
                    changed = True
        return changed

    def _stale(self, tid: str, rk: str, ticker: str, sig: dict[str, Any], now: datetime) -> dict[str, Any]:
        """Signal found late (restart, deploy or outage). Recorded for the book, never alerted or ordered."""
        lag = (now - (datetime.fromisoformat(sig["signal_bar"]) + BAR)).total_seconds()
        return {"id": tid, "rule": rk, "date": now.date().isoformat(), "ticker": ticker, "right": RULES[rk]["right"],
                "detected_at": now.isoformat(), "signal_bar": sig["signal_bar"], "why": sig["why"],
                "status": "stale_suppressed", "stale_lag_sec": round(lag), "passed_backtest": RULES[rk]["passed"],
                "forward_test": is_forward(rk, ticker)}

    def _call_mids(self, ticker: str, exp: date, strikes: list[float]) -> dict[float, float]:
        occs = [occ(ticker, exp.isoformat() if hasattr(exp, "isoformat") else exp, "C", k) for k in strikes]
        try:
            book = self.market.quotes(occs)
        except Exception as exc:  # noqa: BLE001
            self.last_error = type(exc).__name__
            return {}
        out: dict[float, float] = {}
        for k, c in zip(strikes, occs):
            q = (book or {}).get(str(c).upper()) or (book or {}).get(c) or {}
            bid, ask = _f(q.get("bid")), _f(q.get("ask"))
            if bid is not None and ask is not None and ask >= 0:
                out[float(k)] = (bid + ask) / 2.0
            elif ask is not None and ask > 0:
                out[float(k)] = ask
        return out

    def _open(self, tid: str, rk: str, ticker: str, sig: dict[str, Any], now: datetime,
              expiry: tuple[date, int]) -> dict[str, Any]:
        today = now.date().isoformat()
        right = RULES[rk]["right"]
        exp, dte = expiry
        t: dict[str, Any] = {"id": tid, "rule": rk, "date": today, "ticker": ticker, "right": right,
                             "detected_at": now.isoformat(), **sig, "status": "signal",
                             "passed_backtest": RULES[rk]["passed"], "forward_test": is_forward(rk, ticker)}
        if ticker in EM_TICKERS:
            try:
                b = self.bands.for_ticker(ticker, now)
            except Exception as exc:  # noqa: BLE001  display only; never blocks a signal
                self.last_error = type(exc).__name__
                b = None
            if b:
                t["em_bands"] = b
        try:
            ks = self.market.strikes(ticker, exp, right)
        except Exception as exc:  # noqa: BLE001
            self.last_error = type(exc).__name__
            ks = []
        ref = sig["ref_price"]
        k = pick_strike(ks, ref, right)
        if rk == "E" and k is not None and ks:
            atm = k
            otm = sorted(x for x in ks if x >= atm - 1e-9)[:21]
            mids = self._call_mids(ticker, exp, otm)
            cheap = pick_cheap_strike(otm, mids, ref)
            if cheap is None:
                up = [x for x in otm if x > atm + 1e-9]
                k = up[0] if up else atm
            else:
                k = cheap
        if k is None:
            t["status"] = "no_contract"
            return t
        t.update(expiry=exp.isoformat(), strike=k, contract=occ(ticker, exp.isoformat(), right, k), dte=int(dte))
        return t

    def tick(self, now: datetime | None = None) -> None:
        if is_off():
            return
        now = now_ct(lambda: now) if now else now_ct()
        today = now.date()
        with self._lock:
            data = self.ledger.load()
            changed = False
            # A–D still filter on each rule's days; Rule E scans weekday daily-expiry ETFs and 1DTE names.
            if is_trading_day(today) and today.weekday() < 5 and today.isoformat() >= START_DAY:
                changed |= self._scan(now, data)
            changed |= self._manage(now, data)
            if changed:
                data["orders_placed"] = sum(1 for t in data["trades"] if t.get("paper_mode") == "webull_sandbox")
                self.ledger.save(data)
            try:
                self.paper.advance(self._quote_for, now, self._send)
            except Exception as exc:  # noqa: BLE001
                self.last_error = type(exc).__name__

    def _quote_for(self, row: dict[str, Any]) -> dict[str, Any]:
        try:
            return self.market.quotes([row["contract"]]).get(str(row["contract"]).upper()) or {}
        except Exception:  # noqa: BLE001
            return {}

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
                t["time_stop"] = datetime.combine(date.fromisoformat(t["date"]), RULES[t["rule"]]["time_stop"], CT).isoformat()
                t["status"] = "open"
                try:
                    t["paper_mode"] = self.paper.open(t, bid, ask, now, self._send)
                except Exception as exc:  # noqa: BLE001
                    t["paper_mode"] = None
                    t["paper_error"] = type(exc).__name__
                t["alert"] = self._send(build_alert_text(t))
                changed = True
                continue
            due = datetime.fromisoformat(t["time_stop"])
            bars = self._today_bars(t["ticker"], now) if now.date().isoformat() == t["date"] else None
            stopped = bool(bars) and stop_hit(bars, t["signal_bar"], float(t["level"]), t["stop_dir"])
            if bid is not None and bid >= 0:
                ret = (bid - t["entry_ask"] - 2 * COMMISSION) / t["entry_ask"]
                t["last_bid"], t["last_mark_at"] = bid, now.isoformat()
                t["max_ret"] = max(_f(t.get("max_ret")) or -1.0, ret)
                why = "target" if ret >= TARGET else "stop" if stopped else "time" if now >= due else None
                if why:
                    self._close(t, bid, ask, now, why, data)
                    changed = True
                    continue
            if now > due + EXIT_GIVE_UP:
                t["status"] = "no_exit_quote"
                t["result_alert"] = self._send(build_result_text(t, self._rule_tally(data, t["rule"])))
                changed = True
        return changed

    def _rule_tally(self, data: dict[str, Any], rk: str) -> dict[str, Any]:
        return tally([x for x in data["trades"] if x.get("rule") == rk])

    def _close(self, t: dict[str, Any], bid: float, ask: float | None, now: datetime, why: str, data: dict[str, Any]) -> None:
        t["exit_bid"], t["exit_at"], t["exit_reason"] = bid, now.isoformat(), why
        t["ret"] = (bid - t["entry_ask"] - 2 * COMMISSION) / t["entry_ask"]
        t["status"] = "closed"
        if t.get("paper_mode"):
            try:
                self.paper.close(t, bid, ask, now, self._send)
            except Exception as exc:  # noqa: BLE001
                t["paper_error"] = type(exc).__name__
        t["result_alert"] = self._send(build_result_text(t, self._rule_tally(data, t["rule"])))

    def _send(self, text: str) -> dict[str, Any]:
        assert "sure winner" not in text.lower()
        try:
            res = self.sender(text) or {}
            return {"ok": bool(res.get("ok")) if isinstance(res, dict) else False}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": type(exc).__name__}

    def _bands_snapshot(self) -> dict[str, Any]:
        try:
            return self.bands.levels(now_ct())
        except Exception:  # noqa: BLE001
            return {}

    def status(self) -> dict[str, Any]:
        data = self.ledger.load()
        trades = data.get("trades") or []
        try:
            paper = self.paper.summary()
            mode = self.paper.broker()[1]
        except Exception as exc:  # noqa: BLE001
            paper, mode = {"error": type(exc).__name__}, "unknown"
        last4 = None
        try:
            from odte_scanner.desks.routing import dedicated_account_id

            aid = dedicated_account_id(DESK, self.paper._environ)
            if len(aid) >= 4:
                last4 = aid[-4:]
        except Exception:  # noqa: BLE001
            last4 = None
        return {
            "ok": True, "label": LABEL, "enabled": not is_off(), "kill_switch": KILL_ENV,
            "paper_kill_switch": PAPER_KILL_ENV, "paper_enabled": not paper_off(), "paper_route": mode,
            "paper_account_env": "MWF_INTRADAY_ACCOUNT_ID", "paper_account_last4": last4,
            "live_orders": False, "orders_enabled": not paper_off(),
            "orders_placed": data.get("orders_placed", 0),
            "caps": {"contracts": PAPER_QTY, "per_rule_per_day": PAPER_PER_RULE, "per_day": PAPER_PER_DAY},
            "source": "Tradier read-only market data. No Bullflow, no Polygon.",
            "rules": {k: {"name": r["name"], "days": [("Mon", "Tue", "Wed", "Thu", "Fri")[d] for d in r["days"]],
                          "tickers": list(r["tickers"]), "right": r["right"],
                          "scan_ct": f"{r['scan'][0]:%H:%M}-{r['scan'][1]:%H:%M}",
                          "time_stop_ct": f"{r['time_stop']:%H:%M}", "passed_backtest": r["passed"],
                          "subset": SUBSET[k],
                          "added_tickers": [x for x in r["tickers"] if x not in r.get("base_tickers", r["tickers"])],
                          "paper_tickers": list(r.get("base_tickers", r["tickers"])) if r["passed"] else [],
                          "forward_tickers": list(r.get("forward_tickers") or ()),
                          "forward_mode": "forward shadow, alert only" if r.get("forward_tickers") else None,
                          "mode": ("Webull PAPER auto-trade (original names); forward-test names alert only"
                                   if r.get("forward_tickers") and r["passed"]
                                   else ("Webull PAPER auto-trade" if r["passed"] else "alert only")),
                          "backtest": r["backtest"], "warning": None if r["passed"] else FAIL_LINE,
                          "tally": tally([t for t in trades if t.get("rule") == k])}
                      for k, r in RULES.items()},
            "paper": paper,
            "open_positions": [t for t in trades if t.get("status") in ("signal", "open")][::-1],
            "closed": [t for t in trades if t.get("status") not in ("signal", "open")][-50:][::-1],
            "stale_suppressed": sum(1 for x in trades if x.get("status") == "stale_suppressed"),
            "stale_after_sec": int(STALE_AFTER.total_seconds()),
            "em_bands": self._bands_snapshot(),
            "em_bands_note": "Display only: prior-close VIX1D / VIX expected-move edges. Not an entry, exit or mute rule.",
            "scans": self.scans, "last_error": self.last_error,
        }


# --------------------------------------------------------------- worker
TICK_SEC = 20
_LOCK = threading.Lock()
_STOP = threading.Event()
_DESK: MwfIntraday | None = None
_THREAD: threading.Thread | None = None


def _loop() -> None:
    while not _STOP.is_set():
        desk = _DESK
        if desk is not None:
            try:
                desk.tick()
            except Exception as exc:  # noqa: BLE001
                logger.warning("mwf intraday tick failed: %s", type(exc).__name__)
        _STOP.wait(TICK_SEC)


def start_mwf_intraday() -> bool:
    global _DESK, _THREAD
    if env_flag("SIGNAL_DESK_OFFLINE") or is_off():
        return False
    with _LOCK:
        if _THREAD is not None:
            return False
        _DESK = MwfIntraday()
        _STOP.clear()
        _THREAD = threading.Thread(target=_loop, name="mwf-intraday", daemon=True)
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
            out = MwfIntraday(market=object(), sender=lambda _t: {"ok": False}).status()
            out["running"] = False
        return out
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "live_orders": False, "orders_placed": 0, "enabled": not is_off(),
                "last_error": type(exc).__name__}
