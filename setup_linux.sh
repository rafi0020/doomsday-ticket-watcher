#!/usr/bin/env bash
# One-shot setup for a Linux box on a home/office connection (e.g. Olares).
# Installs the watcher, asks for your Telegram details, checks the page loads,
# sends a Telegram test, and runs it as a service that survives reboots.
#
#   git clone https://github.com/rafi0020/doomsday-ticket-watcher.git
#   cd doomsday-ticket-watcher && bash setup_linux.sh
set -euo pipefail
cd "$(dirname "$0")"
DIR="$(pwd)"

echo "==> Installing Python packages"
if ! python3 -m venv .venv 2>/dev/null; then
  sudo apt-get update -y && sudo apt-get install -y python3-venv
  python3 -m venv .venv
fi
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

echo "==> Installing the headless browser (needs sudo for system libraries)"
sudo .venv/bin/python -m playwright install-deps chromium
.venv/bin/python -m playwright install chromium

if [ ! -f .env ]; then
  echo "==> Telegram details (input is hidden; paste with Ctrl+Shift+V or right-click)"
  while true; do
    read -rsp "TELEGRAM_BOT_TOKEN: " TOKEN; echo
    TOKEN="$(echo "$TOKEN" | tr -d '[:space:]')"; TOKEN="${TOKEN#bot}"
    NAME="$(curl -s "https://api.telegram.org/bot${TOKEN}/getMe" | grep -o '"username":"[^"]*"' || true)"
    if [ -n "$NAME" ]; then echo "    token OK (bot ${NAME#*:})"; break; fi
    echo "    Telegram doesn't recognise that token (got ${#TOKEN} characters). Try again."
  done
  read -rsp "TELEGRAM_CHAT_ID: " CHAT; echo
  CHAT="$(echo "$CHAT" | tr -d '[:space:]')"
  echo "    chat id received (${#CHAT} characters)"
  umask 077
  printf 'TELEGRAM_BOT_TOKEN=%s\nTELEGRAM_CHAT_ID=%s\nRUN_MINUTES=0\n' "$TOKEN" "$CHAT" > .env
fi
set -a; . ./.env; set +a

echo "==> Checking the page loads from this connection"
OUT="$(.venv/bin/python doomsday_watch.py --once 2>&1 | tee /dev/stderr)"
if echo "$OUT" | grep -q "unknown:"; then
  echo
  echo "!! The page didn't load from this machine (see the debug lines above)."
  echo "!! Not installing the service. Share this output to get it fixed."
  exit 1
fi

echo "==> Sending a Telegram test"
.venv/bin/python doomsday_watch.py --test

echo "==> Installing background service"
sudo tee /etc/systemd/system/doomsday-watch.service >/dev/null <<EOF
[Unit]
Description=Avengers Doomsday ticket watcher
After=network-online.target
Wants=network-online.target

[Service]
User=$(id -un)
WorkingDirectory=$DIR
EnvironmentFile=$DIR/.env
ExecStart=$DIR/.venv/bin/python $DIR/doomsday_watch.py
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now doomsday-watch
sleep 5
systemctl --no-pager status doomsday-watch | head -5

echo
echo "Done. Watching 24/7. Useful commands:"
echo "  journalctl -u doomsday-watch -f        # live log"
echo "  sudo systemctl stop doomsday-watch     # stop"
