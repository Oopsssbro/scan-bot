#!/usr/bin/env bash
# Keep scanner.py + x_heat.py alive. Auto-restarts on death OR stale heartbeat; notifies Telegram.
set -uo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

CHECK_S="${WATCHDOG_CHECK_S:-60}"
COOLDOWN_S="${WATCHDOG_COOLDOWN_S:-120}"
STALE_S="${WATCHDOG_STALE_S:-900}"   # 15min; scan interval is 300s
LOG="$DIR/watchdog.log"
PIDFILE="$DIR/watchdog.pid"
SCAN_PID="$DIR/scanner.pid"
XHEAT_PID="$DIR/x_heat.pid"
HEARTBEAT="$DIR/heartbeat"
XHEAT_HB="$DIR/x_heat_heartbeat"
LAST_RESTART_SCAN=0
LAST_RESTART_XHEAT=0
# 2026-10-27 额度优化：重启风暴上限 + box 休眠恢复识别
MAX_RESTARTS_H="${WATCHDOG_MAX_RESTARTS_PER_HOUR:-6}"   # 每进程每小时最多自动拉起 N 次，超出暂停并只发 1 条 TG
RESUME_GAP_S="${WATCHDOG_RESUME_GAP_S:-300}"            # 本循环两次检查间隔 > 此值 = box 被挂起/恢复（watchdog 自己也停了）
RESUME_GRACE_S="${WATCHDOG_RESUME_GRACE_S:-600}"        # 恢复后宽限期：只查“进程是否活着”，不按心跳陈旧杀进程
RESTARTS_SCAN=""
RESTARTS_XHEAT=""
STORM_NOTIFIED_SCAN=0
STORM_NOTIFIED_XHEAT=0
LAST_LOOP=$(date +%s)
GRACE_UNTIL=0

echo $$ > "$PIDFILE"
exec >>"$LOG" 2>&1
echo "$(date '+%F %T') watchdog start pid=$$ check=${CHECK_S}s stale=${STALE_S}s cooldown=${COOLDOWN_S}s"

alive() {
  local p="${1:-}"
  [[ -n "$p" ]] && kill -0 "$p" 2>/dev/null
}

tg_notify() {
  local text="$1"
  local token="${TELEGRAM_BOT_TOKEN:-}"
  local chat=""
  chat=$(.venv/bin/python - <<'PY' 2>/dev/null || true
import yaml
print(yaml.safe_load(open("config.yaml"))["telegram"]["chat_id"])
PY
)
  if [[ -z "$token" || -z "$chat" ]]; then
    echo "$(date '+%F %T') skip tg notify (no token/chat)"
    return 0
  fi
  curl -sS -m 15 -X POST "https://api.telegram.org/BOT_TOKEN/" \
    -d "chat_id=${chat}" \
    --data-urlencode "text=${text}" \
    -d "disable_web_page_preview=true" >/dev/null 2>&1 || true
}

start_scanner() {
  local reason="${1:-dead}"
  if [[ -z "${TELEGRAM_BOT_TOKEN:-}" ]]; then
    echo "$(date '+%F %T') ERROR: TELEGRAM_BOT_TOKEN missing; cannot restart scanner"
    return 1
  fi
  if [[ ! -d .venv ]]; then
    python3 -m venv .venv
    .venv/bin/pip install -q -r requirements.txt
  fi
  if [[ -f "$SCAN_PID" ]]; then
    old=$(cat "$SCAN_PID" 2>/dev/null || true)
    if alive "$old"; then
      echo "$(date '+%F %T') killing stale/hung scanner pid=$old reason=$reason"
      kill "$old" 2>/dev/null || true
      sleep 1
      if alive "$old"; then kill -9 "$old" 2>/dev/null || true; fi
      sleep 0.5
    fi
  fi
  nohup "$DIR/.venv/bin/python" "$DIR/scanner.py" --no-startup-ping >>"$DIR/scanner.log" 2>&1 &
  echo $! > "$SCAN_PID"
  printf '{"ts":%s,"round":0,"pid":%s,"bj":"%s","note":"watchdog-seed"}\n' \
    "$(date +%s)" "$(cat "$SCAN_PID")" "$(date '+%F %T')" > "$HEARTBEAT" 2>/dev/null || true
  echo "$(date '+%F %T') restarted scanner pid=$(cat "$SCAN_PID") reason=$reason"
}

