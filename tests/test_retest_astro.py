"""Retest + Astro swing scanner: 2018–26 replay, astro flags, alert-only guardrails."""
from __future__ import annotations

import ast
import json
import os
from datetime import date
from pathlib import Path

# Prefer a local smaller kernel when the developer already downloaded one.
os.environ.setdefault("ASTRO_EPHEMERIS_DIR", str(Path.home() / ".cache" / "odte_scanner" / "skyfield"))

import pandas as pd
import pytest

from odte_scanner.signals import retest_astro as RA

FIX = Path(__file__).resolve().parent / "fixtures"
ROOT = Path(__file__).resolve().parents[1]


def _bars(name: str) -> list[dict]:
    blob = json.loads((FIX / name).read_text())
    return list(blob["history"]["day"])


@pytest.fixture(scope="module")
def market() -> pd.DataFrame:
    return RA.merge_spy_vix(_bars("tradier_SPY.json"), _bars("tradier_VIX.json"))


@pytest.fixture(scope="module")
def replay(market: pd.DataFrame) -> pd.DataFrame:
    return RA.signal_frame(market)


@pytest.fixture(scope="module")
def expected() -> pd.DataFrame:
    df = pd.read_csv(FIX / "signal_trades.csv")
    df["date"] = pd.to_datetime(df["date"]).dt.date
    return df


def test_replay_matches_verified_signal_dates(replay: pd.DataFrame, expected: pd.DataFrame):
    db = {d for d, flag in zip(replay["date"], replay["DB"]) if flag}
    f2 = {d for d, flag in zip(replay["date"], replay["F2"]) if flag}
    union = db | f2
    exp_db = set(expected.loc[expected["DB"] == True, "date"])
    exp_f2 = set(expected.loc[expected["F2"] == True, "date"])
    exp_union = exp_db | exp_f2
    assert len(db) == 10
    assert len(f2) == 21
    assert len(union) == 22
    assert db == exp_db
    assert f2 == exp_f2
    assert union == exp_union


def test_2026_12_16_is_tier_2(market: pd.DataFrame):
    result = RA.evaluate_frame(market, date(2026, 12, 16), with_astro=True)
    assert result["DB"] is True
    assert result["F2"] is True
    assert result["AstroBoost"] is True
    assert result["tier"] == 2
    assert result["JupBenefic"] is True
    assert result["StrongBull"] is True


def test_astro_flags_match_verified_columns(expected: pd.DataFrame):
    mismatches = []
    for rec in expected.itertuples(index=False):
        flags = RA.astro_flags(rec.date)
        if bool(flags["JupBenefic"]) != bool(rec.JupBenefic):
            mismatches.append(("JupBenefic", rec.date, rec.JupBenefic, flags))
        if bool(flags["StrongBull"]) != bool(rec.StrongBull):
            mismatches.append(("StrongBull", rec.date, rec.StrongBull, flags))
        if bool(flags["AstroBoost"]) != bool(rec.AstroBoost):
            mismatches.append(("AstroBoost", rec.date, rec.AstroBoost, flags))
    assert mismatches == []


def test_cooldown_suppresses_same_setup_within_five_sessions(market: pd.DataFrame):
    replay = RA.signal_frame(market)
    f2_dates = [d for d, flag in zip(replay["date"], replay["F2"]) if flag]
    sessions = list(replay["date"])
    idx = {d: i for i, d in enumerate(sessions)}
    for a, b in zip(f2_dates, f2_dates[1:]):
        assert idx[b] - idx[a] > 5
    # 2022-05-17 F2 then 2022-05-23 DB is allowed: cooldown is per setup.
    assert date(2022, 5, 17) in set(f2_dates)
    db_dates = {d for d, flag in zip(replay["date"], replay["DB"]) if flag}
    assert date(2022, 5, 23) in db_dates


def test_tier2_size_cap_drops_to_tier1_below_200_ema(market: pd.DataFrame):
    result = RA.evaluate_frame(market, date(2022, 4, 25), with_astro=True)
    assert result["tier"] == 2
    assert result["below_ema200"] is True
    assert result["size_cap"] == pytest.approx(0.015)
    text = RA.format_alert(result, {"ask": 1.25})
    assert "SPY < 200EMA: use 1.5%" in text
    assert "1.5%" in text

    boosted = RA.evaluate_frame(market, date(2026, 12, 16), with_astro=True)
    assert boosted["tier"] == 2
    if not boosted["below_ema200"]:
        assert boosted["size_cap"] == pytest.approx(0.030)


def test_no_order_placement_imports():
    paths = [
        ROOT / "odte_scanner" / "signals" / "retest_astro.py",
        ROOT / "odte_scanner" / "astro" / "astro_report.py",
        ROOT / "odte_scanner" / "astro" / "__init__.py",
    ]
    forbidden = ("webull", "auto_trader", "sniper_live", "manual_stops", "place_stock", "place_option")
    for path in paths:
        tree = ast.parse(path.read_text())
        mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                mods.add(node.module or "")
        blob = " ".join(sorted(mods)).lower()
        for marker in forbidden:
            assert marker not in blob, f"{path.name} imports {marker}"


def test_dry_run_does_not_send_or_write_state(market: pd.DataFrame, tmp_path: Path, monkeypatch):
    sent: list[str] = []
    state = tmp_path / "state.json"
    log = tmp_path / "log.jsonl"
    latest = tmp_path / "latest.json"
    result = RA.run_scan(
        today=date(2026, 12, 16),
        dry_run=True,
        send=lambda text: sent.append(text) or {"ok": True},
        frame=market,
        state_path=state,
        log_path=log,
        latest_path=latest,
        provisional=False,
        skip_contract=True,
        contract={"ask": 2.5},
    )
    assert result["alert"] is True
    assert result["tier"] == 2
    assert sent == []
    assert not state.exists()
    assert "TIER 2 GO BIG" in result["message"]
    assert "alert only" in result["message"]


def test_first_green_requires_prior_day_not_green(market: pd.DataFrame):
    fg = RA.first_green(market)
    g = RA.green(market)
    assert bool(fg.iloc[0]) is False
    for i in range(1, min(40, len(market))):
        if bool(fg.iloc[i]):
            assert bool(g.iloc[i]) is True
            assert bool(g.iloc[i - 1]) is False


def test_smaller_ephemeris_is_configured():
    from odte_scanner.astro import astro_report as ar

    assert ar.EPH_NAME in {"de440.bsp", "de440s.bsp", "de421.bsp"}
    natal = ar.compute_natal()
    assert abs(natal["Sun"] - ar.NATAL_DE440["Sun"]) < 1e-4
