"""Re-run the Graded Path backtest. Run off the Fly box.

    python scripts/backtest_graded_path.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from odte_scanner.signals.graded_path_backtest import RESULT_PATH, run_backtest, write_results


def main() -> int:
    blob = run_backtest()
    write_results(blob)
    five = blob["five_minute"]
    hour = blob["hourly_proxy"]
    print(json.dumps({
        "verdict": blob["verdict"],
        "five_minute": {
            "range": [five["start"], five["end"], five["sessions"]],
            "lock": five["with_profit_lock"]["summary"],
            "no_lock": five["without_profit_lock"]["summary"],
            "random": five["random"]["summary"],
            "challenge": five["with_profit_lock"]["challenge"],
            "by_grade": five["with_profit_lock"]["by_grade"],
            "by_side": five["with_profit_lock"]["by_side"],
            "split": five["with_profit_lock"]["split"],
        },
        "hourly_proxy": {
            "range": [hour["start"], hour["end"], hour["sessions"]],
            "lock": hour["with_profit_lock"]["summary"],
            "no_lock": hour["without_profit_lock"]["summary"],
            "random": hour["random"]["summary"],
            "challenge": hour["with_profit_lock"]["challenge"],
        },
        "wrote": str(RESULT_PATH),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
