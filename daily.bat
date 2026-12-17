@echo off
REM Daily paper run (both bots) + comparison. Schedule for 4:15 pm Mon-Fri, or use Modal instead.
cd /d %~dp0
call .venv\Scripts\activate
if not exist reports mkdir reports
python -m kitebot daily >> reports\daily_log.txt 2>&1
