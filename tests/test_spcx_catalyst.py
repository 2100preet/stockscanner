"""SPCX / SpaceX catalyst timeline: alert only, Central Time reminders, editable dates."""
from __future__ import annotations

import ast
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from odte_scanner.config import load_config
from odte_scanner.news import spcx_catalyst as S
from odte_scanner.ui import PAGE

CT = ZoneInfo("America/Chicago")

IDS = (
    "starship_flight_16",
    "jobs_inflation_jan",
    "starship_florida",
    "fed_jan",
    "anthropic_exit",
    "jobs_inflation_feb",
    "q4_earnings",
    "lockup_ext_1",
    "lockup_ext_2",
    "lockup_ext_3",
    "lockup_ext_4",
    "musk_lockup",
    "lockup_last",
)


def _at(day: str, hh: int, mm: int) -> datetime:
    y, m, d = (int(p) for p in day.split("-"))
    return datetime(y, m, d, hh, mm, tzinfo=CT)


def _send(bucket):
    return lambda text: bucket.append(text) or {"ok": True}


def _events():
    return load_config()["actions"]["spcx_catalyst"]["events"]


def _event(event_id: str) -> dict:
    return next(row for row in _events() if row["id"] == event_id)


def test_module_never_imports_a_broker_or_places_orders():
    tree = ast.parse(Path(S.__file__).read_text(encoding="utf-8"))
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            mods.add(node.module or "")
    assert not any("webull" in name or "auto_trader" in name or "broker" in name for name in mods)
    source = Path(S.__file__).read_text(encoding="utf-8")
    assert "Sure Winner" not in source
    assert "place_order" not in source


def test_shipped_timeline_covers_every_image_row():
    block = S.build_block(now=_at("2026-12-17", 16, 30))
    assert block["alert_only"] is True and block["orders"] is False and block["orders_placed"] == 0
    rows = block["events"]
    assert [row["id"] for row in rows] == list(IDS)
    by_id = {row["id"]: row for row in rows}

    flight = by_id["starship_flight_16"]
    assert flight["occurrences"] == ["2026-12-20"]
    assert date(2026, 12, 20).weekday() == 6  # Sunday, as on the card
    assert flight["pressure"] == "EVENT RISK" and flight["risk"] == "HIGH"
    assert flight["estimated"] is False and "4:00 PM ET" in flight["when_label"]
    assert "FAA" in flight["detail"] and "Dec 21" in flight["detail"]

    jan_macro = by_id["jobs_inflation_jan"]
    assert jan_macro["occurrences"] == ["2027-01-08", "2027-01-13"]
    assert jan_macro["pressure"] == "EVENT RISK" and jan_macro["risk"] == "MODERATE"
    feb_macro = by_id["jobs_inflation_feb"]
    assert feb_macro["occurrences"] == ["2027-02-05", "2027-02-11"]

    florida = by_id["starship_florida"]
    assert florida["estimated"] and florida["target"] and florida["pressure"] == "MILESTONE"
    assert florida["risk"] == "MODERATE" and "ESTIMATED" in florida["when_text"] and "TARGET" in florida["when_text"]
    assert florida["occurrences"] == ["2027-01-04"]

    fed = by_id["fed_jan"]
    assert fed["occurrences"] == ["2027-01-27"] and fed["risk"] == "HIGH" and fed["estimated"] is False

    anthropic = by_id["anthropic_exit"]
    assert anthropic["estimated"] and anthropic["risk"] == "HIGH" and "90 days" in anthropic["detail"]
    assert "2026-" not in " ".join(anthropic["occurrences"])

    earnings = by_id["q4_earnings"]
    assert earnings["estimated"] and earnings["risk"] == "HIGH" and earnings["occurrences"] == ["2027-02-01"]
    assert "no official date" in earnings["when_text"]
    assert "date not set" in earnings["detail"].lower() or "no date" in earnings["detail"].lower()

    first = by_id["lockup_ext_1"]
    assert first["estimated"] and first["occurrences"] == []
    assert first["supply_line"] == "+351.9M · +6% supply · 3.5 days of volume · 42% tradable"
    assert "date not set" in first["next_reminder"]
    assert by_id["lockup_ext_2"]["occurrences"] == ["2027-03-18"]
    assert by_id["lockup_ext_2"]["supply_line"] == "+176.0M · +3% supply · 1.8 days of volume · 44% tradable"
    assert by_id["lockup_ext_3"]["estimated"] and by_id["lockup_ext_3"]["occurrences"] == []
    assert "46% tradable" in by_id["lockup_ext_3"]["supply_line"]
    assert by_id["lockup_ext_4"]["occurrences"] == ["2027-05-17"]
    assert "48% tradable" in by_id["lockup_ext_4"]["supply_line"]

    musk = by_id["musk_lockup"]
    assert musk["occurrences"] == ["2027-06-14"]
    assert musk["risk"] == "VERY HIGH" and musk["pressure"] == "SUPPLY"
    assert musk["supply_line"] == "+6.75B · +104% supply · 67 days of volume · 97% tradable"

    last = by_id["lockup_last"]
    assert last["pressure"] == "LAST UNLOCK" and last["estimated"] and last["occurrences"] == []
    assert last["supply_line"] == "+351.9M · +3% supply · 3.5 days of volume · 100% tradable"

    assert "13.58B" in block["context_line"] and "5.4B" in block["context_line"]
    assert "40%" in block["context_line"] and "$2.0T" in block["context_line"]
    assert "not financial advice" in block["disclaimer"].lower()
    assert "maximums" in block["disclaimer"].lower()
    assert "locked" in block["legend"]
    raw = Path("config.yaml").read_text(encoding="utf-8")
    section = raw.split("spcx_catalyst:", 1)[1].split("power_hour_symbols:", 1)[0]
    assert "Sure Winner" not in section


