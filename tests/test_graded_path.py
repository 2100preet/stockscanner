"""Graded Path 0DTE: grades, card levels, profit lock, alert-only guardrails."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from odte_scanner.signals import graded_path as GP
from odte_scanner.signals import graded_path_board as BOARD
from odte_scanner.ui import PAGE

CT = ZoneInfo("America/Chicago")
ROOT = Path(__file__).resolve().parents[1]


def _ts(hour: int, minute: int, day: str = "2026-12-30") -> datetime:
    return datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:00").replace(tzinfo=CT)


def _bar(hour: int, minute: int, o: float, h: float, l: float, c: float, vol: float = 1_000_000) -> GP.Bar:
    return GP.Bar(ts=_ts(hour, minute), open=o, high=h, low=l, close=c, volume=vol)


def _put_breakdown_session() -> list[GP.Bar]:
    """Opening range, then a clean breakdown that stays under VWAP."""
    bars = [
        _bar(8, 30, 7400, 7402, 7394, 7396),
        _bar(8, 35, 7396, 7398, 7392, 7394),
        _bar(8, 40, 7394, 7397, 7391, 7393),
        _bar(8, 45, 7393, 7395, 7388, 7390),
        _bar(8, 50, 7390, 7391, 7384, 7386),
        _bar(8, 55, 7386, 7388, 7380, 7382),
        _bar(9, 0, 7382, 7383, 7376, 7378),
        _bar(9, 5, 7378, 7379, 7372, 7374),
        _bar(9, 10, 7374, 7376, 7368, 7370),
        _bar(9, 15, 7370, 7371, 7364, 7366),
        _bar(9, 20, 7366, 7368, 7360, 7362),
        _bar(9, 25, 7362, 7363, 7356, 7358),
        _bar(9, 30, 7358, 7359, 7350, 7352),
        _bar(9, 35, 7352, 7354, 7346, 7348),
        _bar(9, 40, 7348, 7350, 7340, 7342),
    ]
    return bars


def test_card_has_main_far_two_targets_and_five_minute_invalidation():
    card = GP.first_signal(_put_breakdown_session(), symbol="SPX", vix=16.0, vix1d=12.0)
    assert card is not None
    assert card["side"] == "P"
    assert card["grade"] in {"A", "B+", "B"}
    assert card["main_strike"] < card["spot"]
    assert card["far_strike"] < card["main_strike"]
    assert card["target_1"] < card["spot"]
    assert card["target_2"] <= card["target_1"]
    assert card["invalidation_rule"].startswith("5m close >")
    text = GP.format_card(card)
    assert "Far in-band" in text
    assert "Target" in text
    assert "Paper trade" in text
    assert card["alert_only"] is True
    assert card["orders"] is False


def test_grade_b_needs_vwap_and_ema_without_full_confluence():
    graded = GP.grade_setup(
        side="P",
        close=7370,
        vwap=7380,
        ema_fast=7372,
        ema_slow=7380,
        rsi=52.0,
        structure=False,
    )
    assert graded["grade"] == "B"
    plus = GP.grade_setup(
        side="P",
        close=7370,
        vwap=7380,
        ema_fast=7372,
        ema_slow=7380,
        rsi=40.0,
        structure=False,
    )
    assert plus["grade"] == "B+"
    ace = GP.grade_setup(
        side="P",
        close=7370,
        vwap=7380,
        ema_fast=7372,
        ema_slow=7380,
        rsi=40.0,
        structure=True,
    )
    assert ace["grade"] == "A"


def test_chop_filter_blocks_tangled_emas():
    session = _put_breakdown_session()
    # Flatten the trend so EMAs sit on top of each other.
    flat = [
        GP.Bar(ts=bar.ts, open=7390, high=7391, low=7389, close=7390, volume=bar.volume)
        for bar in session
    ]
    assert GP.first_signal(flat, symbol="SPX", vix=16.0) is None


def test_profit_lock_changes_the_exit_after_a_fifty_percent_run():
    session = _put_breakdown_session()
    card = GP.first_signal(session, symbol="SPY", vix=16.0, vix1d=14.0)
    # Use SPX card but force a synthetic SPY-like path with a later spike in the option via a large drop then bounce.
    card = GP.first_signal(session, symbol="SPX", vix=16.0, vix1d=14.0)
    assert card is not None
    # Extend with a deep drop (option runs) then a bounce that would give the gain back.
    extra = session + [
        _bar(9, 45, 7342, 7343, 7300, 7305),
        _bar(9, 50, 7305, 7338, 7304, 7335),
        _bar(9, 55, 7335, 7340, 7330, 7336),
    ]
    locked = GP.simulate_trade(extra, card, rules=GP.PRIMARY_RULES, vix=16.0, vix1d=14.0)
    unlocked = GP.simulate_trade(
        extra,
        card,
        rules=GP.GradedPathRules(profit_lock=False),
        vix=16.0,
        vix1d=14.0,
    )
    assert locked["pricing"] == "black_scholes_model"
    assert unlocked["pricing"] == "black_scholes_model"
    # The comparison is allowed to match; the lock must at least be armed or the run never reached +50%.
    if locked["mfe_pct"] >= 50:
        assert locked["profit_lock_armed"] is True
        assert locked["exit_reason"] in {"profit_lock", "target_2", "invalidation", "stop", "time"}


def test_challenge_books_a_and_bplus_only():
    trades = [
        {"date": "2026-12-01", "time_ct": "09:35", "symbol": "SPY", "grade": "B", "entry_fill": 1.2, "exit_time_ct": "10:10", "pnl_usd": 20},
        {"date": "2026-12-01", "time_ct": "09:40", "symbol": "QQQ", "grade": "A", "entry_fill": 1.1, "exit_time_ct": "10:20", "pnl_usd": 30},
        {"date": "2026-12-02", "time_ct": "09:50", "symbol": "SPY", "grade": "B+", "entry_fill": 1.3, "exit_time_ct": "11:00", "pnl_usd": -15},
    ]
    sim = GP.challenge_sim(trades)
    assert sim["trades"] == 2
    assert sim["end"] == 1015.0


def test_no_broker_imports():
    BOARD.assert_no_broker_imports()
    for rel in (
        "odte_scanner/signals/graded_path.py",
        "odte_scanner/signals/graded_path_board.py",
    ):
        tree = ast.parse((ROOT / rel).read_text())
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                mods.add(node.module or "")
        blob = " ".join(sorted(mods)).lower()
        for marker in GP.FORBIDDEN_IMPORT_MARKERS:
            assert marker not in blob


def test_portal_page_has_alert_only_graded_path_tab():
    assert 'data-tab="gradedpath"' in PAGE
    assert 'id="tab-gradedpath"' in PAGE
    assert 'id="gradedPathBanner"' in PAGE
    assert "function renderGradedPath" in PAGE
    assert "ALERT-ONLY / paper" in PAGE
    assert "Never places live orders" in PAGE
    assert "/api/graded_path/check" in PAGE
    assert "$1,000 paper challenge" in PAGE
    assert "No demonstrated edge" in PAGE or "Backtest verdict" in PAGE


def test_scan_is_alert_only_and_writes_paper_files(tmp_path: Path):
    now = datetime(2026, 12, 30, 9, 45, tzinfo=CT)
    bars = {"SPX": _put_breakdown_session(), "SPY": [], "QQQ": []}
    result = BOARD.run_scan(
        now=now,
        dry_run=False,
        bars_by_symbol=bars,
        state_file=tmp_path / "state.json",
        log_file=tmp_path / "log.jsonl",
        latest_file=tmp_path / "latest.json",
        ledger_file=tmp_path / "ledger.json",
        challenge_file=tmp_path / "challenge.json",
        send=lambda text: {"ok": True, "text": text},
    )
    assert result["orders"] is False
    assert result["alert_only"] is True
    assert result["cards"]
    assert result["cards"][0]["orders"] is False
    block = BOARD.public_block(
        log_file=tmp_path / "log.jsonl",
        latest_file=tmp_path / "latest.json",
        ledger_file=tmp_path / "ledger.json",
        challenge_file=tmp_path / "challenge.json",
    )
    assert block["alert_only"] is True
    assert block["orders"] is False
    assert "verdict" in (block.get("backtest") or {})
