#!/usr/bin/env python3
"""Routine 前置检查（零模型、零网络，<1s）。让 Grok Bot routine 在“没事可做”时第一步就结束，少用工具调用/上下文。
用法: .venv/bin/python scripts/precheck.py {daily|evolve|xinbox|meme_outbox} [--min N]
meme_outbox：有未转发的 outbox/meme_watch_alert_*.json（或 latest 新于 .last_forwarded）→ RUN，否则 SKIP。
成功转发后 routine 应 touch outbox/.last_forwarded（或写 epoch 秒）。
输出一行 JSON：{"decision":"RUN"|"SKIP", "reason":..., ...}；退出码恒 0。
每次判定追加到 usage_log/routines-YYYYMMDD.jsonl（本地 routine 轮次计数 = 平台周额度的替代指标）。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

BJ = timezone(timedelta(hours=8))
BASE = Path(__file__).resolve().parent.parent
JOURNAL = BASE / "alert_journal" / "alerts.jsonl"
INBOX = BASE / "x_heat_inbox"
XHB = BASE / "x_heat_heartbeat"
LOG_DIR = BASE / "usage_log"
OUTBOX = BASE / "outbox"
LAST_FORWARDED = OUTBOX / ".last_forwarded"


def count_alerts(hours: float, now: float, path: Path = JOURNAL) -> int:
    if not path.exists():
        return 0
    cut = now - hours * 3600
    n = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            o = json.loads(line)
        except Exception:
            continue
        ts = o.get("ts")
        if ts is None and o.get("ts_bj"):
            try:
                ts = datetime.strptime(o["ts_bj"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ).timestamp()
            except Exception:
                ts = None
        if ts is not None and float(ts) >= cut:
            n += 1
    return n


def check_daily(now: float, min_n: int, path: Path = JOURNAL) -> dict:
    n = count_alerts(24, now, path)
    if n < min_n:
        return {"decision": "SKIP", "reason": f"24h 预警 {n} 条 < {min_n}，按规则静默", "alerts_24h": n}
    return {"decision": "RUN", "reason": f"24h 预警 {n} 条", "alerts_24h": n}


def check_evolve(now: float, min_n: int, path: Path = JOURNAL) -> dict:
    n = count_alerts(72, now, path)
    if n < min_n:
        return {"decision": "SKIP", "reason": f"72h 预警 {n} 条 < {min_n}，样本不足，本次不评审", "alerts_72h": n}
    return {"decision": "RUN", "reason": f"72h 预警 {n} 条", "alerts_72h": n}


def _pid_alive(pid_path: Path) -> bool:
    try:
        pid = int((pid_path.read_text(encoding="utf-8") or "").strip())
        import os
        os.kill(pid, 0)
        return True
    except Exception:
        return False


VPS_IP = "YOUR_VPS_IP"
REMOTE_PY = Path("/workspace/scan-bot-deploy/.tools/bin/python")
REMOTE_SCRIPT = Path("/workspace/scan-bot-deploy/remote.py")


def vps_xheat_status(timeout_s: float = 25.0) -> dict | None:
    """2026-11-04：x_heat 已迁到 VPS。查 VPS systemd 状态 + 心跳 mtime 年龄（秒）。失败 → None。"""
    import subprocess
    cmd = ("systemctl is-active scan-bot-xheat; "
           "echo HBAGE=$(( $(date +%s) - $(stat -c %Y /opt/scan-bot/x_heat_heartbeat 2>/dev/null || echo 0) ))")
    try:
        r = subprocess.run([str(REMOTE_PY), str(REMOTE_SCRIPT), "run", VPS_IP, cmd],
                           capture_output=True, text=True, timeout=timeout_s)
        out = (r.stdout or "").replace("\r", "")
    except Exception:
        return None
    active, age = None, None
    for ln in out.splitlines():
        ln = ln.strip()
        if ln in ("active", "inactive", "failed", "activating", "deactivating", "unknown"):
            active = ln
        elif ln.startswith("HBAGE="):
            try:
                age = int(ln.split("=", 1)[1])
            except ValueError:
                pass
    if active is None:
        return None
    return {"active": active, "heartbeat_age_s": age}


def check_xinbox(now: float, fresh_h: float, hb: Path = XHB, inbox: Path = INBOX,
                 cfg_path: Path = BASE / "config.yaml", vps_check=None) -> dict:
    # x_heat 关掉或进程停了 → 灌 inbox 没人读，白花 X 搜索 + agent 轮次
    try:
        import yaml
        with open(cfg_path, encoding="utf-8") as fh:
            x = (yaml.safe_load(fh) or {}).get("x_heat") or {}
        if not x.get("enabled", True):
            return {"decision": "SKIP", "reason": "config x_heat.enabled=false，inbox 无消费者"}
    except Exception:
        pass
    age = int(now - hb.stat().st_mtime) if hb.exists() else -1
    alive = _pid_alive(BASE / "x_heat.pid")
    # 心跳文件路径正确（scan-bot/x_heat_heartbeat）；box 挂起时 mtime 会过期但进程可能仍在
    if age < 0 or age > 3600:
        if alive:
            # 进程活着 → 不因陈旧心跳 SKIP（避免挂起恢复后误杀 routine）
            pass
        else:
            # 2026-11-04：x_heat 正式跑在 VPS（box 进程停是预期）→ 改查 VPS；VPS 活且心跳 <1h 才继续
            vs = (vps_check or vps_xheat_status)()
            vage = (vs or {}).get("heartbeat_age_s")
            if not vs or vs.get("active") != "active" or vage is None or vage < 0 or vage > 3600:
                return {"decision": "SKIP",
                        "reason": f"box x_heat 不在跑且 VPS x_heat 不可用（{vs}），先修进程再灌 inbox",
                        "heartbeat_age_s": age, "pid_alive": False, "vps": vs}
            age = vage
    files = sorted(inbox.glob("*.json"), key=lambda p: p.stat().st_mtime) if inbox.exists() else []
    if files:
        age_h = (now - files[-1].stat().st_mtime) / 3600
        if age_h < fresh_h:
            return {"decision": "SKIP", "reason": f"最新 inbox 文件 {files[-1].name} 才 {age_h:.1f}h（<{fresh_h:g}h），不重复搜",
                    "latest_inbox_age_h": round(age_h, 2)}
        return {"decision": "RUN", "reason": f"最新 inbox {age_h:.1f}h 前", "latest_inbox_age_h": round(age_h, 2)}
    return {"decision": "RUN", "reason": "inbox 为空"}



def check_meme_outbox(now: float, outbox: Path = OUTBOX, marker: Path = LAST_FORWARDED) -> dict:
    """RUN if unforwarded meme_watch alerts exist; else SKIP. Zero network."""
    if not outbox.exists():
        return {"decision": "SKIP", "reason": "outbox 目录不存在", "pending": 0}
    alerts = sorted(outbox.glob("meme_watch_alert_*.json"), key=lambda p: p.stat().st_mtime)
    latest = outbox / "meme_watch_latest.json"
    last_fwd = 0.0
    if marker.exists():
        try:
            last_fwd = float((marker.read_text(encoding="utf-8") or "0").strip().split()[0])
        except Exception:
            try:
                last_fwd = float(marker.stat().st_mtime)
            except Exception:
                last_fwd = 0.0
    pending = [p for p in alerts if p.stat().st_mtime > last_fwd + 1e-6]
    latest_newer = latest.exists() and latest.stat().st_mtime > last_fwd + 1e-6
    if pending or latest_newer:
        names = [p.name for p in pending[-5:]]
        if latest_newer and (not pending or pending[-1].resolve() != latest.resolve()):
            names.append("meme_watch_latest.json")
        return {"decision": "RUN",
                "reason": f"有未转发 MEME盯盘告警 {len(pending) + (1 if latest_newer and not pending else 0)} 个",
                "pending": len(pending), "latest_newer": latest_newer, "files": names,
                "last_forwarded_ts": last_fwd}
    return {"decision": "SKIP", "reason": "无未转发 meme_watch outbox", "pending": 0,
            "last_forwarded_ts": last_fwd}

def log_decision(kind: str, res: dict, now: float) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        day = datetime.fromtimestamp(now, BJ).strftime("%Y%m%d")
        with open(LOG_DIR / f"routines-{day}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": round(now, 1), "bj": datetime.fromtimestamp(now, BJ).strftime("%F %T"),
                                "routine": kind, **res}, ensure_ascii=False) + "\n")
    except Exception:
        pass


VPS_JOURNAL_CACHE = BASE / "alert_journal" / "vps_alerts.jsonl"


def fetch_vps_journal(timeout_s: float = 30.0, dest: Path = VPS_JOURNAL_CACHE) -> Path | None:
    """2026-11-11：scanner 已迁 VPS，box 本地 alert_journal 自 11-04 起不再更新。
    只读拉取 VPS /opt/scan-bot/alert_journal/alerts.jsonl 到本地缓存；失败 → None（回落本地）。"""
    import subprocess
    try:
        r = subprocess.run([str(REMOTE_PY), str(REMOTE_SCRIPT), "run", VPS_IP,
                            "cat /opt/scan-bot/alert_journal/alerts.jsonl"],
                           capture_output=True, text=True, timeout=timeout_s)
    except Exception:
        return None
    lines = [ln for ln in (r.stdout or "").replace("\r", "").splitlines() if ln.startswith("{") and '"ts' in ln]
    if not lines:
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dest


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("kind", choices=["daily", "evolve", "xinbox", "meme_outbox"])
    ap.add_argument("--min", type=int, default=None, help="daily 默认 20，evolve 默认 15")
    ap.add_argument("--fresh-h", type=float, default=3.0, help="xinbox：最新 inbox 文件小于该小时数则跳过")
    a = ap.parse_args(argv)
    now = time.time()
    if a.kind in ("daily", "evolve"):
        jp = fetch_vps_journal() or JOURNAL
        if a.kind == "daily":
            res = check_daily(now, 20 if a.min is None else a.min, jp)
        else:
            res = check_evolve(now, 15 if a.min is None else a.min, jp)
        res["journal"] = "vps" if jp != JOURNAL else "local(VPS拉取失败)"
    elif a.kind == "meme_outbox":
        res = check_meme_outbox(now)
    else:
        res = check_xinbox(now, a.fresh_h)
    log_decision(a.kind, res, now)
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
