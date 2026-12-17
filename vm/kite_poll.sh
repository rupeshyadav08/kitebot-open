#!/usr/bin/env bash
# Every minute 8:00-14:59 on weekdays (cron): pick up the Kite login reply from Telegram.
# Does nothing (one quick Telegram read) when Kite keys are not set or there is no new message.
set -uo pipefail
cd "$(dirname "$0")/.."
exec 8>/tmp/kitebot_kite_poll.lock; flock -n 8 || exit 0
export TZ=Asia/Kolkata LIVE_TRADING_ENABLED=false
set -a; source "$HOME/.kitebot.env"; set +a
[ -n "${KITE_API_KEY:-}" ] || exit 0
.venv/bin/python -m kitebot kite-login-poll
