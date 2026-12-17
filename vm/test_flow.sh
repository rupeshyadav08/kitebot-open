#!/usr/bin/env bash
# Full-flow test on the VM (paper only): replay today's data at 14:30 with real Claude, feeds and
# TEST-marked Telegram, using separate memory in ~/kitebot/test/. Real paper accounts are untouched.
cd "$HOME/kitebot" || exit 1
set -a; . "$HOME/.kitebot.env"; set +a
export TZ=Asia/Kolkata LIVE_TRADING_ENABLED=false
echo "== test-flow started $(date '+%F %H:%M:%S IST') =="
.venv/bin/python -m kitebot test-flow --at "${1:-14:30}" 2>&1 | grep -v -e Pandas4Warning -e pandas.pydata
# if this run came from the temporary cron test, remove that line so it never runs again
crontab -l 2>/dev/null | grep -v kitebot-crontest | crontab -