start_xheat() {
  local reason="${1:-dead}"
  if [[ ! -d .venv ]]; then
    python3 -m venv .venv
    .venv/bin/pip install -q -r requirements.txt
  fi
  if [[ -f "$XHEAT_PID" ]]; then
    old=$(cat "$XHEAT_PID" 2>/dev/null || true)
    if alive "$old"; then
      echo "$(date '+%F %T') killing stale/hung x_heat pid=$old reason=$reason"
      kill "$old" 2>/dev/null || true
      sleep 1
      if alive "$old"; then kill -9 "$old" 2>/dev/null || true; fi
      sleep 0.5
    fi
  fi
  nohup "$DIR/.venv/bin/python" "$DIR/x_heat.py" >>"$DIR/x_heat.log" 2>&1 &
  echo $! > "$XHEAT_PID"
  printf '{"ts":%s,"round":0,"pid":%s,"bj":"%s","note":"watchdog-seed"}\n' \
    "$(date +%s)" "$(cat "$XHEAT_PID")" "$(date '+%F %T')" > "$XHEAT_HB" 2>/dev/null || true
  echo "$(date '+%F %T') restarted x_heat pid=$(cat "$XHEAT_PID") reason=$reason"
}

# storm_ok <list-of-epochs> → 打印过去 1h 内的列表；返回 0=允许重启 1=超上限
recent_restarts() {
  local list="$1" now cut out=""
  now=$(date +%s); cut=$(( now - 3600 ))
  for t in $list; do (( t >= cut )) && out="$out $t"; done
  echo "$out"
}
count_words() { local n=0; for _ in $1; do n=$((n+1)); done; echo $n; }

heartbeat_age() {
  local file="${1:-}"
  if [[ ! -f "$file" ]]; then
    echo 999999
    return
  fi
  local mtime now
  mtime=$(stat -c %Y "$file" 2>/dev/null || echo 0)
  now=$(date +%s)
  echo $(( now - mtime ))
}

