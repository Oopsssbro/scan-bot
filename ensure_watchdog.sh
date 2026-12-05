#!/usr/bin/env bash
# Tiny cron helper: if watchdog is dead, start it. No Telegram spam.
set -uo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
PIDFILE="$DIR/watchdog.pid"
alive() { [[ -n "${1:-}" ]] && kill -0 "$1" 2>/dev/null; }
w=""
[[ -f "$PIDFILE" ]] && w=$(cat "$PIDFILE" 2>/dev/null || true)
if alive "$w"; then
  exit 0
fi
# also need TELEGRAM_BOT_TOKEN for scanner restarts
if [[ -z "${TELEGRAM_BOT_TOKEN:-}" ]]; then
  # try sourcing a local env file if present (optional)
  [[ -f "$DIR/.env" ]] && set -a && . "$DIR/.env" && set +a || true
fi
nohup "$DIR/watchdog.sh" >/dev/null 2>&1 &
sleep 0.2
exit 0
