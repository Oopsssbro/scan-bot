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

stop_pidfile() {
  local file="$1" name="$2"
  if [[ -f "$file" ]]; then
    local pid
    pid=$(cat "$file" || true)
    if alive "$pid"; then
      kill "$pid" || true
      sleep 0.5
      if alive "$pid"; then kill -9 "$pid" || true; fi
      echo "stopped $name $pid"
    else
      echo "$name not running (${pid:-none})"
    fi
    rm -f "$file"
  else
    echo "no $file"
  fi
}

# systemd 现网：必须 systemctl stop（Restart=always 会把 pidfile/pkill 打掉的进程拉起来）。
# 写 .maintenance，并停掉 health.timer，避免心跳检查在维护窗口里重启单元。
if use_systemd; then
  date -Is > "$DIR/.maintenance" || true
  if sys stop scan-bot-health.timer scan-bot-scanner.service scan-bot-xheat.service; then
    echo "stopped via systemd (maintenance flag $DIR/.maintenance)"
    exit 0
  fi
  echo "ERROR: systemctl stop failed; not falling back to pkill on systemd-managed units" >&2
  exit 1
fi

# 无 systemd 时的 pidfile / 兼容路径（pkill 必须用本目录，不能写死 /workspace/scan-bot）
stop_pidfile watchdog.pid watchdog
stop_pidfile scanner.pid scanner
stop_pidfile x_heat.pid x_heat
pkill -f "$DIR/scanner.py" 2>/dev/null || true
pkill -f "$DIR/x_heat.py" 2>/dev/null || true
pkill -f "$DIR/watchdog.sh" 2>/dev/null || true
rm -f "$DIR/heartbeat" "$DIR/x_heat_heartbeat"
echo "done"
