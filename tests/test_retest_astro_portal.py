"""Retest + Astro portal: alert-only tab, snapshot block, read-only APIs."""
from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

os.environ.setdefault("ASTRO_EPHEMERIS_DIR", str(Path.home() / ".cache" / "odte_scanner" / "skyfield"))

import pandas as pd

from odte_scanner.signals import retest_astro as RA
from odte_scanner.ui import PAGE, create_app

FIX = Path(__file__).resolve().parent / "fixtures"


def _market() -> pd.DataFrame:
    spy = json.loads((FIX / "tradier_SPY.json").read_text())["history"]["day"]
    vix = json.loads((FIX / "tradier_VIX.json").read_text())["history"]["day"]
    return RA.merge_spy_vix(spy, vix)


def test_portal_page_has_alert_only_retest_tab_and_banner():
    assert 'data-tab="retestastro"' in PAGE
    assert 'id="tab-retestastro"' in PAGE
    assert 'id="retestAstroBanner"' in PAGE
    assert "function renderRetestAstro" in PAGE
    assert "Alert-Only" in PAGE or "alert only" in PAGE
    assert "2:45 PM CT" in PAGE
    assert "Never places orders" in PAGE or "never places orders" in PAGE
    assert "house-money runner" in PAGE
    assert "retest-astro-card" in PAGE
    assert "pulse-banner.retest-astro" in PAGE
    assert "/api/retest_astro/check" in PAGE
    assert "JupBenefic" in PAGE and "StrongBull" in PAGE
    assert "Tier 2 Go Big" in PAGE and "Tier 1 Standard" in PAGE


def test_public_block_reads_latest_and_history(tmp_path: Path):
    latest = {
        "date": "2026-12-16",
        "DB": True,
        "F2": True,
        "tier": 2,
        "alert": True,
        "close": 696.15,
        "vix": 23.77,
        "L": 680.0,
        "stop": 680.0,
        "JupBenefic": True,
        "StrongBull": True,
        "AstroBoost": True,
        "jb_desc": "Sun trine Jupiter",
        "s1": 2.49,
        "s2": 2.92,
        "size_cap": 0.03,
        "below_ema200": False,
        "setup": "Strict double-bottom",
    }
    log = tmp_path / "log.jsonl"
    latest_file = tmp_path / "latest.json"
    latest_file.write_text(json.dumps(latest))
    log.write_text(json.dumps({**latest, "logged_at": "2026-12-16T20:45:00+00:00"}) + "\n")
    block = RA.public_block(log_file=log, latest_file=latest_file, state_file=tmp_path / "state.json")
    assert block["alert_only"] is True
    assert block["orders"] is False
    assert block["tier_label"] == "Tier 2 Go Big"
    assert block["size_label"] == "3.0%"
    assert block["latest"]["JupBenefic"] is True
    assert block["history"][0]["date"] == "2026-12-16"
    assert "never places orders" in block["note"].lower()


def test_public_block_caps_tier2_size_below_200_ema(tmp_path: Path):
    latest_file = tmp_path / "latest.json"
    latest_file.write_text(json.dumps({
        "date": "2022-04-25",
        "tier": 2,
        "size_cap": 0.015,
        "below_ema200": True,
        "close": 427.0,
        "vix": 30.0,
    }))
    block = RA.public_block(log_file=tmp_path / "missing.jsonl", latest_file=latest_file)
    assert block["tier_label"] == "Tier 2 Go Big"
    assert "1.5%" in block["size_label"]
    assert "200EMA" in block["size_label"]


def test_api_retest_astro_is_read_only_and_alert_only(tmp_path: Path, monkeypatch):
    latest = tmp_path / "latest.json"
    log = tmp_path / "log.jsonl"
    latest.write_text(json.dumps({
        "date": "2026-12-16",
        "tier": 2,
        "alert": True,
        "close": 696.15,
        "vix": 23.77,
        "JupBenefic": True,
        "StrongBull": True,
        "size_cap": 0.03,
        "below_ema200": False,
    }))
    log.write_text(json.dumps({"date": "2026-12-16", "tier": 2, "alert": True}) + "\n")
    monkeypatch.setenv("RETEST_ASTRO_LATEST_PATH", str(latest))
    monkeypatch.setenv("RETEST_ASTRO_LOG_PATH", str(log))
    client = create_app().test_client()
    res = client.get("/api/retest_astro")
    assert res.status_code == 200
    body = res.get_json()
    assert body["alert_only"] is True
    assert body["orders"] is False
    assert body["latest"]["date"] == "2026-12-16"
    assert body["tier_label"] == "Tier 2 Go Big"
    home = client.get("/")
    assert home.status_code == 200
    html = home.get_data(as_text=True)
    assert "Retest + Astro" in html
    assert "alert only" in html


def test_dry_run_check_endpoint_never_sends_or_orders(monkeypatch, tmp_path: Path):
    sent = []
    monkeypatch.setattr(
        "odte_scanner.alerts.telegram.send_telegram_text",
        lambda text, **k: sent.append(text) or {"ok": True},
    )
    market = _market()
    real_check = RA.portal_check

    def fake_check(**kwargs):
        return real_check(
            today=date(2026, 12, 16),
            frame=market,
            state_file=tmp_path / "state.json",
            log_file=tmp_path / "log.jsonl",
            latest_file=tmp_path / "latest.json",
        )

    monkeypatch.setattr("odte_scanner.signals.retest_astro.portal_check", fake_check)
    client = create_app().test_client()
    res = client.get("/api/retest_astro/check")
    assert res.status_code == 200
    body = res.get_json()
    assert body["alert_only"] is True
    assert body["orders"] is False
    assert body["check"]["dry_run"] is True
    assert body["check"]["ok"] is True
    assert body["latest"]["date"] == "2026-12-16"
    assert body["latest"]["tier"] == 2
    assert sent == []
    assert not (tmp_path / "state.json").exists()


def test_portal_modules_do_not_import_order_placement():
    import ast

    paths = [
        Path(RA.__file__),
        Path(__file__).resolve().parents[1] / "odte_scanner" / "ui.py",
    ]
    src = Path(RA.__file__).read_text()
    tree = ast.parse(src)
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            mods.add(node.module or "")
    blob = " ".join(mods).lower()
    assert "webull" not in blob
    assert "auto_trader" not in blob
    ui_src = paths[1].read_text()
    assert '@app.get("/api/retest_astro")' in ui_src
    assert '@app.get("/api/retest_astro/check")' in ui_src
    assert '@app.post("/api/retest_astro' not in ui_src
