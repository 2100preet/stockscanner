"""Live Graded Path board. Alert-only / paper. Never places a live order.

The worker loads today's 5-minute bars for SPX, SPY, and QQQ only. It does
not keep a multi-year history in memory. Paper fills use a live quote when
one is already on the card path; otherwise the labeled Black-Scholes mark.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import threading
import time
from datetime import date, datetime, time as dtime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from odte_scanner.signals.graded_path import (
    FORBIDDEN_IMPORT_MARKERS,
    PRIMARY_RULES,
    RULES_TEXT,
    SYMBOLS,
    Bar,
    fill_price,
    first_signal,
    format_card,
    group_sessions,
    iv_for,
    minutes_left,
    model_option,
    simulate_trade,
)

logger = logging.getLogger(__name__)

CT = ZoneInfo("America/Chicago")
ROOT = Path(__file__).resolve().parents[2]
STATE_PATH = ROOT / "outputs" / "graded_path_state.json"
LOG_PATH = ROOT / "outputs" / "graded_path_log.jsonl"
LATEST_PATH = ROOT / "outputs" / "graded_path_latest.json"
LEDGER_PATH = ROOT / "outputs" / "graded_path_paper.json"
CHALLENGE_PATH = ROOT / "outputs" / "graded_path_challenge.json"
BACKTEST_PATH = ROOT / "odte_scanner" / "research" / "graded_path_backtest.json"

LABEL = "Graded Path · ALERT-ONLY / paper"
NOTE = (
    "ALERT-ONLY / paper. Never places live orders. SPX, SPY, and QQQ 0DTE "
    "calls and puts. Grade A and B+ can auto-book the $1,000 paper challenge. "
    "Grade B is an alert you can paper-pick."
)
POLL_SEC = 180
QUIET_POLL_SEC = 300
RTH_START = dtime(8, 35)
RTH_END = dtime(15, 5)

_worker_started = False
_worker_lock = threading.Lock()
_vix_cache: dict[str, Any] = {"day": None, "vix": None, "vix1d": None}
_wall_cache: dict[str, Any] = {"t": 0.0, "walls": None}


def _env_path(name: str, default: Path) -> Path:
    raw = (os.environ.get(name) or "").strip()
    return Path(raw) if raw else default


def state_path(path: Path | None = None) -> Path:
    return Path(path) if path is not None else _env_path("GRADED_PATH_STATE_PATH", STATE_PATH)


def log_path(path: Path | None = None) -> Path:
    return Path(path) if path is not None else _env_path("GRADED_PATH_LOG_PATH", LOG_PATH)


def latest_path(path: Path | None = None) -> Path:
    return Path(path) if path is not None else _env_path("GRADED_PATH_LATEST_PATH", LATEST_PATH)


def ledger_path(path: Path | None = None) -> Path:
    return Path(path) if path is not None else _env_path("GRADED_PATH_LEDGER_PATH", LEDGER_PATH)


def challenge_path(path: Path | None = None) -> Path:
    return Path(path) if path is not None else _env_path("GRADED_PATH_CHALLENGE_PATH", CHALLENGE_PATH)


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")


def append_log(row: dict[str, Any], path: Path | None = None) -> None:
    dest = log_path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, default=str) + "\n")


def read_log(path: Path | None = None, *, limit: int = 40) -> list[dict[str, Any]]:
    dest = log_path(path)
    if not dest.exists():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for line in dest.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except OSError:
        return []
    return rows[-limit:]


def backtest_public() -> dict[str, Any]:
    blob = load_json(BACKTEST_PATH, {})
    if not isinstance(blob, dict) or not blob:
        return {
            "ok": False,
            "verdict": "Backtest file missing. Treat the desk as unproven and alert-only.",
            "note": "No recorded backtest.",
        }
    five = blob.get("five_minute") or {}
    hour = blob.get("hourly_proxy") or {}
    lock = ((five.get("with_profit_lock") or {}).get("summary") or {})
    unlock = ((five.get("without_profit_lock") or {}).get("summary") or {})
    rand = ((five.get("random") or {}).get("summary") or {})
    challenge = ((five.get("with_profit_lock") or {}).get("challenge") or {})
    hour_lock = ((hour.get("with_profit_lock") or {}).get("summary") or {})
    note = (
        f"{blob.get('verdict') or 'No demonstrated edge.'} "
        f"5-minute sample {five.get('start')} to {five.get('end')} "
        f"({five.get('sessions')} sessions): {lock.get('n')} trades, "
        f"win rate {lock.get('win_rate')}%, profit factor {lock.get('profit_factor')}, "
        f"expectancy ${lock.get('expectancy_usd')}/trade, max DD ${lock.get('max_drawdown_usd')}. "
        f"Random entries: expectancy ${rand.get('expectancy_usd')}. "
        f"Without profit lock: expectancy ${unlock.get('expectancy_usd')}. "
        f"$1,000 challenge ended at ${challenge.get('end')}. "
        f"Hourly proxy {hour.get('start')} to {hour.get('end')}: "
        f"{hour_lock.get('n')} trades, expectancy ${hour_lock.get('expectancy_usd')}. "
        f"{blob.get('pricing')} {blob.get('oi_walls')}"
    )
    return {
        "ok": True,
        "verdict": blob.get("verdict"),
        "note": note,
        "five_minute": {
            "start": five.get("start"),
            "end": five.get("end"),
            "sessions": five.get("sessions"),
            "with_profit_lock": lock,
            "without_profit_lock": unlock,
            "random": rand,
            "challenge": challenge,
            "by_grade": (five.get("with_profit_lock") or {}).get("by_grade"),
            "by_side": (five.get("with_profit_lock") or {}).get("by_side"),
            "split": (five.get("with_profit_lock") or {}).get("split"),
        },
        "hourly_proxy": {
            "start": hour.get("start"),
            "end": hour.get("end"),
            "sessions": hour.get("sessions"),
            "with_profit_lock": hour_lock,
            "note": hour.get("note"),
        },
        "pricing": blob.get("pricing"),
        "oi_walls": blob.get("oi_walls"),
        "rules": blob.get("rules") or RULES_TEXT,
    }


def _cached_vol(today: date) -> tuple[float | None, float | None]:
    if _vix_cache.get("day") == today.isoformat():
        return _vix_cache.get("vix"), _vix_cache.get("vix1d")
    vix = vix1d = None
    try:
        import yfinance as yf

        for ticker, key in (("^VIX", "vix"), ("^VIX1D", "vix1d")):
            frame = yf.download(ticker, period="5d", interval="1d", auto_adjust=False, progress=False, threads=False)
            if frame is None or frame.empty:
                continue
            close = frame["Close"]
            if hasattr(close, "iloc"):
                value = float(close.iloc[-1].iloc[0] if hasattr(close.iloc[-1], "iloc") else close.iloc[-1])
            else:
                value = None
            if key == "vix":
                vix = value
            else:
                vix1d = value
    except Exception as exc:  # noqa: BLE001
        logger.info("graded path vol unavailable: %s", exc)
    _vix_cache.update({"day": today.isoformat(), "vix": vix, "vix1d": vix1d})
    return vix, vix1d


def _cached_walls() -> dict[str, Any] | None:
    now = time.time()
    if _wall_cache.get("walls") is not None and now - float(_wall_cache.get("t") or 0) < 300:
        return _wall_cache.get("walls")
    walls = None
    try:
        from odte_scanner.signals.cboe_gex import compute_spx_gex

        gex = compute_spx_gex(zero_dte_only=True)
        if gex.get("ok"):
            walls = {
                "call_wall": gex.get("call_wall"),
                "put_wall": gex.get("put_wall"),
                "source": "cboe_delayed",
            }
    except Exception as exc:  # noqa: BLE001
        logger.info("graded path walls unavailable: %s", exc)
    _wall_cache.update({"t": now, "walls": walls})
    return walls


def load_today_bars(now: datetime | None = None) -> dict[str, list[Bar]]:
    """Today's 5-minute bars only. Three symbols, no multi-day cache."""
    from odte_scanner.signals.graded_path import YAHOO_SYMBOL
    from odte_scanner.signals.graded_path_backtest import bars_from_frame

    moment = (now or datetime.now(CT)).astimezone(CT)
    today = moment.date()
    out: dict[str, list[Bar]] = {symbol: [] for symbol in SYMBOLS}
    try:
        import yfinance as yf
    except Exception as exc:  # noqa: BLE001
        logger.info("graded path yahoo unavailable: %s", exc)
        return out
    for symbol in SYMBOLS:
        yahoo = YAHOO_SYMBOL.get(symbol, symbol)
        try:
            frame = yf.Ticker(yahoo).history(period="1d", interval="5m", auto_adjust=False)
            bars = bars_from_frame(frame.reset_index() if frame is not None else frame)
        except Exception as exc:  # noqa: BLE001
            logger.info("graded path bars failed for %s: %s", symbol, exc)
            bars = []
        out[symbol] = group_sessions(bars).get(today) or []
    return out


