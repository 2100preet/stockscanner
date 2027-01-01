"""Always-on live desk worker (Railway / Render / local UI).

GitHub Pages cannot stream ticks — it only refreshes when Actions deploys.
This worker runs *inside* the live Flask host and continuously:

  1. focus scan (Tradier / UW / Polygon when secrets set)
  2. Telegram pulse for *new* BUY/SELL
  3. Offline snapshot rebuild → Webull auto_sync (stage or live submit)

Cadence ≈ one focus-scan duration + short pause (back-to-back). That is the
practical floor for the full board. Sniper and Diamond also run on their own
thread (see ``fast_desk``) so a long scan cannot hold their entry alert.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import Any

logger = logging.getLogger(__name__)

_ET = ZoneInfo("America/New_York")

_worker_started = False
_lock = threading.Lock()


def _env_flag(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _in_rth_window(*, extended: bool = False, now: datetime | None = None) -> bool:
    """US cash session on the New York clock, so it holds across DST.

    Regular = weekdays 9:25 AM–4:05 PM ET (covers Power Hour, the 2:50–3:00 PM CT
    entry windows and the 2:55 PM CT flatten). Extended = weekdays 8:00 AM–5:00 PM ET.
    The old check used fixed UTC hours, which ended the loop at 2:05 PM CT in winter.
    """
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    et = current.astimezone(_ET)
    if et.weekday() >= 5:
        return False
    minutes = et.hour * 60 + et.minute
    if extended:
        return 8 * 60 <= minutes < 17 * 60
    return 9 * 60 + 25 <= minutes < 16 * 60 + 5


def run_live_desk_cycle(config_path: str | None = None) -> dict[str, Any]:
    """One scan + Telegram/Webull pulse. Safe to call from a background thread."""
    from odte_scanner.alert_pulse import pulse_desk_alerts
    from odte_scanner.scanner import run_scan

    started = datetime.now(timezone.utc).isoformat()
    scan_err = None
    try:
        run_scan(config_path, place_paper=False, universe_mode="focus")
    except Exception as exc:  # noqa: BLE001
        scan_err = str(exc)
        logger.exception("live desk scan failed: %s", exc)

    alert_meta: dict[str, Any] = {"ok": False}
    try:
        alert_meta = pulse_desk_alerts(config_path) or {"ok": False}
    except Exception as exc:  # noqa: BLE001
        alert_meta = {"ok": False, "error": str(exc)}
        logger.exception("live desk pulse failed: %s", exc)

    return {
        "started_at": started,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "scan_error": scan_err,
        "desk_alerts": alert_meta,
    }


def _worker_loop(config_path: str | None) -> None:
    pause = float(os.environ.get("LIVE_DESK_PAUSE_SEC") or 15)
    pause = max(5.0, pause)
    extended = _env_flag("LIVE_DESK_EXTENDED", False)
    always = _env_flag("LIVE_DESK_ALWAYS", False)
    logger.info(
        "Live desk worker started pause=%ss extended=%s always=%s",
        pause,
        extended,
        always,
    )
    while True:
        try:
            if always or _in_rth_window(extended=extended):
                out = run_live_desk_cycle(config_path)
                logger.info(
                    "live desk cycle done sent=%s note=%s scan_err=%s",
                    (out.get("desk_alerts") or {}).get("sent"),
                    (out.get("desk_alerts") or {}).get("note")
                    or (out.get("desk_alerts") or {}).get("error"),
                    out.get("scan_error"),
                )
            else:
                logger.debug("live desk: outside RTH — sleep")
                time.sleep(60)
                continue
        except Exception as exc:  # noqa: BLE001
            logger.exception("live desk worker crash: %s", exc)
        time.sleep(pause)


def start_live_desk_worker(config_path: str | None = None) -> bool:
    """Start background live desk once per process. Returns True if started."""
    global _worker_started
    # Pages / offline export must never start the worker
    if _env_flag("SIGNAL_DESK_OFFLINE", False):
        return False
    from odte_scanner.fast_desk import start_fast_desk_worker

    fast_started = start_fast_desk_worker(config_path)
    # Kotegawa / Million Webull paper orders: refresh fills, walk limits,
    # cancel unfilled buys between portal cycles. Its own daemon thread.
    try:
        from odte_scanner.desks.webull_desk import start_tick_worker

        start_tick_worker(config_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("isolated desk order worker did not start: %s", exc)
    # 📰 News Desk: its own daemon thread, alert only (never orders). A failure
    # here must never stop the scan desks from starting.
    try:
        from odte_scanner.news.desk import start_news_desk_worker

        start_news_desk_worker(config_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("news desk did not start: %s", exc)
    # SPCX catalyst timeline: Central Time Telegram reminders, alert only.
    try:
        from odte_scanner.news.spcx_catalyst import start_spcx_catalyst_worker

        start_spcx_catalyst_worker(config_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("spcx catalyst timeline did not start: %s", exc)
    # Squeeze Fire: Telegram alert + paper study only, its own daemon thread.
    try:
        from odte_scanner.signals.squeeze_fire import start_squeeze_fire_worker

        start_squeeze_fire_worker(config_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("squeeze fire did not start: %s", exc)
    # SMT Divergence: SPY/QQQ and SPY/IWM swing divergence. Telegram alert only.
    try:
        from odte_scanner.signals.smt_divergence import start_smt_divergence_worker

        start_smt_divergence_worker(config_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("smt divergence did not start: %s", exc)
    # End-of-day P&L line to Telegram, once a day after the 2:55 PM CT flatten.
    try:
        from odte_scanner.scorecard.today_pnl import start_eod_worker

        start_eod_worker()
    except Exception as exc:  # noqa: BLE001
        logger.warning("today pnl EOD worker did not start: %s", exc)
    # Bullflow Golden Flow tape: one SSE connection for this process, alerts only.
    try:
        from odte_scanner.signals.bullflow import start_bullflow_worker

        start_bullflow_worker(config_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("bullflow worker did not start: %s", exc)
    # Prior-day EOD GEX regime (Bullflow REST eodGex, once a day). Logging only.
    try:
        from odte_scanner.signals.gex_regime import start_gex_regime_worker

        start_gex_regime_worker()
    except Exception as exc:  # noqa: BLE001
        logger.warning("gex regime worker did not start: %s", exc)
    # Polymarket unusual-flow monitor: public REST poll every 60s, alert only.
    try:
        from odte_scanner.polymarket.monitor import start_polymarket_worker

        start_polymarket_worker(config_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("polymarket monitor did not start: %s", exc)
    # Mega-cap Morning Sweep shadow desk: listens to the existing Bullflow tape
    # (no new SSE connection), Tradier quotes for marks. Alerts only, no orders.
    try:
        from odte_scanner.signals.morning_sweep_shadow import start_morning_sweep_shadow

        start_morning_sweep_shadow()
    except Exception as exc:  # noqa: BLE001
        logger.warning("morning sweep shadow did not start: %s", exc)
    # Heavy-volume Reversal 7-14 DTE shadow desk: read-only Tradier bars/quotes
    # (no Bullflow, no Polygon). 30-trading-day shadow test, alerts only, no orders.
    try:
        from odte_scanner.signals.reversal_shadow import start_reversal_shadow

        start_reversal_shadow()
    except Exception as exc:  # noqa: BLE001
        logger.warning("reversal shadow did not start: %s", exc)
    # MWF Reversal 0DTE shadow desk: read-only Tradier bars/quotes (no Bullflow, no Polygon).
    # 30-trading-day shadow test, alerts only, no orders. Kill switch MWF_REVERSAL_SHADOW_OFF=1.
    try:
        from odte_scanner.signals.mwf_reversal_shadow import start_mwf_reversal_shadow

        start_mwf_reversal_shadow()
    except Exception as exc:  # noqa: BLE001
        logger.warning("mwf reversal shadow did not start: %s", exc)
    # MWF Intraday desk (rules A-D): Tradier read-only data. Failing rules alert only; passing rules
    # place Webull PAPER orders only (own sandbox account, 1 contract, capped). Kill switch MWF_INTRADAY_OFF=1.
    try:
        from odte_scanner.signals.mwf_intraday import start_mwf_intraday

        start_mwf_intraday()
    except Exception as exc:  # noqa: BLE001
        logger.warning("mwf intraday did not start: %s", exc)
    # Extended-hours shadow desks: AH earnings drift + overnight bias. Alerts only.
    try:
        from odte_scanner.ext_hours.worker import start_ext_hours_worker

        start_ext_hours_worker(config_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ext-hours shadow desks did not start: %s", exc)
    # Retest + Astro swing scanner: weekdays 2:45 PM CT, Telegram only, no orders.
    try:
        from odte_scanner.signals.retest_astro import start_retest_astro_worker

        start_retest_astro_worker()
    except Exception as exc:  # noqa: BLE001
        logger.warning("retest astro scanner did not start: %s", exc)
    # SPX Trap + EQH scalp: regular hours, Telegram only, no orders. SPX stays alert-only.
    try:
        from odte_scanner.signals.spx_trap_eqh import start_spx_trap_eqh_worker

        start_spx_trap_eqh_worker()
    except Exception as exc:  # noqa: BLE001
        logger.warning("spx trap eqh scanner did not start: %s", exc)
    if not _env_flag("LIVE_DESK_LOOP", True):
        logger.info("LIVE_DESK_LOOP disabled — no background scan worker")
        return fast_started
    with _lock:
        if _worker_started:
            return fast_started
        _worker_started = True
    t = threading.Thread(
        target=_worker_loop,
        args=(config_path,),
        name="live-desk-worker",
        daemon=True,
    )
    t.start()
    return True


def resolve_webull_live_flags(lt: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge config + env for Webull enable/dry_run/paper.

    Safety:
      • dry_run stays at the config default (true) unless a paper submit switch
        is explicit.
      • The production host is never selected. WEBULL_LIVE cannot place live orders.
      • Paper mode (config ``paper: true``, WEBULL_PAPER=1, or the default) uses
        api.sandbox.webull.com.
      • WEBULL_PAPER_SUBMIT=1 with keys and an account id submits to that
        sandbox/paper account and leaves dry_run false.
      • Keys alone never disable dry_run.
    """
    lt = dict(lt or {})
    key = (os.environ.get("WEBULL_APP_KEY") or lt.get("app_key") or "").strip()
    secret = (os.environ.get("WEBULL_APP_SECRET") or lt.get("app_secret") or "").strip()
    keys_ok = bool(key and secret)
    live = _env_flag("WEBULL_LIVE", False)
    paper_env = _env_flag("WEBULL_PAPER", False)
    paper_submit = _env_flag("WEBULL_PAPER_SUBMIT", False)
    paper = bool(lt.get("paper", False)) or paper_env or paper_submit
    paper_acct = (os.environ.get("WEBULL_PAPER_ACCOUNT_ID") or "").strip()
    account_id = (os.environ.get("WEBULL_ACCOUNT_ID") or str(lt.get("account_id") or "")).strip()
    if paper and paper_acct:
        account_id = paper_acct
    account_id = account_id or None
    acct_ok = bool(account_id)

    golden_env = (os.environ.get("WEBULL_GOLDEN_ONLY") or "").strip()
    if golden_env:
        golden_only = _env_flag("WEBULL_GOLDEN_ONLY", True)
    else:
        golden_only = bool(lt.get("golden_only", True))

    enabled = bool(lt.get("enabled", False))
    dry_run = bool(lt.get("dry_run", True))
    cfg_submit = enabled and not dry_run
    # Production (api.webull.com) is not selectable. WEBULL_LIVE is recorded
    # and ignored so a leftover Fly secret cannot place a live order.
    sandbox = True
    if not paper:
        paper = True
    if (paper_submit or cfg_submit) and keys_ok and acct_ok:
        enabled = True
        dry_run = False
    else:
        enabled = bool(lt.get("enabled", False))
        dry_run = True if not cfg_submit else bool(lt.get("dry_run", True))
        if not (keys_ok and acct_ok):
            dry_run = True

    return {
        "enabled": enabled,
        "dry_run": dry_run,
        "keys_ok": keys_ok,
        "account_ok": acct_ok,
        "account_id": account_id,
        "webull_live_env": live,
        "paper": paper,
        "paper_submit_env": paper_submit,
        "sandbox": sandbox,
        "golden_only": golden_only,
        "host": "api.sandbox.webull.com" if sandbox else "api.webull.com",
    }
