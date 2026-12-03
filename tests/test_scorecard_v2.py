"""Scoring v2: off-hours anchor, reference sanity, repeat alerts, stale SPX structures."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from odte_scanner.scorecard.evaluate import SCORING_METHOD, evaluate_outcome
from odte_scanner.scorecard.ledger import EVAL_EVENT, SIGNAL_EVENT, append_event
from odte_scanner.scorecard.service import (
    _latest_outcomes,
    _needs_eval,
    _resolve_stale_structures,
    fold,
    mark_repeats,
    observe_snapshot,
    structure_settlement,
)

NOW = datetime(2026, 10, 20, 20, 0, tzinfo=timezone.utc)


def _bars() -> list[dict]:
    rows = [
        ("2026-10-12", 100.0, 101.0, 102.0, 99.0),
        ("2026-10-13", 102.0, 103.0, 104.0, 100.0),
        ("2026-10-14", 103.0, 100.0, 101.0, 97.0),
        ("2026-10-15", 100.0, 104.0, 105.0, 100.0),
        ("2026-10-16", 104.0, 98.0, 104.0, 97.0),
        ("2026-10-19", 98.0, 110.0, 112.0, 99.0),
        ("2026-10-20", 110.0, 111.0, 112.0, 109.0),
    ]
    return [{"date": d, "open": o, "close": c, "high": h, "low": lo} for d, o, c, h, lo in rows]


def _signal(at: str, entry: float = 101.0, direction: str = "long") -> dict:
    return {"id": "x", "ticker": "NVDA", "direction": direction, "reference_entry": entry, "signaled_at": at}


@pytest.fixture
def ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("SCORECARD_LEDGER", str(path))
    monkeypatch.setenv("SCORECARD_EVAL_STAMP", str(tmp_path / "stamp"))
    monkeypatch.setenv("SCORECARD_EVAL", "1")
    return path


def test_after_close_signal_is_scored_from_the_next_session():
    # 3:10 PM CT on Oct 12, priced at the 101 close. v1 scored eod as a 0.0 move.
    out = evaluate_outcome(_signal("2026-10-12T20:10:00+00:00"), _bars(), now=NOW)
    assert out["method"] == SCORING_METHOD
    assert out["anchor"] == "2026-10-13"
    assert out["eod"]["session"] == "2026-10-13"
    assert out["eod"]["return_pct"] == pytest.approx(1.98, abs=0.01)
    assert out["eod"]["win"] is True
    assert out["d1"]["session"] == "2026-10-14"


def test_regular_hours_signal_keeps_its_own_session():
    out = evaluate_outcome(_signal("2026-10-12T15:00:00+00:00", entry=100.0), _bars(), now=NOW)
    assert out["anchor"] == "2026-10-12"
    assert out["eod"]["return_pct"] == 1.0


def test_corrupt_reference_is_excluded_not_scored():
    # AMAT-style bad quote: reference 62 against a ~100 market.
    out = evaluate_outcome(_signal("2026-10-13T15:00:00+00:00", entry=62.0), _bars(), now=NOW)
    for key in ("eod", "d1", "d5"):
        assert out[key]["status"] == "excluded"
        assert out[key]["win"] is None
    assert "reference" in out["excluded_reason"]
    assert _needs_eval(out) is False


def test_old_method_outcomes_are_rescored_once():
    old = evaluate_outcome(_signal("2026-10-12T15:00:00+00:00"), _bars(), now=NOW)
    old.pop("method")
    assert _needs_eval(old) is True
    fresh = evaluate_outcome(_signal("2026-10-12T15:00:00+00:00"), _bars(), now=NOW)
    assert _needs_eval(fresh) is False


def test_repeat_alerts_on_one_contract_count_once():
    rows = [
        {"id": "a", "signal_type": "Gold Setup", "contract": "NVDA261016C00100000", "direction": "long",
         "signaled_at": "2026-10-12T15:00:00+00:00"},
        {"id": "b", "signal_type": "Gold Setup", "contract": "NVDA261016C00100000", "direction": "long",
         "signaled_at": "2026-10-13T15:00:00+00:00"},
        {"id": "c", "signal_type": "Golden Flow", "contract": "NVDA261016C00100000", "direction": "long",
         "signaled_at": "2026-10-13T15:00:00+00:00"},
    ]
    assert mark_repeats(rows) == 1
    by_id = {row["id"]: row for row in rows}
    assert by_id["b"]["repeat_of"] == "a"
    assert by_id["a"]["repeat_of"] is None
    assert by_id["c"]["repeat_of"] is None


def test_summary_excludes_repeats(ledger: Path):
    def gold(at: str) -> dict:
        return {
            "symbol": "NVDA", "right": "C", "confidence_tier": "MAX", "ask": 1.25, "spot": 100.0,
            "contract": "NVDA261016C00100000", "expiry": "2026-10-16", "strike": 100,
            "signaled_at": at, "day_cst": at[:10], "pick_key": "NVDA|C|100",
        }

    observe_snapshot(now=NOW, fetch_bars=lambda _s: _bars(), sure_winners={"winners": [gold("2026-10-12T15:00:00+00:00")]})
    view = observe_snapshot(
        now=NOW, fetch_bars=lambda _s: _bars(), sure_winners={"winners": [gold("2026-10-13T15:00:00+00:00")]}
    )
    summary = view["summary"]
    assert summary["count_with_repeats"] == 2
    assert summary["repeats_excluded"] == 1
    assert summary["count"] == 1
    assert summary["horizons"]["eod"]["settled"] == 1


def _structure(events: list, *, legs: list, entry: float, direction: str, expiry: str = "2026-10-27") -> str:
    payload = {
        "id": f"spx-{len(events)}", "ticker": "SPX", "reference_basis": "structure", "signal_type": "SPX Test",
        "strategy": "test", "direction": direction, "legs": legs, "reference_entry": entry,
        "max_loss": 500.0, "expiry": expiry, "day": expiry, "signaled_at": f"{expiry}T15:00:00+00:00", "v": 1,
    }
    append_event(events, SIGNAL_EVENT, payload)
    append_event(events, EVAL_EVENT, {"v": 1, "signal_id": payload["id"], "as_of": "x",
                                      "outcome": {"status": "open", "kind": "structure", "pnl": 0.0}})
    return payload["id"]


def test_structure_settlement_debit_and_credit():
    call = {"legs": [{"right": "C", "side": "long", "strike": 7720.0}], "reference_entry": 2.35,
            "direction": "debit", "max_loss": 235.0}
    assert structure_settlement(call, 7700.0)["pnl"] == -235.0
    assert structure_settlement(call, 7730.0)["pnl"] == pytest.approx(765.0)
    spread = {"legs": [{"right": "P", "side": "short", "strike": 7700.0},
                       {"right": "P", "side": "long", "strike": 7690.0}],
              "reference_entry": 3.0, "direction": "credit", "max_loss": 700.0}
    assert structure_settlement(spread, 7750.0)["pnl"] == 300.0
    assert structure_settlement(spread, 7600.0)["pnl"] == -700.0


def test_stale_structures_close_after_expiry_only():
    events: list = []
    old = _structure(events, legs=[{"right": "C", "side": "long", "strike": 7720.0}], entry=2.35, direction="debit")
    live = _structure(events, legs=[{"right": "C", "side": "long", "strike": 7720.0}], entry=2.35,
                      direction="debit", expiry="2026-11-02")
    spx = [{"date": "2026-10-27", "open": 7700, "close": 7730.0, "high": 7740, "low": 7690}]
    now = datetime(2026, 11, 2, 16, 0, tzinfo=timezone.utc)  # Nov 2 mid-session
    assert _resolve_stale_structures(events, now=now, fetch_bars=lambda _s: spx) == 1
    latest = _latest_outcomes(events)
    assert latest[old]["status"] == "closed"
    assert latest[old]["exit_reason"] == "expiry_settlement"
    assert latest[old]["win"] is True
    assert latest[live]["status"] == "open"
    # Idempotent: nothing more to close.
    assert _resolve_stale_structures(events, now=now, fetch_bars=lambda _s: spx) == 0
    view = fold(events)
    assert view is not None


def test_missing_reference_is_excluded_not_pending_forever():
    out = evaluate_outcome(_signal("2026-10-13T15:00:00+00:00", entry=None), _bars(), now=NOW)  # type: ignore[arg-type]
    assert out["eod"]["status"] == "excluded"
    assert out["excluded_reason"] == "no reference price was recorded"