def _empty_challenge() -> dict[str, Any]:
    return {
        "start": 1000.0,
        "equity": 1000.0,
        "open": None,
        "closed": [],
        "alert_only": True,
        "orders": False,
    }


def _mark_option(card: dict[str, Any], spot: float, moment: datetime, *, far: bool = False) -> float:
    if card.get("strike") is not None and card.get("contract"):
        strike = float(card["strike"])
    else:
        strike = float(card["far_strike"] if far else card["main_strike"])
    iv = float(card.get("iv") or iv_for(str(card["symbol"]), None, None))
    return model_option(spot, strike, minutes_left(moment), iv, str(card["side"]))


def _book_challenge(
    challenge: dict[str, Any],
    card: dict[str, Any],
    *,
    today: date,
) -> dict[str, Any] | None:
    if challenge.get("open"):
        return None
    if str(card.get("grade")) not in PRIMARY_RULES.auto_grades:
        return None
    closed_today = [row for row in challenge.get("closed") or [] if row.get("date") == today.isoformat()]
    if len(closed_today) >= PRIMARY_RULES.challenge_daily_cap:
        return None
    equity = float(challenge.get("equity") or 1000.0)
    cap = equity * PRIMARY_RULES.challenge_risk_frac
    use_far = False
    mid = float(card.get("main_mid") or 0)
    fill = fill_price(str(card["symbol"]), mid, side="buy", rules=PRIMARY_RULES)
    if fill * 100.0 > cap:
        use_far = True
        mid = float(card.get("far_mid") or 0)
        fill = fill_price(str(card["symbol"]), mid, side="buy", rules=PRIMARY_RULES)
    if fill * 100.0 > cap or fill <= 0:
        return None
    ticket = {
        "date": today.isoformat(),
        "symbol": card["symbol"],
        "grade": card["grade"],
        "path": card["path"],
        "side": card["side"],
        "contract": "far" if use_far else "main",
        "strike": card["far_strike"] if use_far else card["main_strike"],
        "main_strike": card["main_strike"],
        "far_strike": card["far_strike"],
        "iv": card.get("iv"),
        "label": card["far_label"] if use_far else card["main_label"],
        "entry_fill": fill,
        "entry_time_ct": card["time_ct"],
        "target_1": card["target_1"],
        "target_2": card["target_2"],
        "invalidation": card["invalidation"],
        "invalidation_rule": card["invalidation_rule"],
        "status": "open",
        "alert_only": True,
        "orders": False,
        "pricing": card.get("pricing") or "black_scholes_model",
    }
    challenge["open"] = ticket
    return ticket


