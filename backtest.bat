@echo off
REM Backtest the rules bot on ~6 years of free daily data. Takes a few minutes.
call .venv\Scripts\activate
if not exist reports mkdir reports
python -m kitebot fetch --symbol nifty100 --from 2018-01-01
python -m kitebot backtest --strategy stock_momentum --source csv --from 2019-01-01 > reports\backtest.txt
python -m kitebot backtest --strategy stock_momentum --source csv --from 2019-01-01 --rebalance daily > reports\backtest_daily.txt
echo Done. Send reports\backtest.txt and reports\backtest_daily.txt to Claude.
pause
