#!/usr/bin/env bash
# Backtest the rules bot on ~6 years of free daily data. Takes a few minutes.
set -e
cd "$(dirname "$0")"; source .venv/bin/activate; mkdir -p reports
python -m kitebot fetch --symbol nifty100 --from 2018-01-01
python -m kitebot backtest --strategy stock_momentum --source csv --from 2019-01-01 > reports/backtest.txt
python -m kitebot backtest --strategy stock_momentum --source csv --from 2019-01-01 --rebalance daily > reports/backtest_daily.txt
echo "Done. See reports/backtest.txt and reports/backtest_daily.txt"
