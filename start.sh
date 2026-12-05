#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

alive() { [[ -n "${1:-}" ]] && kill -0 "$1" 2>/dev/null; }

sys() {
  if [[ ${EUID:-0} -eq 0 ]]; then
    systemctl "$@"
  else
    sudo -n systemctl "$@"
  fi
}

use_systemd() {
  command -v systemctl >/dev/null 2>&1 && systemctl is-enabled --quiet scan-bot-scanner.service 2>/dev/null
}

# systemd 现网：由 unit 拉起（EnvironmentFile=/etc/scan-bot.env），不要 nohup，也不要启动旧 watchdog。
if use_systemd; then
  rm -f "$DIR/.maintenance"
  if sys start scan-bot-scanner.service scan-bot-xheat.service scan-bot-health.timer; then
    echo "started via systemd (maintenance flag cleared)"
    sys --no-pager --lines=8 status scan-bot-scanner.service scan-bot-xheat.service scan-bot-health.timer || true
    exit 0
  fi
  echo "ERROR: systemctl start failed" >&2
  exit 1
fi

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" ]]; then
  echo "ERROR: TELEGRAM_BOT_TOKEN not set" >&2
  exit 1
fi

if [[ ! -d .venv ]]; then
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi

# stop old scanner
if [[ -f scanner.pid ]]; then
  old=$(cat scanner.pid || true)
  if alive "$old"; then
    echo "stopping old scanner pid $old"
    kill "$old" || true
    sleep 1
  fi
fi

# stop old x_heat
if [[ -f x_heat.pid ]]; then
  old=$(cat x_heat.pid || true)
  if alive "$old"; then
    echo "stopping old x_heat pid $old"
    kill "$old" || true
    sleep 0.5
  fi
fi

# seed heartbeat before start so watchdog won't false-stale
printf '{"ts":%s,"round":0,"pid":0,"bj":"%s","note":"start-seed"}\n' \
  "$(date +%s)" "$(date '+%F %T')" > "$DIR/heartbeat"
printf '{"ts":%s,"round":0,"pid":0,"bj":"%s","note":"start-seed"}\n' \
  "$(date +%s)" "$(date '+%F %T')" > "$DIR/x_heat_heartbeat"

echo "== Telegram 【测试】 scanner =="
"$DIR/.venv/bin/python" "$DIR/scanner.py" --test

echo "== starting scanner =="
nohup "$DIR/.venv/bin/python" "$DIR/scanner.py" \
  >> "$DIR/scanner.log" 2>&1 &
echo $! > "$DIR/scanner.pid"
echo "started scanner pid=$(cat scanner.pid) log=$DIR/scanner.log"

echo "== starting x_heat (push_tg from config) =="
nohup "$DIR/.venv/bin/python" "$DIR/x_heat.py" \
  >> "$DIR/x_heat.log" 2>&1 &
echo $! > "$DIR/x_heat.pid"
echo "started x_heat pid=$(cat x_heat.pid) log=$DIR/x_heat.log"

# ensure watchdog (restart it to pick up new script)
if [[ -f watchdog.pid ]]; then
  w=$(cat watchdog.pid || true)
  if alive "$w"; then
    echo "restarting watchdog pid=$w (reload)"
    kill "$w" || true
    sleep 0.5
  fi
fi
echo "starting watchdog"
nohup "$DIR/watchdog.sh" >/dev/null 2>&1 &
sleep 0.3
echo "watchdog pid=$(cat watchdog.pid) log=$DIR/watchdog.log"

# cron optional — many boxes lack crontab
if command -v crontab >/dev/null 2>&1; then
  line="*/5 * * * * cd $DIR && ./ensure_watchdog.sh >>$DIR/ensure_watchdog.log 2>&1"
  (crontab -l 2>/dev/null | grep -v ensure_watchdog.sh; echo "$line") | crontab - \
    && echo "cron: installed ensure_watchdog every 5 min" \
    || echo "cron: install failed (non-fatal)"
else
  echo "cron: crontab not available — skipped ensure_watchdog install"
fi

echo "done"
