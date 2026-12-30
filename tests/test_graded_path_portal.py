"""Graded Path portal APIs stay read-only and alert-only."""

from __future__ import annotations

from odte_scanner.ui import PAGE, create_app


def test_api_graded_path_is_read_only_and_alert_only():
    app = create_app()
    client = app.test_client()
    res = client.get("/api/graded_path")
    assert res.status_code == 200
    data = res.get_json()
    assert data["alert_only"] is True
    assert data["orders"] is False
    assert data["paper"] is True
    assert "never places live orders" in (data.get("note") or "").lower() or "Never places live orders" in PAGE


def test_api_graded_path_check_is_dry_run(monkeypatch):
    app = create_app()
    client = app.test_client()

    def fake_check(**kwargs):
        return {
            "ok": True,
            "alert_only": True,
            "orders": False,
            "paper": True,
            "check": {"ok": True, "dry_run": True, "cards": 0},
            "latest": {},
            "note": "ALERT-ONLY / paper. Never places live orders.",
        }

    monkeypatch.setattr("odte_scanner.signals.graded_path_board.portal_check", fake_check)
    res = client.get("/api/graded_path/check")
    assert res.status_code == 200
    data = res.get_json()
    assert data["check"]["dry_run"] is True
    assert data["orders"] is False
