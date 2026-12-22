"""SPX Trap + EQH scalp: trap, equal highs, alert-only guardrails."""
from __future__ import annotations

import ast
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from odte_scanner.signals import spx_trap_eqh as TE

CT = ZoneInfo("America/Chicago")
FIX = Path(__file__).resolve().parent / "fixtures"
ROOT = Path(__file__).resolve().parents[1]


def _dec22() -> list[dict]:
    return list(json.loads((FIX / "spx_1m_2026_12_22.json").read_text())["bars"])


def _bar(ts: str, o: float, h: float, l: float, c: float) -> dict:
    return {"t": ts, "o": o, "h": h, "l": l, "c": c}


def test_dec22_trap_higher_low_and_eqh_match_owner_example():
    now = datetime(2026, 12, 22, 12, 5, tzinfo=CT)
    result = TE.evaluate_bars(_dec22(), day=date(2026, 12, 22), now=now, source="fixture")
    trap = result["trap"]
    assert trap["detected"] is True
    assert trap["trap_low"] == 7277.36
    assert trap["support_low"] == 7279.1
    assert "11:35 AM CT" in trap["reclaim_time"]
    hl = result["first_higher_low"]
    assert hl["confirm_close"] == 7295.38
    assert "12:00 PM CT" in hl["confirmed_time"]
    assert result["setup"] is True
    assert result["entry"] == 7295.38
    assert result["target"] == 7319.7
    assert result["target_eqh"]["touches"] >= 3
    assert result["poc_used"] is False
    assert result["alert_only"] is True
    assert result["orders"] is False
    assert result["stop"] < result["entry"]
    assert result["stop_trap"] < trap["trap_low"]
    assert "no edge over random entries" in result["backtest_note"]
    assert "1-minute equal highs" in result["backtest_note"]


def test_dec22_time_exit_after_sixty_minutes_target_not_taken():
    now = datetime(2026, 12, 22, 13, 10, tzinfo=CT)
    result = TE.evaluate_bars(_dec22(), day=date(2026, 12, 22), now=now, source="fixture")
    assert result["setup"] is True
    assert result["target"] == 7319.7
    assert result["outcome"]["status"] == "time_exit"
    assert result["outcome"]["mfe"] >= 22.0  # 12:45 spike to 7317.72
    assert result["status"] == "time_exit"


def test_eqh_requires_pullback_and_two_point_tolerance():
    day = datetime(2026, 12, 22, 10, 0, tzinfo=CT)
    bars = []
    px = 7308.0
    for i in range(40):
        t = day + timedelta(minutes=i)
        bars.append({"t": t, "o": px, "h": px + 0.3, "l": px - 0.3, "c": px})
    # Two highs 0.3 apart but only a 0.8 pullback: not EQH.
    bars[10].update({"h": 7310.0, "l": 7308.8, "c": 7309.4})
    bars[11].update({"h": 7309.5, "l": 7309.2, "c": 7309.3})
    bars[12].update({"h": 7309.4, "l": 7309.2, "c": 7309.3})
    bars[13].update({"h": 7309.6, "l": 7309.2, "c": 7309.4})
    bars[14].update({"h": 7310.3, "l": 7309.1, "c": 7309.8})
    clusters = TE.find_eqh_clusters(TE.normalize_bars(bars))
    assert clusters == []
    # Real pullback of 4 points between equal highs.
    bars[12]["l"] = 7306.0
    clusters = TE.find_eqh_clusters(TE.normalize_bars(bars))
    assert clusters
    assert abs(clusters[0]["level"] - 7310.3) < 0.05


def test_prefers_significant_eqh_over_nearest_minor_cluster():
    clusters = [
        {"level": 7302.0, "significance": 10, "untaken": True, "in_reach": True, "overhead": True},
        {"level": 7319.7, "significance": 40, "untaken": True, "in_reach": True, "overhead": True},
    ]
    picked = TE.pick_eqh_target(clusters)
    assert picked["level"] == 7319.7