def test_lead_and_morning_reminders_are_deduped_in_central_time(tmp_path):
    store = tmp_path / "sent.json"
    sent: list[str] = []
    lead = S.run_pass(_at("2026-12-17", 16, 30), store_path=store, send=_send(sent), telegram=True)
    assert lead["sent"] == 1 and lead["orders"] is False
    assert "Starship Flight 16" in sent[0]
    assert "Sun Dec 20, 2026, 4:00 PM ET (3:00 PM CT)" in sent[0]
    assert "3 days ahead" in sent[0] and "CT" in sent[0]
    assert "Pressure: EVENT RISK" in sent[0] and "Risk: HIGH" in sent[0]
    assert "ESTIMATED" not in sent[0]
    assert "alert only" in sent[0].lower() and "no orders" in sent[0].lower()
    assert "Sure Winner" not in sent[0]
    again = S.run_pass(_at("2026-12-17", 18, 0), store_path=store, send=_send(sent), telegram=True)
    assert again["sent"] == 0 and len(sent) == 1

    morning: list[str] = []
    out = S.run_pass(_at("2026-12-20", 8, 0), store_path=store, send=_send(morning), telegram=True)
    assert out["sent"] == 1 and "morning of the event" in morning[0]
    assert "4:00 PM ET" in morning[0]
    late = S.run_pass(_at("2026-12-20", 15, 30), store_path=tmp_path / "late.json", send=_send(morning), telegram=True)
    assert late["sent"] == 0 and len(morning) == 1


