# scripts/run_fund_currency.py
# ---------------------------------------------------------------
# CLI for the look-through currency breakdown of held funds
# (src/pipelines/funds/bloomberg/currency). Workstation only: it drives
# Excel with the Bloomberg add-in, and the Terminal must be logged in.
#
# Usage:
#   python scripts/run_fund_currency.py                      # last month-end
#   python scripts/run_fund_currency.py --date 2026-09-30 --date 2026-10-31
#   python scripts/run_fund_currency.py --ticker "ACWI US Equity"
# ---------------------------------------------------------------

import argparse
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.shared.logging import setup_logging


def main() -> None:
    parser = argparse.ArgumentParser(description="Load the currency breakdown of held funds (BQL via Excel).")
    parser.add_argument("--date", action="append", dest="dates", type=date.fromisoformat, default=None,
                        help="as-of date (YYYY-MM-DD); repeatable. Default: the last month-end.")
    parser.add_argument("--ticker", action="append", dest="tickers", default=None,
                        help="restrict to this parsekyable; repeatable. Default: every held fund.")
    args = parser.parse_args()

    setup_logging("run_fund_currency")

    from src.configs.machine_config import assert_bloomberg
    assert_bloomberg()

    from src.pipelines.funds.bloomberg.currency.run import run
    for as_of, result in run(dates=args.dates, tickers=args.tickers).items():
        print(as_of, result if result is not None else "nothing loaded")


if __name__ == "__main__":
    main()
