#!/usr/bin/env bash
# One-command test: update the bot, run the full flow now, then schedule one more run 10 minutes
# from now through cron (it removes itself after running). Usage: bash ~/kitebot/vm/crontest.sh
set -e
cd "$HOME/kitebot" && git pull -q origin main && git log --oneline -1
chmod +x vm/*.sh
echo; echo "### 1) Full-flow test now"; vm/test_flow.sh
T=$(date -d '+10 min' '+%M %H')
( crontab -l 2>/dev/null | grep -v kitebot-crontest
  echo "$T * * * $HOME/kitebot/vm/test_flow.sh >> $HOME/kitebot-crontest.log 2>&1 # kitebot-crontest" ) | crontab -
echo; echo "### 2) Cron test scheduled for $(date -d '+10 min' '+%H:%M') IST. Check later with: tail -20 ~/kitebot-crontest.log"
crontab -l | grep kitebot
