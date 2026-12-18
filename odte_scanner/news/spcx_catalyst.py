"""SPCX / SpaceX catalyst timeline · alert only.

Reads the editable timeline in config.yaml (`actions.spcx_catalyst`) and sends
one Telegram reminder a few days ahead and one on the morning of each dated
row, on the Central Time clock. Estimated and target dates stay labeled
estimated. A relative row (2 days after earnings, after Q1 or Q2 results)
waits until a date is saved in that config.

Never places, sizes, routes, cancels, or changes an order, and never imports
the broker or the auto-trader.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from odte_scanner.json_util import atomic_write_text, load_json_state

logger = logging.getLogger(__name__)

CT = ZoneInfo("America/Chicago")
ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parents[2]
STATE_PATH = ROOT / "outputs" / "spcx_catalyst_sent.json"

LABEL = "SPCX / SpaceX · catalyst timeline · alert only"
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

DEFAULT_LEAD_DAYS = 3
DEFAULT_MORNING_START = dtime(6, 30)
DEFAULT_MORNING_END = dtime(12, 0)
DEFAULT_SEND_START = dtime(7, 0)
DEFAULT_SEND_END = dtime(20, 0)
POLL_SEC = 600.0
QUIET_POLL_SEC = 1800.0
MAX_SENT = 500
MAX_LAST = 40
MAX_EVENTS = 40

SendFn = Callable[[str], dict[str, Any]]


def _ct(moment: datetime | None = None) -> datetime:
    moment = moment or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(CT)


def _env_flag(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text or text.lower() in {"none", "null", "~"}:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _parse_hhmm(value: Any) -> dtime | None:
    if isinstance(value, dtime):
        return value.replace(second=0, microsecond=0)
    text = str(value or "").strip()
    if not text or text.lower() in {"none", "null", "~"}:
        return None
    parts = text.replace(".", ":").split(":")
    if len(parts) < 2:
        return None
    try:
        return dtime(int(parts[0]), int(parts[1]))
    except ValueError:
        return None


def _clock(value: Any, default: dtime) -> dtime:
    return _parse_hhmm(value) or default


def _ampm(moment: datetime | dtime) -> str:
    hour = moment.hour
    suffix = "AM" if hour < 12 else "PM"
    hour12 = hour % 12 or 12
    return f"{hour12}:{moment.minute:02d} {suffix}"


def short_day(day: date) -> str:
    return f"{WEEKDAYS[day.weekday()]} {MONTHS[day.month - 1]} {day.day}, {day.year}"


def ct_stamp(moment: datetime) -> str:
    local = _ct(moment)
    return f"{short_day(local.date())}, {_ampm(local)} CT"


def clock_phrase(day: date, time_et: str | None) -> str:
    """Event clock in ET, with the Central Time equivalent when a time is set."""
    base = short_day(day)
    parsed = _parse_hhmm(time_et)
    if parsed is None:
        return f"{base} · time not set"
    et = datetime(day.year, day.month, day.day, parsed.hour, parsed.minute, tzinfo=ET)
    ct = et.astimezone(CT)
    return f"{base}, {_ampm(et)} ET ({_ampm(ct)} CT)"


def event_ct_time(day: date, time_et: str | None) -> dtime | None:
    parsed = _parse_hhmm(time_et)
    if parsed is None:
        return None
    et = datetime(day.year, day.month, day.day, parsed.hour, parsed.minute, tzinfo=ET)
    return et.astimezone(CT).timetz().replace(tzinfo=None)


def state_path(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    override = (os.environ.get("SPCX_CATALYST_STATE") or "").strip()
    if override:
        return Path(override)
    return STATE_PATH


def read_state(path: Path | None = None) -> dict[str, Any]:
    data = load_json_state(state_path(path))
    if not isinstance(data, dict):
        return {"sent": [], "last": []}
    sent = [str(k) for k in (data.get("sent") or []) if str(k).strip()]
    last = [row for row in (data.get("last") or []) if isinstance(row, dict)]
    return {"sent": sent[-MAX_SENT:], "last": last[-MAX_LAST:], "updated_at": data.get("updated_at")}


def write_state(state: dict[str, Any], path: Path | None = None) -> bool:
    dest = state_path(path)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "sent": list(state.get("sent") or [])[-MAX_SENT:],
            "last": list(state.get("last") or [])[-MAX_LAST:],
            "updated_at": state.get("updated_at"),
        }
        atomic_write_text(dest, json.dumps(payload, indent=2))
        return True
    except OSError as exc:
        logger.warning("spcx catalyst state write failed: %s", exc)
        return False


def _remember(state: dict[str, Any], key: str, path: Path | None) -> bool:
    sent = list(state.get("sent") or [])
    if key in sent:
        return False
    sent.append(key)
    state["sent"] = sent[-MAX_SENT:]
    if write_state(state, path):
        return True
    state["sent"] = sent[:-1]
    return False


def explicit_dates(event: dict[str, Any]) -> list[date]:
    out: list[date] = []
    for raw in event.get("dates") or []:
        day = _as_date(raw)
        if day is not None:
            out.append(day)
    return out


def occurrence_dates(event: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> list[tuple[date, str]]:
    """Concrete dates, else an anchor date, else the estimated window anchor.

    A window anchor is only a reminder stand-in. It is never treated as a
    company-set date, and it does not feed a relative row.
    """
    own = explicit_dates(event)
    if own:
        return [(day, "date") for day in own]
    offset = int(event.get("offset_days") or 0)
    anchor_id = str(event.get("anchor") or "").strip()
    if anchor_id and anchor_id in by_id and anchor_id != str(event.get("id") or ""):
        parent_days = explicit_dates(by_id[anchor_id])
        if parent_days:
            return [(day + timedelta(days=offset), "anchor") for day in parent_days]
    anchor_day = _as_date(event.get("anchor_date"))
    if anchor_day is not None:
        return [(anchor_day + timedelta(days=offset), "anchor")]
    window = _as_date(event.get("window_start"))
    if window is not None:
        return [(window, "window")]
    return []


def is_estimated(event: dict[str, Any], source: str) -> bool:
    """Target rows are flagged estimated too: the company has not set the date."""
    if event.get("target") or event.get("estimated"):
        return True
    return source == "window"


def reminder_key(event_id: str, day: date, source: str, kind: str) -> str:
    return f"{event_id}|{day.isoformat()}|{source}|{kind}"


def _lead_days(settings: dict[str, Any]) -> int:
    try:
        days = int(settings.get("lead_days") or DEFAULT_LEAD_DAYS)
    except (TypeError, ValueError):
        days = DEFAULT_LEAD_DAYS
    return max(1, min(14, days))


def morning_close(day: date, time_et: str | None, settings: dict[str, Any]) -> dtime:
    cap = settings["morning_end_ct"]
    event_time = event_ct_time(day, time_et)
    if event_time is None:
        return cap
    if event_time <= settings["morning_start_ct"]:
        return event_time
    return min(event_time, cap)


def lead_due(now: datetime, day: date, settings: dict[str, Any]) -> bool:
    local = _ct(now)
    lead_day = day - timedelta(days=_lead_days(settings))
    if not (lead_day <= local.date() < day):
        return False
    return settings["send_start_ct"] <= local.time() <= settings["send_end_ct"]


def morning_due(now: datetime, day: date, time_et: str | None, settings: dict[str, Any]) -> bool:
    local = _ct(now)
    if local.date() != day:
        return False
    close = morning_close(day, time_et, settings)
    start = settings["morning_start_ct"]
    if start >= close:
        return False
    return start <= local.time() < close


def reminder_label(kind: str, day: date, today: date, lead_days: int) -> str:
    if kind == "morning":
        return "morning of the event"
    delta = (day - today).days
    if delta == 1:
        return "1 day ahead"
    return f"{delta} days ahead" if delta != lead_days else f"{lead_days} days ahead"


def supply_line(supply: dict[str, Any] | None) -> str | None:
    if not isinstance(supply, dict) or not supply:
        return None
    shares = str(supply.get("shares") or "").strip()
    pct = str(supply.get("supply_pct") or "").strip()
    days = supply.get("days_of_volume")
    tradable = supply.get("tradable_pct")
    bits: list[str] = []
    if shares:
        bits.append(shares)
    if pct:
        bits.append(f"{pct} supply" if "supply" not in pct.lower() else pct)
    if days is not None and str(days).strip() != "":
        try:
            num = float(days)
            day_txt = str(int(num)) if num == int(num) else f"{num:.1f}"
        except (TypeError, ValueError):
            day_txt = str(days).strip()
        bits.append(f"{day_txt} days of volume")
    if tradable is not None and str(tradable).strip() != "":
        bits.append(f"{tradable}% tradable")
    return " · ".join(bits) if bits else None


def when_text(event: dict[str, Any], day: date | None, source: str | None) -> str:
    label = str(event.get("when_label") or "").strip()
    if day is None or source is None:
        bits = [label or "date not set"]
        if event.get("estimated") or event.get("target"):
            bits.append("ESTIMATED")
        if event.get("target"):
            bits.append("TARGET")
        if "date not set" not in bits:
            bits.append("date not set")
        return " · ".join(bits)
    if source == "window":
        bits = [label or short_day(day), "ESTIMATED"]
        if event.get("target"):
            bits.append("TARGET")
        bits.append("no official date")
        return " · ".join(bit for bit in bits if bit)
    clock = clock_phrase(day, event.get("time_et"))
    if is_estimated(event, source):
        tail = "ESTIMATED"
        if event.get("target"):
            tail += " · TARGET"
        if source == "anchor" and label:
            return f"{clock} · {tail} · {label}"
        return f"{clock} · {tail}"
    return clock


def context_line(ctx: dict[str, Any]) -> str:
    bits: list[str] = []
    if ctx.get("shares_exist"):
        bits.append(f"{ctx['shares_exist']} shares exist")
    if ctx.get("trading_today"):
        pct = ctx.get("trading_today_pct")
        pct_txt = f" ({pct}%)" if pct is not None and str(pct).strip() != "" else ""
        bits.append(f"{ctx['trading_today']} trade today{pct_txt}")
    if ctx.get("market_value"):
        as_of = str(ctx.get("as_of") or "").strip()
        bits.append(f"{ctx['market_value']} market value" + (f" ({as_of})" if as_of else ""))
    return " · ".join(bits)


def _date_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (str, date, datetime)):
        return [value]
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def _normalize_event(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    title = str(raw.get("title") or "").strip()
    event_id = str(raw.get("id") or "").strip()
    if not title or not event_id:
        return None
    supply = raw.get("supply") if isinstance(raw.get("supply"), dict) else None
    return {
        "id": event_id[:80],
        "title": title[:160],
        "detail": str(raw.get("detail") or "").strip()[:400],
        "when_label": str(raw.get("when_label") or "").strip()[:120],
        "dates": _date_list(raw.get("dates")),
        "time_et": raw.get("time_et"),
        "window_start": raw.get("window_start"),
        "window_label": str(raw.get("window_label") or "").strip()[:80],
        "anchor": str(raw.get("anchor") or "").strip()[:80],
        "anchor_date": raw.get("anchor_date"),
        "offset_days": int(raw.get("offset_days") or 0),
        "estimated": bool(raw.get("estimated")),
        "target": bool(raw.get("target")),
        "pressure": str(raw.get("pressure") or "").strip()[:40],
        "risk": str(raw.get("risk") or "").strip()[:40],
        "supply": supply,
    }


def load_settings(cfg: dict[str, Any] | None = None, config_path: str | None = None) -> dict[str, Any]:
    if cfg is None:
        from odte_scanner.config import load_config

        cfg = load_config(config_path)
    actions = (cfg or {}).get("actions") or {}
    raw = actions.get("spcx_catalyst") if isinstance(actions.get("spcx_catalyst"), dict) else {}
    enabled = bool(raw.get("enabled", False)) and _env_flag("SPCX_CATALYST_LOOP", True)
    events: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in (raw.get("events") or [])[:MAX_EVENTS]:
        event = _normalize_event(item)
        if event is None or event["id"] in seen:
            continue
        seen.add(event["id"])
        events.append(event)
    ctx = raw.get("context") if isinstance(raw.get("context"), dict) else {}
    return {
        "enabled": enabled,
        "configured": bool(raw),
        "symbol": str(raw.get("symbol") or "SPCX").upper(),
        "company": str(raw.get("company") or "SpaceX"),
        "lead_days": _lead_days(raw),
        "morning_start_ct": _clock(raw.get("morning_start_ct"), DEFAULT_MORNING_START),
        "morning_end_ct": _clock(raw.get("morning_end_ct"), DEFAULT_MORNING_END),
        "send_start_ct": _clock(raw.get("send_start_ct"), DEFAULT_SEND_START),
        "send_end_ct": _clock(raw.get("send_end_ct"), DEFAULT_SEND_END),
        "context": ctx,
        "context_line": context_line(ctx),
        "legend": str(raw.get("legend") or "").strip(),
        "disclaimer": str(raw.get("disclaimer") or "").strip(),
        "events": events,
    }


def _by_id(settings: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {event["id"]: event for event in settings["events"]}


def _next_reminder(
    event: dict[str, Any],
    occurrences: list[tuple[date, str]],
    now: datetime,
    sent: set[str],
    settings: dict[str, Any],
) -> str:
    if not occurrences:
        return "date not set — no reminder until a date is saved in config"
    today = _ct(now).date()
    lead_days = _lead_days(settings)
    bits: list[str] = []
    for day, source in occurrences:
        key_lead = reminder_key(event["id"], day, source, "lead")
        key_morning = reminder_key(event["id"], day, source, "morning")
        if today > day:
            bits.append(f"{short_day(day)} passed")
            continue
        day_label = short_day(day) + (" estimated window" if source == "window" else "")
        lead_txt = "lead sent" if key_lead in sent else f"lead {short_day(day - timedelta(days=lead_days))}"
        morning_txt = (
            "morning sent"
            if key_morning in sent
            else f"morning {day_label} {_ampm(settings['morning_start_ct'])} CT"
        )
        bits.append(f"{day_label}: {lead_txt} · {morning_txt}")
    return "; ".join(bits)


def portal_rows(settings: dict[str, Any], now: datetime, sent: set[str]) -> list[dict[str, Any]]:
    by_id = _by_id(settings)
    rows: list[dict[str, Any]] = []
    for event in settings["events"]:
        occurrences = occurrence_dates(event, by_id)
        source = occurrences[0][1] if occurrences else None
        day = occurrences[0][0] if occurrences else None
        line = supply_line(event.get("supply"))
        rows.append(
            {
                "id": event["id"],
                "title": event["title"],
                "detail": event["detail"],
                "when_label": event["when_label"],
                "when_text": when_text(event, day, source),
                "estimated": bool(event.get("estimated") or event.get("target") or source == "window"),
                "target": bool(event.get("target")),
                "pressure": event["pressure"],
                "risk": event["risk"],
                "supply_line": line,
                "occurrences": [d.isoformat() for d, _src in occurrences],
                "next_reminder": _next_reminder(event, occurrences, now, sent, settings),
            }
        )
    return rows


def due_reminders(settings: dict[str, Any], now: datetime, sent: set[str]) -> list[dict[str, Any]]:
    by_id = _by_id(settings)
    today = _ct(now).date()
    lead_days = _lead_days(settings)
    due: list[dict[str, Any]] = []
    for event in settings["events"]:
        for day, source in occurrence_dates(event, by_id):
            kinds: list[str] = []
            if lead_due(now, day, settings):
                kinds.append("lead")
            if morning_due(now, day, event.get("time_et"), settings):
                kinds.append("morning")
            for kind in kinds:
                key = reminder_key(event["id"], day, source, kind)
                if key in sent:
                    continue
                estimated = is_estimated(event, source)
                due.append(
                    {
                        "key": key,
                        "id": event["id"],
                        "kind": kind,
                        "source": source,
                        "day": day.isoformat(),
                        "title": event["title"],
                        "detail": event["detail"],
                        "pressure": event["pressure"],
                        "risk": event["risk"],
                        "estimated": estimated,
                        "target": bool(event.get("target")),
                        "when_text": when_text(event, day, source),
                        "anchor_text": short_day(day) if source == "window" else "",
                        "supply_line": supply_line(event.get("supply")),
                        "reminder_label": reminder_label(kind, day, today, lead_days),
                        "symbol": settings["symbol"],
                        "company": settings["company"],
                    }
                )
    return due


def format_alert(row: dict[str, Any], now: datetime) -> str:
    symbol = str(row.get("symbol") or "SPCX")
    company = str(row.get("company") or "SpaceX")
    lines = [
        f"{symbol} / {company} · catalyst timeline · alert only",
        str(row.get("title") or "Catalyst"),
        f"When: {row.get('when_text') or 'date not set'}",
    ]
    if row.get("source") == "window" and row.get("anchor_text"):
        lines.append(f"Reminder anchor: {row['anchor_text']} · not an official date")
    lines.append(f"Reminder: {row.get('reminder_label') or 'ahead'} · {ct_stamp(now)}")
    if row.get("pressure"):
        lines.append(f"Pressure: {row['pressure']}")
    if row.get("risk"):
        lines.append(f"Risk: {row['risk']}")
    if row.get("supply_line"):
        lines.append(f"Supply: {row['supply_line']}")
        lines.append("Share counts are maximums, not sales. Supply % are estimates.")
    if row.get("detail"):
        lines.append(str(row["detail"]))
    lines.append("Alert only — no orders. Education, not financial advice.")
    return "\n".join(lines)


def telegram_enabled() -> bool:
    return _env_flag("SPCX_CATALYST_TELEGRAM", True)


def run_pass(
    now: datetime | None = None,
    *,
    cfg: dict[str, Any] | None = None,
    config_path: str | None = None,
    store_path: Path | None = None,
    send: SendFn | None = None,
    telegram: bool | None = None,
) -> dict[str, Any]:
    """Send due reminders once each. Alert only: this never places an order."""
    moment = now or datetime.now(timezone.utc)
    settings = load_settings(cfg, config_path)
    if not settings["configured"]:
        return {"ok": True, "enabled": False, "due": 0, "sent": 0, "events": 0}
    state = read_state(store_path)
    sent = set(state.get("sent") or [])
    due = due_reminders(settings, moment, sent) if settings["enabled"] else []
    allow = telegram if telegram is not None else telegram_enabled()
    delivered = 0
    if settings["enabled"]:
        for row in due:
            if not allow:
                row["sent"] = False
                row["why_not_sent"] = "telegram off"
                continue
            if not _remember(state, row["key"], store_path):
                row["sent"] = False
                row["why_not_sent"] = "not saved"
                continue
            sent.add(row["key"])
            try:
                if send is None:
                    from odte_scanner.alerts.telegram import send_telegram_text

                    res = send_telegram_text(format_alert(row, moment), timeout=10.0) or {}
                else:
                    res = send(format_alert(row, moment)) or {}
            except Exception as exc:  # noqa: BLE001
                res = {"ok": False, "error": str(exc)[:160]}
            row["sent"] = bool(res.get("ok"))
            if row["sent"]:
                delivered += 1
            else:
                row["why_not_sent"] = str(res.get("error") or "send failed")[:160]
            state.setdefault("last", []).append(
                {
                    "id": row["id"],
                    "title": row["title"],
                    "kind": row["kind"],
                    "day": row["day"],
                    "sent": row["sent"],
                    "why_not_sent": row.get("why_not_sent"),
                    "at": _ct(moment).isoformat(),
                }
            )
        state["last"] = list(state.get("last") or [])[-MAX_LAST:]
        state["updated_at"] = _ct(moment).isoformat()
        if due:
            write_state(state, store_path)
    return {
        "ok": True,
        "enabled": settings["enabled"],
        "alert_only": True,
        "orders": False,
        "due": len(due),
        "sent": delivered,
        "events": len(settings["events"]),
    }


def build_block(
    now: datetime | None = None,
    *,
    cfg: dict[str, Any] | None = None,
    config_path: str | None = None,
    store_path: Path | None = None,
) -> dict[str, Any]:
    moment = now or datetime.now(timezone.utc)
    settings = load_settings(cfg, config_path)
    state = read_state(store_path)
    sent = set(state.get("sent") or [])
    return {
        "ok": True,
        "label": LABEL,
        "alert_only": True,
        "orders": False,
        "orders_placed": 0,
        "enabled": settings["enabled"],
        "symbol": settings["symbol"],
        "company": settings["company"],
        "context": settings["context"],
        "context_line": settings["context_line"],
        "legend": settings["legend"],
        "disclaimer": settings["disclaimer"],
        "lead_days": settings["lead_days"],
        "morning_ct": _ampm(settings["morning_start_ct"]) + " CT",
        "events": portal_rows(settings, moment, sent),
        "recent": list(reversed(state.get("last") or []))[:8],
        "updated_at": state.get("updated_at"),
        "note": "Alert only. No live or paper orders.",
    }


def public_block() -> dict[str, Any]:
    try:
        return build_block()
    except Exception as exc:  # noqa: BLE001
        logger.warning("spcx catalyst block failed: %s", exc)
        return {
            "ok": False,
            "label": LABEL,
            "alert_only": True,
            "orders": False,
            "orders_placed": 0,
            "events": [],
            "error": str(exc)[:200],
            "note": "SPCX catalyst timeline unavailable.",
        }


_worker_started = False
_worker_lock = threading.Lock()


def _sleep_for(moment: datetime) -> float:
    local = _ct(moment)
    if dtime(6, 0) <= local.time() <= dtime(20, 30):
        return POLL_SEC
    return QUIET_POLL_SEC


def _worker_loop(config_path: str | None) -> None:
    logger.info("SPCX catalyst timeline started (alert only, Central Time reminders)")
    while True:
        started = time.monotonic()
        try:
            run_pass(config_path=config_path)
        except Exception as exc:  # noqa: BLE001
            logger.exception("spcx catalyst pass failed: %s", exc)
        pause = _sleep_for(datetime.now(timezone.utc))
        time.sleep(max(5.0, pause - (time.monotonic() - started)))


def timeline_enabled(config_path: str | None = None) -> bool:
    if not _env_flag("SPCX_CATALYST_LOOP", True):
        return False
    try:
        return bool(load_settings(config_path=config_path)["enabled"])
    except Exception:  # noqa: BLE001
        return False


def start_spcx_catalyst_worker(config_path: str | None = None) -> bool:
    """Start the reminder loop once per process. Pages / offline export never starts it."""
    global _worker_started
    if _env_flag("SIGNAL_DESK_OFFLINE", False):
        return False
    if not timeline_enabled(config_path):
        logger.info("SPCX catalyst timeline off (spcx_catalyst.enabled or SPCX_CATALYST_LOOP=0)")
        return False
    with _worker_lock:
        if _worker_started:
            return False
        _worker_started = True
    threading.Thread(
        target=_worker_loop,
        args=(config_path,),
        name="spcx-catalyst",
        daemon=True,
    ).start()
    return True
