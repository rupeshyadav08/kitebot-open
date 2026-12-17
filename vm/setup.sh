#!/usr/bin/env bash
# One-time setup on an always-on Linux VM (Ubuntu or Oracle Linux), e.g. Oracle Cloud free tier.
# Run:  bash setup.sh
# It asks for your keys and saves them only on this VM (~/.kitebot.env, readable by you only).
set -euo pipefail
echo "== kitebot VM setup (paper trading only) =="
if command -v apt-get >/dev/null; then
  sudo apt-get update -qq && sudo apt-get install -y -qq git python3 python3-venv python3-pip rsync cron tzdata
  sudo systemctl enable --now cron || true
else
  sudo dnf install -y -q git python3.11 python3.11-pip rsync cronie tzdata || sudo dnf install -y -q git python3 python3-pip rsync cronie
  sudo systemctl enable --now crond || true
fi
PY=$(command -v python3.11 || command -v python3)
# Run the clock on India time so the schedule below is in IST on every cron version
sudo timedatectl set-timezone Asia/Kolkata

if [ ! -f "$HOME/.kitebot.env" ]; then
  echo
  echo "The bot saves its memory and trade logs to YOUR OWN COPY of this repo. Make that copy PRIVATE."
  echo "See 'Run it all day on a small server' in the README."
  read -rp  "Your private repo, as name/repo: " REPO
  case "$REPO" in */*) ;; *) echo "Needs the form name/repo"; exit 1 ;; esac
  echo "GitHub token: create a fine-grained token at https://github.com/settings/personal-access-tokens/new"
  echo "  Repository access: only $REPO. Permissions: Contents = Read and write."
  read -rsp "Paste GitHub token: " GH; echo
  read -rsp "Paste Anthropic API key (sk-ant-...): " AK; echo
  read -rsp "Paste Telegram bot token: " TT; echo
  read -rp  "Telegram chat id: " TC
  umask 077
  cat > "$HOME/.kitebot.env" <<ENV
ANTHROPIC_API_KEY=$AK
TELEGRAM_BOT_TOKEN=$TT
TELEGRAM_CHAT_ID=$TC
KITEBOT_REPO_URL=https://github.com/$REPO
ENV
  git config --global credential.helper store
  printf 'https://x-access-token:%s@github.com\n' "$GH" > "$HOME/.git-credentials"
  chmod 600 "$HOME/.git-credentials" "$HOME/.kitebot.env"
fi

# Optional: Angel One SmartAPI for free live option prices. Use a "Market Feeds" app key (data only,
# it cannot place orders). Typed here only; saved in ~/.kitebot.env (readable by you only).
if ! grep -q '^ANGEL_API_KEY=.' "$HOME/.kitebot.env"; then
  echo
  echo "Angel One live prices (optional). Data-only 'Market Feeds' API key from smartapi.angelbroking.com"
  read -rp  "Angel API key (Enter to skip): " AA
  if [ -n "$AA" ]; then
    read -rp  "Angel client code (your Angel login ID): " AC
    read -rsp "Angel MPIN (hidden): " AP; echo
    read -rsp "Angel TOTP key, the text under the QR code (hidden): " AT; echo
    read -rp  "Angel Historical Data API key (Enter if none): " AH
    umask 077
    sed -i '/^ANGEL_/d' "$HOME/.kitebot.env"
    printf 'ANGEL_API_KEY=%s\nANGEL_CLIENT_CODE=%s\nANGEL_MPIN=%s\nANGEL_TOTP_SECRET=%s\n' "$AA" "$AC" "$AP" "$(echo "$AT" | tr -d ' ')" >> "$HOME/.kitebot.env"
    [ -n "$AH" ] && printf 'ANGEL_HIST_API_KEY=%s\n' "$AH" >> "$HOME/.kitebot.env"
    chmod 600 "$HOME/.kitebot.env"
  fi
fi

# Optional: Kite Connect app (paid plan) for real option prices. Paper only, read-only use.
if ! grep -q '^KITE_API_KEY=.' "$HOME/.kitebot.env" && ! grep -q '^ANGEL_API_KEY=.' "$HOME/.kitebot.env"; then
  echo
  echo "Kite Connect (optional, for real option prices). App redirect URL: http://127.0.0.1:5000/"
  read -rp  "Kite API key (Enter to skip): " KK
  if [ -n "$KK" ]; then
    read -rsp "Kite API secret: " KS; echo
    umask 077
    sed -i '/^KITE_API_KEY=/d;/^KITE_API_SECRET=/d' "$HOME/.kitebot.env"
    printf 'KITE_API_KEY=%s\nKITE_API_SECRET=%s\n' "$KK" "$KS" >> "$HOME/.kitebot.env"
    chmod 600 "$HOME/.kitebot.env"
  fi
fi

cd "$HOME"
[ -d kitebot ] || git clone -q "$(sed -n 's/^KITEBOT_REPO_URL=//p' "$HOME/.kitebot.env")" kitebot
cd kitebot
$PY -m venv .venv && .venv/bin/pip install -q --upgrade pip && .venv/bin/pip install -q -r requirements.txt
chmod +x vm/run.sh vm/kite_poll.sh

# schedule (India time). Weekdays only. Logs in ~/kitebot-cron.log
( crontab -l 2>/dev/null | grep -v kitebot; cat <<CRON
CRON_TZ=Asia/Kolkata
TZ=Asia/Kolkata
# kitebot: morning news check, 15-minute ticks (options_bot + smart_agent) in market hours, evening run
22 8 * * 1-5  $HOME/kitebot/vm/run.sh premarket  >> $HOME/kitebot-cron.log 2>&1 # kitebot
30,45 9 * * 1-5  $HOME/kitebot/vm/run.sh intraday >> $HOME/kitebot-cron.log 2>&1 # kitebot
*/15 10-14 * * 1-5  $HOME/kitebot/vm/run.sh intraday >> $HOME/kitebot-cron.log 2>&1 # kitebot
0,15,26 15 * * 1-5  $HOME/kitebot/vm/run.sh intraday >> $HOME/kitebot-cron.log 2>&1 # kitebot
17 16 * * 1-5 $HOME/kitebot/vm/run.sh daily      >> $HOME/kitebot-cron.log 2>&1 # kitebot
* 8-14 * * 1-5  $HOME/kitebot/vm/kite_poll.sh >> $HOME/kitebot-cron.log 2>&1 # kitebot
CRON
) | crontab -
echo
echo "Angel One check (prices only, no orders):  cd ~/kitebot && set -a && . ~/.kitebot.env && set +a && .venv/bin/python -m kitebot angel-check"
echo "Installed. Test the data feed with:  cd ~/kitebot && .venv/bin/python -m kitebot options-check"
echo "Schedule:  crontab -l     Logs:  tail -f ~/kitebot-cron.log"