def _manage_open(
    challenge: dict[str, Any],
    ledger: dict[str, Any],
    bars_by_symbol: dict[str, list[Bar]],
    now: datetime,
) -> None:
    ticket = challenge.get("open")
    if not isinstance(ticket, dict):
        # still mark alert-ledger opens
        pass
    else:
        session = bars_by_symbol.get(str(ticket["symbol"])) or []
        if session:
            last = session[-1]
            far = ticket.get("contract") == "far"
            mid = _mark_option(ticket, last.close, last.ct(), far=far)
            mark = fill_price(str(ticket["symbol"]), mid, side="sell", rules=PRIMARY_RULES)
            ticket["mark"] = mark
            ticket["spot"] = last.close
            entry = float(ticket["entry_fill"])
            peak = max(float(ticket.get("peak") or entry), mark)
            ticket["peak"] = peak
            locked = bool(ticket.get("locked")) or (
                PRIMARY_RULES.profit_lock and peak >= entry * (1.0 + PRIMARY_RULES.lock_arm_pct / 100.0)
            )
            ticket["locked"] = locked
            side = str(ticket["side"])
            t2 = float(ticket["target_2"])
            invalidation = float(ticket["invalidation"])
            reason = None
            if (side == "P" and last.low <= t2) or (side == "C" and last.high >= t2):
                reason = "target_2"
            elif (side == "P" and last.close > invalidation) or (side == "C" and last.close < invalidation):
                reason = "invalidation"
            elif locked and mark <= entry * (1.0 + PRIMARY_RULES.lock_keep_pct / 100.0):
                reason = "profit_lock"
            elif mark <= entry * (1.0 - PRIMARY_RULES.stop_pct / 100.0):
                reason = "stop"
            elif last.ct().time() >= PRIMARY_RULES.flat_ct or now.astimezone(CT).time() >= PRIMARY_RULES.flat_ct:
                reason = "time"
            if reason:
                fee = PRIMARY_RULES.fee_spx if ticket["symbol"] == "SPX" else PRIMARY_RULES.fee_etf
                pnl = (mark - entry) * 100.0 - 2.0 * fee
                ticket.update({"status": reason, "exit_fill": mark, "pnl_usd": round(pnl, 2), "exit_time_ct": last.ct().strftime("%H:%M")})
                challenge["equity"] = round(float(challenge.get("equity") or 1000.0) + pnl, 2)
                challenge.setdefault("closed", []).append(ticket)
                challenge["open"] = None

    opens = list(ledger.get("open") or [])
    still: list[dict[str, Any]] = []
    for row in opens:
        session = bars_by_symbol.get(str(row.get("symbol"))) or []
        if not session:
            still.append(row)
            continue
        last = session[-1]
        mid = _mark_option(row, last.close, last.ct(), far=False)
        mark = fill_price(str(row["symbol"]), mid, side="sell", rules=PRIMARY_RULES)
        row["mark"] = mark
        row["spot"] = last.close
        # Alert ledger tracks the modeled path to the same exits, without challenge sizing.
        card = dict(row)
        card["index"] = int(row.get("index") or 0)
        if card["index"] >= len(session):
            still.append(row)
            continue
        replay = simulate_trade(session, card, rules=PRIMARY_RULES, use_far=False)
        if replay.get("exit_reason") and last.ct().strftime("%H:%M") >= str(replay.get("exit_time_ct") or "99:99"):
            row.update({
                "status": replay["exit_reason"],
                "exit_fill": replay["exit_fill"],
                "pnl_usd": replay["pnl_usd"],
                "exit_time_ct": replay["exit_time_ct"],
            })
            ledger.setdefault("closed", []).append(row)
        else:
            still.append(row)
    ledger["open"] = still[-12:]
    ledger["closed"] = list(ledger.get("closed") or [])[-80:]