while true; do
  now=$(date +%s)
  loop_gap=$(( now - LAST_LOOP ))
  LAST_LOOP=$now
  if (( loop_gap > RESUME_GAP_S )); then
    GRACE_UNTIL=$(( now + RESUME_GRACE_S ))
    echo "$(date '+%F %T') box resume detected (loop gap ${loop_gap}s) — stale-heartbeat kills paused for ${RESUME_GRACE_S}s"
    # 2026-10-30 uptime: 停摆 ≥ ALERT_GAP_S（默认 15 分钟）→ 恢复时发 TG 说明停了多久（box 挂起期间 watchdog 自己也被冻住，只能在恢复时报）
    if (( loop_gap >= ${WATCHDOG_ALERT_GAP_S:-900} )); then
      gap_from=$(TZ=Asia/Shanghai date -d "@$(( now - loop_gap ))" '+%m-%d %H:%M')
      gap_to=$(TZ=Asia/Shanghai date -d "@$now" '+%m-%d %H:%M')
      tg_notify "🛌 scan-bot 停摆约 $(( loop_gap / 60 )) 分钟（北京时间 ${gap_from} → ${gap_to}）：box 被挂起，期间所有进程冻结、无扫链。现已恢复，扫链立即补跑。"
    fi
  fi
  in_grace=0
  (( now < GRACE_UNTIL )) && in_grace=1

  # --- scanner ---
  sp=""
  [[ -f "$SCAN_PID" ]] && sp=$(cat "$SCAN_PID" 2>/dev/null || true)
  reason=""
  if ! alive "$sp"; then
    reason="dead"
  else
    age=$(heartbeat_age "$HEARTBEAT")
    if (( age > STALE_S )); then
      if (( in_grace )); then
        echo "$(date '+%F %T') scanner heartbeat age=${age}s but in resume grace — wait"
      else
        reason="stale_heartbeat age=${age}s"
        echo "$(date '+%F %T') scanner pid=$sp alive but heartbeat STALE age=${age}s"
      fi
    fi
  fi
  if [[ -n "$reason" ]]; then
    RESTARTS_SCAN=$(recent_restarts "$RESTARTS_SCAN")
    if (( now - LAST_RESTART_SCAN < COOLDOWN_S )); then
      echo "$(date '+%F %T') need scanner restart ($reason) but cooldown"
    elif (( $(count_words "$RESTARTS_SCAN") >= MAX_RESTARTS_H )); then
      echo "$(date '+%F %T') scanner restart STORM cap (${MAX_RESTARTS_H}/h) — not restarting ($reason)"
      if (( STORM_NOTIFIED_SCAN == 0 )); then
        tg_notify "⛔ scan-bot 1 小时内已自动拉起 ${MAX_RESTARTS_H} 次仍不稳定，watchdog 暂停自动重启（避免无限循环），请查 scanner.log（北京时间 $(date '+%H:%M')）"
        STORM_NOTIFIED_SCAN=1
      fi
    else
      STORM_NOTIFIED_SCAN=0
      RESTARTS_SCAN="$RESTARTS_SCAN $now"
      echo "$(date '+%F %T') restarting scanner ($reason) old_pid=${sp:-none}"
      if start_scanner "$reason"; then
        LAST_RESTART_SCAN=$now
        newp=$(cat "$SCAN_PID" 2>/dev/null || echo "?")
        if [[ "$reason" == dead ]]; then
          tg_notify "⚠️ scan-bot 进程已挂，watchdog 已自动拉起（pid ${newp}，北京时间 $(date '+%H:%M')）"
        else
          tg_notify "⚠️ scan-bot 心跳超时/僵死（${reason}），watchdog 已杀掉并拉起（pid ${newp}，北京时间 $(date '+%H:%M')）"
        fi
      fi
    fi
  fi

  # --- x_heat ---
  xp=""
  [[ -f "$XHEAT_PID" ]] && xp=$(cat "$XHEAT_PID" 2>/dev/null || true)
  xreason=""
  # only babysit if config enables x_heat
  x_enabled=$(.venv/bin/python - <<'PY' 2>/dev/null || echo true
import yaml
print(str(yaml.safe_load(open("config.yaml")).get("x_heat",{}).get("enabled", True)).lower())
PY
)
  if [[ "$x_enabled" == "true" ]]; then
    if ! alive "$xp"; then
      xreason="dead"
    else
      xage=$(heartbeat_age "$XHEAT_HB")
      if (( xage > STALE_S )); then
        if (( in_grace )); then
          echo "$(date '+%F %T') x_heat heartbeat age=${xage}s but in resume grace — wait"
        else
          xreason="stale_heartbeat age=${xage}s"
          echo "$(date '+%F %T') x_heat pid=$xp alive but heartbeat STALE age=${xage}s"
        fi
      fi
    fi
    if [[ -n "$xreason" ]]; then
      RESTARTS_XHEAT=$(recent_restarts "$RESTARTS_XHEAT")
      if (( now - LAST_RESTART_XHEAT < COOLDOWN_S )); then
        echo "$(date '+%F %T') need x_heat restart ($xreason) but cooldown"
      elif (( $(count_words "$RESTARTS_XHEAT") >= MAX_RESTARTS_H )); then
        echo "$(date '+%F %T') x_heat restart STORM cap (${MAX_RESTARTS_H}/h) — not restarting ($xreason)"
        if (( STORM_NOTIFIED_XHEAT == 0 )); then
          tg_notify "⛔ x_heat 1 小时内已自动拉起 ${MAX_RESTARTS_H} 次仍不稳定，watchdog 暂停自动重启，请查 x_heat.log（北京时间 $(date '+%H:%M')）"
          STORM_NOTIFIED_XHEAT=1
        fi
      else
        STORM_NOTIFIED_XHEAT=0
        RESTARTS_XHEAT="$RESTARTS_XHEAT $now"
        echo "$(date '+%F %T') restarting x_heat ($xreason) old_pid=${xp:-none}"
        if start_xheat "$xreason"; then
          LAST_RESTART_XHEAT=$now
          newp=$(cat "$XHEAT_PID" 2>/dev/null || echo "?")
          tg_notify "⚠️ x_heat 旁路已挂/超时（${xreason}），watchdog 已拉起（pid ${newp}，北京时间 $(date '+%H:%M')）"
        fi
      fi
    fi
  fi

  sleep "$CHECK_S" || true
done
