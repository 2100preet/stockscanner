"""SPX Trap + EQH portal: alert-only tab, snapshot block, read-only APIs."""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from odte_scanner.signals import spx_trap_eqh as TE
from odte_scanner.ui import PAGE, create_app

CT = ZoneInfo("America/Chicago")
FIX = Path(__file__).resolve().parent / "fixtures"


def _dec22() -> list[dict]:
    return list(json.loads((FIX / "spx_1m_2026_12_22.json").read_text())["bars"])


def test_portal_page_has_alert_only_trap_eqh_tab_and_banner():
    assert 'data-tab="spxtrapeqh"' in PAGE
    assert 'id="tab-spxtrapeqh"' in PAGE
    assert 'id="spxTrapEqhBanner"' in PAGE
    assert "function renderSpxTrapEqh" in PAGE
    assert "ALERT-ONLY" in PAGE
    assert "Never places orders" in PAGE or "never places orders" in PAGE
    assert "spx-trap-eqh-card" in PAGE
    assert "pulse-banner.spx-trap-eqh" in PAGE
    assert "/api/spx_trap_eqh/check" in PAGE
    assert "Dec 2024 to Dec 2026" in PAGE
    assert "1-minute equal highs" in PAGE
    assert "volume-profile reclaim is not an entry trigger" in PAGE
    assert "EQH levels overhead" in PAGE
    assert "SPX stays alert-only" in PAGE


def test_public_block_reads_latest_and_history(tmp_path: Path):
    today = datetime.now(CT).date().isoformat()
    latest = {
        "date": "2026-12-22",
        "status": "time_exit",
        "price": 7318.07,
        "entry": 7295.38,
        "target": 7319.7,
        "stop": 7288.93,
        "alert_only": True,
        "orders": False,
        "trap": {"detected": True, "trap_low": 7277.36},
    }
    log = tmp_path / "log.jsonl"
    latest_file = tmp_path / "latest.json"
    latest_file.write_text(json.dumps(latest))
    log.write_text(json.dumps({
        "date": today,
        "kind": "entry",
        "time_ct": "12:05 PM CT",
        "alert_only": True,
        "orders": False,
        "dry_run": False,
    }) + "\n")
    block = TE.public_block(log_file=log, latest_file=latest_file, state_file=tmp_path / "state.json")
    assert block["alert_only"] is True
    assert block["orders"] is False
    assert block["latest"]["entry"] == 7295.38
    assert block["today_alerts"][0]["kind"] == "entry"
    assert "never places orders" in block["note"].lower()
    assert "unproven and alert-only" in block["backtest_note"]


def test_api_spx_trap_eqh_is_read_only_and_alert_only(tmp_path: Path, monkeypatch):
    latest = tmp_path / "latest.json"
    log = tmp_path / "log.jsonl"
    latest.write_text(json.dumps({
        "date": "2026-12-22",
        "status": "entry_open",
        "price": 7295.38,
        "entry": 7295.38,
        "target": 7319.7,
        "alert_only": True,
        "orders": False,
    }))
    log.write_text(json.dumps({"date": "2026-12-22", "kind": "entry", "dry_run": False}) + "\n")
    monkeypatch.setenv("SPX_TRAP_EQH_LATEST_PATH", str(latest))
    monkeypatch.setenv("SPX_TRAP_EQH_LOG_PATH", str(log))
    client = create_app().test_client()
    res = client.get("/api/spx_trap_eqh")
    assert res.status_code == 200
    body = res.get_json()
    assert body["alert_only"] is True
    assert body["orders"] is False
    assert body["latest"]["target"] == 7319.7
    home = client.get("/")
    assert home.status_code == 200
    html = home.get_data(as_text=True)
    assert "SPX Trap + EQH" in html
    assert "ALERT-ONLY" in html


def test_dry_run_check_endpoint_never_sends_or_orders(monkeypatch, tmp_path: Path):
    sent = []
    monkeypatch.setattr(
        "odte_scanner.alerts.telegram.send_telegram_text",
        lambda text, **k: sent.append(text) or {"ok": True},
    )
    bars = _dec22()
    real_check = TE.portal_check

    def fake_check(**kwargs):
        return real_check(
            today=date(2026, 12, 22),
            bars=bars,
            state_file=tmp_path / "state.json",
            log_file=tmp_path / "log.jsonl",
            latest_file=tmp_path / "latest.json",
        )

    monkeypatch.setattr("odte_scanner.signals.spx_trap_eqh.portal_check", fake_check)
    client = create_app().test_client()
    res = client.get("/api/spx_trap_eqh/check")
    assert res.status_code == 200
    body = res.get_json()
    assert body["alert_only"] is True
    assert body["orders"] is False
    assert body["check"]["dry_run"] is True
    assert body["check"]["ok"] is True
    assert body["latest"]["date"] == "2026-12-22"
    assert sent == []
    assert not (tmp_path / "state.json").exists()


def test_portal_modules_do_not_import_order_placement():
    mods = TE.module_imports(TE.__file__)
    blob = " ".join(sorted(mods)).lower()
    ui_src = (Path(__file__).resolve().parents[1] / "odte_scanner" / "ui.py").read_text()
    assert "webull" not in blob
    assert "auto_trader" not in blob
    assert '@app.get("/api/spx_trap_eqh")' in ui_src
    assert '@app.get("/api/spx_trap_eqh/check")' in ui_src
    assert '@app.post("/api/spx_trap_eqh' not in ui_src