def evaluate(
    bars_by_symbol: dict[str, list[Bar]],
    *,
    now: datetime | None = None,
    vix: float | None = None,
    vix1d: float | None = None,
    walls: dict[str, Any] | None = None,
) -> dict[str, Any]:
    moment = (now or datetime.now(CT)).astimezone(CT)
    today = moment.date()
    cards: list[dict[str, Any]] = []
    for symbol in SYMBOLS:
        session = bars_by_symbol.get(symbol) or []
        use_walls = walls if symbol == "SPX" else None
        card = first_signal(
            session,
            symbol=symbol,
            rules=PRIMARY_RULES,
            vix=vix,
            vix1d=vix1d,
            walls=use_walls,
            now=moment,
            bar_minutes=5,
        )
        if card:
            card["card_text"] = format_card(card)
            cards.append(card)
    cards.sort(key=lambda c: ({"A": 0, "B+": 1, "B": 2}.get(str(c.get("grade")), 9), str(c.get("time_ct"))))
    return {
        "date": today.isoformat(),
        "asof": moment.isoformat(),
        "cards": cards,
        "walls": walls,
        "vix": vix,
        "vix1d": vix1d,
        "alert_only": True,
        "orders": False,
        "paper": True,
    }


def run_scan(
    *,
    now: datetime | None = None,
    dry_run: bool = True,
    bars_by_symbol: dict[str, list[Bar]] | None = None,
    state_file: Path | None = None,
    log_file: Path | None = None,
    latest_file: Path | None = None,
    ledger_file: Path | None = None,
    challenge_file: Path | None = None,
    send: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    moment = (now or datetime.now(CT)).astimezone(CT)
    today = moment.date()
    bars = bars_by_symbol if bars_by_symbol is not None else load_today_bars(moment)
    vix, vix1d = _cached_vol(today)
    walls = _cached_walls()
    result = evaluate(bars, now=moment, vix=vix, vix1d=vix1d, walls=walls)
    ledger = load_json(ledger_path(ledger_file), {"open": [], "closed": [], "alert_only": True, "orders": False})
    challenge = load_json(challenge_path(challenge_file), _empty_challenge())
    if not isinstance(ledger, dict):
        ledger = {"open": [], "closed": []}
    if not isinstance(challenge, dict):
        challenge = _empty_challenge()
    state = load_json(state_path(state_file), {"seen": []})
    seen = set(state.get("seen") or [])
    new_cards: list[dict[str, Any]] = []
    for card in result["cards"]:
        key = f"{today.isoformat()}|{card['symbol']}|{card['time_ct']}|{card['side']}"
        if key in seen:
            continue
        seen.add(key)
        new_cards.append(card)
        fill = fill_price(str(card["symbol"]), float(card["main_mid"]), side="buy", rules=PRIMARY_RULES)
        paper_row = {
            **card,
            "entry_fill": fill,
            "status": "open",
            "date": today.isoformat(),
        }
        ledger.setdefault("open", []).append(paper_row)
        booked = _book_challenge(challenge, card, today=today)
        card["challenge_booked"] = bool(booked)
        message = (
            f"{LABEL}\n{format_card(card)}\n"
            f"{'Paper challenge booked.' if booked else 'Alert only. Challenge did not book this card.'}\n"
            f"{backtest_public().get('verdict')}"
        )
        telegram = {"ok": False, "skipped": True, "dry_run": True}
        if not dry_run:
            sender = send
            if sender is None:
                try:
                    from odte_scanner.alerts.telegram import send_telegram_text

                    sender = send_telegram_text
                except Exception:  # noqa: BLE001
                    sender = None
            if sender is not None:
                telegram = sender(message)
            append_log(
                {
                    "date": today.isoformat(),
                    "kind": "entry",
                    "symbol": card["symbol"],
                    "grade": card["grade"],
                    "path": card["path"],
                    "side": card["side"],
                    "time_ct": card["time_ct"],
                    "alert_only": True,
                    "orders": False,
                    "dry_run": False,
                    "challenge_booked": bool(booked),
                    "message": message,
                    "telegram": telegram,
                },
                log_file,
            )
        card["telegram"] = telegram
    _manage_open(challenge, ledger, bars, moment)
    result["new_cards"] = new_cards
    result["ledger"] = {
        "open": ledger.get("open") or [],
        "closed": list(reversed(ledger.get("closed") or []))[:20],
        "alert_only": True,
        "orders": False,
    }
    result["challenge"] = {
        "start": challenge.get("start") or 1000.0,
        "equity": challenge.get("equity") or 1000.0,
        "open": challenge.get("open"),
        "closed": list(reversed(challenge.get("closed") or []))[:20],
        "alert_only": True,
        "orders": False,
    }
    result["backtest"] = backtest_public()
    result["note"] = NOTE
    result["rules"] = RULES_TEXT
    result["label"] = LABEL
    if not dry_run:
        save_json(ledger_path(ledger_file), ledger)
        save_json(challenge_path(challenge_file), challenge)
        state["seen"] = sorted(seen)[-200:]
        state["last_date"] = today.isoformat()
        save_json(state_path(state_file), state)
        save_json(latest_path(latest_file), result)
    else:
        save_json(latest_path(latest_file), result)
    return result


def public_block(
    *,
    log_file: Path | None = None,
    latest_file: Path | None = None,
    ledger_file: Path | None = None,
    challenge_file: Path | None = None,
) -> dict[str, Any]:
    latest = load_json(latest_path(latest_file), {})
    if not isinstance(latest, dict):
        latest = {}
    ledger = load_json(ledger_path(ledger_file), {"open": [], "closed": []})
    challenge = load_json(challenge_path(challenge_file), _empty_challenge())
    history = read_log(log_file, limit=40)
    latest.setdefault("alert_only", True)
    latest.setdefault("orders", False)
    return {
        "ok": True,
        "label": LABEL,
        "alert_only": True,
        "orders": False,
        "paper": True,
        "note": NOTE,
        "rules": RULES_TEXT,
        "backtest": backtest_public(),
        "latest": latest,
        "ledger": {
            "open": (ledger or {}).get("open") or [],
            "closed": list(reversed((ledger or {}).get("closed") or []))[:20],
        },
        "challenge": {
            "start": (challenge or {}).get("start") or 1000.0,
            "equity": (challenge or {}).get("equity") or 1000.0,
            "open": (challenge or {}).get("open"),
            "closed": list(reversed((challenge or {}).get("closed") or []))[:20],
        },
        "history": list(reversed(history)),
    }


def portal_check(**kwargs: Any) -> dict[str, Any]:
    try:
        result = run_scan(dry_run=True, **kwargs)
        block = public_block(
            log_file=kwargs.get("log_file"),
            latest_file=kwargs.get("latest_file"),
            ledger_file=kwargs.get("ledger_file"),
            challenge_file=kwargs.get("challenge_file"),
        )
        block["check"] = {"ok": True, "dry_run": True, "cards": len(result.get("cards") or [])}
        block["latest"] = result
        return block
    except Exception as exc:  # noqa: BLE001
        block = public_block()
        block["check"] = {"ok": False, "dry_run": True, "error": str(exc)[:200]}
        return block


def in_scan_window(now: datetime | None = None) -> bool:
    current = (now or datetime.now(CT)).astimezone(CT)
    if current.weekday() >= 5:
        return False
    return RTH_START <= current.time() <= RTH_END


def _worker_loop() -> None:
    logger.info("Graded Path scanner started (ALERT-ONLY / paper, no live orders)")
    while True:
        now = datetime.now(CT)
        try:
            if in_scan_window(now):
                run_scan(now=now, dry_run=False)
        except Exception as exc:  # noqa: BLE001
            logger.exception("graded path cycle failed: %s", exc)
        time.sleep(float(POLL_SEC if in_scan_window(now) else QUIET_POLL_SEC))


def start_graded_path_worker() -> bool:
    global _worker_started
    if (os.environ.get("SIGNAL_DESK_OFFLINE") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    if (os.environ.get("GRADED_PATH_OFF") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    with _worker_lock:
        if _worker_started:
            return False
        _worker_started = True
    threading.Thread(target=_worker_loop, name="graded-path-worker", daemon=True).start()
    return True


def module_imports(path: str | Path) -> set[str]:
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            mods.add(node.module or "")
    return mods


def assert_no_broker_imports() -> None:
    for rel in (
        "odte_scanner/signals/graded_path.py",
        "odte_scanner/signals/graded_path_board.py",
        "odte_scanner/signals/graded_path_backtest.py",
    ):
        blob = " ".join(sorted(module_imports(ROOT / rel))).lower()
        for marker in FORBIDDEN_IMPORT_MARKERS:
            if marker in blob:
                raise RuntimeError(f"{rel} imports {marker}")