def test_each_jobs_date_reminds_on_its_own_and_stops_at_the_print(tmp_path):
    sent: list[str] = []
    store = tmp_path / "jobs.json"
    out = S.run_pass(_at("2027-01-05", 8, 0), store_path=store, send=_send(sent), telegram=True)
    assert out["sent"] == 1
    assert "Jan 8, 2027" in sent[0] and "8:30 AM ET (7:30 AM CT)" in sent[0]
    assert "Jan 13, 2027" not in sent[0]
    assert "Pressure: EVENT RISK" in sent[0] and "Risk: MODERATE" in sent[0]
    morning: list[str] = []
    assert S.run_pass(_at("2027-01-08", 7, 0), store_path=store, send=_send(morning), telegram=True)["sent"] == 1
    assert "morning of the event" in morning[0] and "Jan 8, 2027" in morning[0]
    assert S.run_pass(_at("2027-01-08", 7, 30), store_path=store, send=_send(morning), telegram=True)["sent"] == 0


def test_estimated_and_target_windows_stay_flagged(tmp_path):
    sent: list[str] = []
    out = S.run_pass(_at("2027-01-01", 8, 0), store_path=tmp_path / "win.json", send=_send(sent), telegram=True)
    assert out["sent"] == 2
    florida = next(text for text in sent if "First Starship from Florida" in text)
    anthropic = next(text for text in sent if "Anthropic" in text)
    assert "ESTIMATED" in florida and "TARGET" in florida and "no official date" in florida
    assert "not an official date" in florida
    assert "Pressure: MILESTONE" in florida and "Risk: MODERATE" in florida
    assert "4:00 PM" not in florida
    assert "ESTIMATED" in anthropic and "no official date" in anthropic
    assert "Pressure: EVENT RISK" in anthropic and "Risk: HIGH" in anthropic
    assert "TARGET" not in anthropic
    assert all("Sure Winner" not in text for text in sent)


def test_earnings_window_does_not_invent_the_lockup_date(tmp_path):
    sent: list[str] = []
    out = S.run_pass(_at("2027-02-01", 8, 0), store_path=tmp_path / "earn.json", send=_send(sent), telegram=True)
    assert out["sent"] == 1
    assert "Q4 + full-year earnings" in sent[0]
    assert "ESTIMATED" in sent[0] and "no official date" in sent[0]
    assert "Extended lockup" not in sent[0]


def test_saving_an_earnings_date_schedules_the_relative_lockup(tmp_path):
    cfg = load_config()
    events = cfg["actions"]["spcx_catalyst"]["events"]
    q4 = next(row for row in events if row["id"] == "q4_earnings")
    q4["dates"] = ["2027-02-18"]
    q4["estimated"] = False
    q4["window_start"] = None
    before: list[str] = []
    quiet = S.run_pass(
        _at("2027-02-14", 8, 0), cfg=cfg, store_path=tmp_path / "before.json", send=_send(before), telegram=True
    )
    assert quiet["sent"] == 0 and before == []
    sent: list[str] = []
    out = S.run_pass(
        _at("2027-02-17", 8, 0), cfg=cfg, store_path=tmp_path / "after.json", send=_send(sent), telegram=True
    )
    assert out["sent"] == 2
    lockup = next(text for text in sent if "Extended lockup release 1" in text)
    assert "Feb 20, 2027" in lockup and "ESTIMATED" in lockup
    assert "2 days after Q4 earnings" in lockup
    assert "Pressure: SUPPLY" in lockup and "Risk: MODERATE" in lockup
    assert "+351.9M · +6% supply · 3.5 days of volume · 42% tradable" in lockup
    assert "maximums, not sales" in lockup
    earnings = next(text for text in sent if "Q4 + full-year earnings" in text)
    assert "ESTIMATED" not in earnings and "Feb 18, 2027" in earnings


