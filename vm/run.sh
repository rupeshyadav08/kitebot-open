#!/usr/bin/env bash
# One scheduled run on the VM, the same steps as the GitHub workflow:
# pull bot memory from the paper-state branch, run, push memory and reports back,
# refresh the README. Usage: vm/run.sh daily|premarket|intraday
# (intraday = options_bot tick + smart_agent tick)
set -uo pipefail
JOB="$1"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
cd "$HERE"
exec 9>/tmp/kitebot.lock; flock -w 600 9 || { echo "another run is still going"; exit 1; }
export TZ=Asia/Kolkata LIVE_TRADING_ENABLED=false
set -a; source "$HOME/.kitebot.env"; set +a
# local main only ever holds the auto-generated README commit, so on any conflict GitHub wins
git pull -q --rebase origin main || { git rebase --abort 2>/dev/null; git fetch -q origin main && git reset -q --hard origin/main; }
source .venv/bin/activate
pip install -q -r requirements.txt >/dev/null 2>&1 || true

# restore state
if [ ! -d ../kitebot-ps ]; then
  git fetch -q origin paper-state && git worktree add -q ../kitebot-ps FETCH_HEAD || true
fi
git -C ../kitebot-ps fetch -q origin paper-state && git -C ../kitebot-ps checkout -q -B paper-state FETCH_HEAD
mkdir -p state reports data
rsync -a --delete ../kitebot-ps/state/ state/ 2>/dev/null || true
rsync -a ../kitebot-ps/reports/ reports/ 2>/dev/null || true
cp ../kitebot-ps/data/universe_nifty100.csv data/ 2>/dev/null || true
[ -f .env ] || cp .env.example .env

case "$JOB" in
  premarket) LABEL="Morning check" ;;
  intraday|agent-tick|options-tick) LABEL="Intraday tick" ;;
  *) LABEL="Evening run" ;;
esac
# Since 2026-11-06 only smart_bot trades. The older bots are stopped; their
# state and history stay in state/ and reports/.
case "$JOB" in
  intraday) CMDS="bot-tick" ;;
  daily) CMDS="bot-reflect bot-summary fetch-index-history" ;;
  premarket) CMDS="" ;;
  *) CMDS="$JOB" ;;
esac
RC=0
: > /tmp/kitebot_out.txt
# morning: send the Kite login link on Telegram if Kite keys are set and today's login is missing
[ "$JOB" = premarket ] && [ -n "${KITE_API_KEY:-}" ] && python -m kitebot kite-login-link >> /tmp/kitebot_out.txt 2>&1
for C in $CMDS; do
  python -m kitebot "$C" 2>&1 | grep -v -e Pandas4Warning -e pandas.pydata -e 'inplace=True' >> /tmp/kitebot_out.txt
  [ "${PIPESTATUS[0]}" = 0 ] || RC=1
done
cat /tmp/kitebot_out.txt
TICK=0; case "$JOB" in intraday|agent-tick|options-tick) TICK=1 ;; esac
# ticks every 15 minutes would flood the log: keep them in their own log, only when something happened
if [ $TICK = 1 ]; then
  if grep -qE "^  (BUY|SELL|rejected|view:)" /tmp/kitebot_out.txt; then
    python -m kitebot.mdlog "$LABEL, $(date '+%a %d %b %Y, %H:%M IST')" reports/intraday_log.md < /tmp/kitebot_out.txt > /dev/null
  fi
else
  [ -s /tmp/kitebot_out.txt ] && python -m kitebot.mdlog "$LABEL, $(date '+%a %d %b %Y, %H:%M IST')" reports/daily_log.md < /tmp/kitebot_out.txt > /dev/null
fi

# save state (login tokens that a library may have logged are masked first)
python -m kitebot.redact state reports || { echo "could not mask tokens: not uploading"; exit 1; }
cd ../kitebot-ps
rm -rf state reports && mkdir -p data
cp -r "$HERE/state" "$HERE/reports" .
cp "$HERE/data/universe_nifty100.csv" data/ 2>/dev/null || true
rm -f state/*.lock state/agent_daily_*.pkl
git add -A
git -c user.name=kitebot -c user.email=kitebot@users.noreply.github.com commit -qm "$JOB $(date '+%F %H:%M IST')" && \
  git push -q origin HEAD:paper-state
cd "$HERE"
if [ $TICK = 0 ]; then
  python -m kitebot.readme paper README.md reports/daily_log.md
  git add README.md && git -c user.name=kitebot -c user.email=kitebot@users.noreply.github.com \
    commit -qm "Update README with latest paper results" && \
    { git push -q origin HEAD:main || { git pull -q --rebase origin main && git push -q origin HEAD:main; } || \
      { git rebase --abort 2>/dev/null; git fetch -q origin main && git reset -q --hard origin/main; }; } || true
fi
exit $RC
