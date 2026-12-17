#!/usr/bin/env bash
# Daily paper run (both bots) + comparison. cron: 15 16 * * 1-5 /path/to/kitebot/daily.sh
cd "$(dirname "$0")"; source .venv/bin/activate; mkdir -p reports
python -m kitebot daily 2>&1 | tee -a reports/daily_log.txt