def test_anchor_date_and_lead_days_are_editable(tmp_path):
    cfg = load_config()
    section = cfg["actions"]["spcx_catalyst"]
    section["lead_days"] = 1
    sent: list[str] = []
    assert S.run_pass(
        _at("2026-12-17", 16, 30), cfg=cfg, store_path=tmp_path / "lead.json", send=_send(sent), telegram=True
    )["sent"] == 0

    fresh = load_config()
    third = next(row for row in fresh["actions"]["spcx_catalyst"]["events"] if row["id"] == "lockup_ext_3")
    third["anchor_date"] = "2027-05-06"
    msgs: list[str] = []
    out = S.run_pass(
        _at("2027-05-04", 8, 0), cfg=fresh, store_path=tmp_path / "q1.json", send=_send(msgs), telegram=True
    )
    assert out["sent"] == 1
    assert "Extended lockup release 3" in msgs[0]
    assert "May 7, 2027" in msgs[0] and "ESTIMATED" in msgs[0]
    assert "+351.9M · +6% supply · 3.5 days of volume · 46% tradable" in msgs[0]
    assert "After Q1 results" in msgs[0]


def test_musk_lockup_and_last_unlock_supply(tmp_path):
    sent: list[str] = []
    out = S.run_pass(_at("2027-06-11", 9, 0), store_path=tmp_path / "musk.json", send=_send(sent), telegram=True)
    assert out["sent"] == 1
    assert "Elon Musk's lockup ends" in sent[0]
    assert "Jun 14, 2027" in sent[0]
    assert "Pressure: SUPPLY" in sent[0] and "Risk: VERY HIGH" in sent[0]
    assert "+6.75B · +104% supply · 67 days of volume · 97% tradable" in sent[0]
    assert "time not set" in sent[0]

    cfg = load_config()
    last = next(row for row in cfg["actions"]["spcx_catalyst"]["events"] if row["id"] == "lockup_last")
    last["dates"] = ["2027-08-20"]
    last["estimated"] = False
    msgs: list[str] = []
    morning = S.run_pass(
        _at("2027-08-20", 8, 0), cfg=cfg, store_path=tmp_path / "last.json", send=_send(msgs), telegram=True
    )
    assert morning["sent"] == 1
    assert "Last lockup release" in msgs[0]
    assert "Pressure: LAST UNLOCK" in msgs[0]
    assert "+351.9M · +3% supply · 3.5 days of volume · 100% tradable" in msgs[0]
    assert "ESTIMATED" not in msgs[0]


def test_telegram_off_does_not_consume_the_reminder(tmp_path):
    store = tmp_path / "off.json"
    skipped: list[str] = []
    quiet = S.run_pass(_at("2026-12-17", 16, 30), store_path=store, send=_send(skipped), telegram=False)
    assert quiet["sent"] == 0 and skipped == []
    assert S.read_state(store)["sent"] == []
    sent: list[str] = []
    assert S.run_pass(_at("2026-12-17", 16, 45), store_path=store, send=_send(sent), telegram=True)["sent"] == 1
    failed: list[str] = []
    other = tmp_path / "fail.json"
    boom = lambda text: failed.append(text) or {"ok": False, "error": "down"}
    assert S.run_pass(_at("2026-12-17", 16, 30), store_path=other, send=boom, telegram=True)["sent"] == 0
    assert failed and S.run_pass(_at("2026-12-17", 17, 0), store_path=other, send=boom, telegram=True)["sent"] == 0
    assert len(failed) == 1


def test_worker_stays_off_offline_and_portal_hooks_exist(monkeypatch):
    monkeypatch.setenv("SIGNAL_DESK_OFFLINE", "1")
    S._worker_started = False
    assert S.start_spcx_catalyst_worker() is False
    monkeypatch.delenv("SIGNAL_DESK_OFFLINE", raising=False)
    monkeypatch.setenv("SPCX_CATALYST_LOOP", "0")
    assert S.start_spcx_catalyst_worker() is False
    assert S._worker_started is False
    assert "start_spcx_catalyst_worker" in Path("odte_scanner/live_desk.py").read_text(encoding="utf-8")
    assert 'id="spcxCatalystBanner"' in PAGE
    assert "function renderSpcxCatalyst" in PAGE
    assert "renderSpcxCatalyst();" in PAGE
    block = S.public_block()
    assert block["orders"] is False and len(block["events"]) == 13