def test_poc_is_never_an_entry_trigger():
    src = Path(TE.__file__).read_text()
    assert "poc_used" in src
    assert "volume-profile reclaim is not an entry trigger" in src.lower() or "POC" in src
    now = datetime(2026, 12, 22, 12, 5, tzinfo=CT)
    result = TE.evaluate_bars(_dec22(), day=date(2026, 12, 22), now=now, source="fixture")
    assert result["poc_used"] is False
    assert "POC" in result["poc_note"]


def test_alert_text_is_alert_only_and_places_no_orders():
    now = datetime(2026, 12, 22, 12, 5, tzinfo=CT)
    result = TE.evaluate_bars(_dec22(), day=date(2026, 12, 22), now=now, source="fixture")
    text = TE.format_alert(result, kind="entry")
    assert "ALERT-ONLY" in text
    assert "no orders" in text.lower()
    assert "SPX stays alert-only" in text
    assert "SPXW" in text
    assert "Not financial advice" in text


def test_dry_run_does_not_send_or_write_live_log(tmp_path: Path):
    sent: list[str] = []
    now = datetime(2026, 12, 22, 12, 5, tzinfo=CT)
    result = TE.run_scan(
        today=date(2026, 12, 22),
        dry_run=True,
        send=lambda text: sent.append(text) or {"ok": True},
        bars=_dec22(),
        source="fixture",
        now=now,
        state_file=tmp_path / "state.json",
        log_file=tmp_path / "log.jsonl",
        latest_file=tmp_path / "latest.json",
        force_daily=True,
    )
    assert result["setup"] is True
    assert sent == []
    assert not (tmp_path / "log.jsonl").exists()
    assert not (tmp_path / "state.json").exists()
    latest = json.loads((tmp_path / "latest.json").read_text())
    assert latest["alert_only"] is True
    assert latest["orders"] is False


def test_live_scan_logs_entry_and_outcome_without_orders(tmp_path: Path):
    sent: list[str] = []
    now = datetime(2026, 12, 22, 13, 10, tzinfo=CT)
    result = TE.run_scan(
        today=date(2026, 12, 22),
        dry_run=False,
        send=lambda text: sent.append(text) or {"ok": True},
        bars=_dec22(),
        source="fixture",
        now=now,
        state_file=tmp_path / "state.json",
        log_file=tmp_path / "log.jsonl",
        latest_file=tmp_path / "latest.json",
    )
    assert result["orders"] is False
    kinds = {row["kind"] for row in result["alerts_sent"]}
    assert "entry" in kinds
    assert "outcome" in kinds
    assert sent
    assert all("ALERT-ONLY" in msg for msg in sent)
    log = (tmp_path / "log.jsonl").read_text().strip().splitlines()
    assert log
    row = json.loads(log[0])
    assert row["alert_only"] is True and row["orders"] is False


def test_no_order_placement_imports():
    path = ROOT / "odte_scanner" / "signals" / "spx_trap_eqh.py"
    tree = ast.parse(path.read_text())
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            mods.add(node.module or "")
    blob = " ".join(sorted(mods)).lower()
    for marker in TE.FORBIDDEN_IMPORT_MARKERS:
        assert marker not in blob, f"imports {marker}"


def test_score_outcome_target_and_stop():
    start = datetime(2026, 12, 22, 12, 5, tzinfo=CT)
    bars = [
        {"t": start + timedelta(minutes=1), "o": 7295, "h": 7298, "l": 7294, "c": 7297},
        {"t": start + timedelta(minutes=2), "o": 7297, "h": 7320, "l": 7296, "c": 7318},
    ]
    hit = TE.score_outcome(bars, entry_ct=start, entry=7295.38, target=7319.7, stop=7288.93)
    assert hit["status"] == "target_hit"
    bars[1] = {"t": start + timedelta(minutes=2), "o": 7297, "h": 7298, "l": 7288.0, "c": 7289}
    stopped = TE.score_outcome(bars, entry_ct=start, entry=7295.38, target=7319.7, stop=7288.93)
    assert stopped["status"] == "stopped"
