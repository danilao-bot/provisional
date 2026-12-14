#!/usr/bin/env bash
# Install or update the radar on the server. Safe to run any number of times.
#   first time:  bash setup.sh            (clones the repo)
#   updates:     run by GitHub Actions on every push to main
set -euo pipefail

APP_DIR="${APP_DIR:-/home/ubuntu/provisional}"
REPO="${REPO:-https://github.com/danilao-bot/provisional.git}"

if [ ! -d "$APP_DIR/.git" ]; then
  git clone -q "$REPO" "$APP_DIR"
fi
cd "$APP_DIR"
git pull -q --ff-only origin main

if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv 2>/dev/null || {
    rm -rf .venv
    sudo apt-get update -qq && sudo apt-get install -y -qq python3-venv
    python3 -m venv .venv
  }
fi
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

mkdir -p data
if [ ! -f .env ]; then
  echo "ERROR: $APP_DIR/.env is missing (needs TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, ANTHROPIC_API_KEY)" >&2
  exit 1
fi
chmod 600 .env

sudo cp deploy/radar.service /etc/systemd/system/radar.service
sudo systemctl daemon-reload
sudo systemctl enable -q radar
sudo systemctl restart radar

sleep 5
if systemctl is-active --quiet radar; then
  echo "radar is running ($(git rev-parse --short HEAD))"
else
  sudo journalctl -u radar -n 30 --no-pager
  exit 1
fi
