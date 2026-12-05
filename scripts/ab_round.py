#!/usr/bin/env python3
"""对照测试：同一时刻、同一份 seen/状态，跑 1 轮 scanner.process_round(dry_run) 两次：
  baseline = 关闭缓存/合并/负缓存/熔断/预算（= 改动前行为，但带计量）
  optimized = 当前 config.yaml quota 设置
不写任何状态文件、不发 TG。结果写 usage_log/ab_*/。零模型调用。"""
import copy, json, sys, time, tempfile
from pathlib import Path
BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import scanner, callmeter, smart_money  # noqa
for n in ("save_seen", "save_symbol_cooldown", "save_hotlist_state", "save_viral_sightings", "append_jsonl"):
    setattr(scanner, n, lambda *a, **k: None)
scanner.send_telegram = lambda *a, **k: True
scanner.alert_journal.append_alert = lambda *a, **k: None
smart_money._save = lambda *a, **k: None
out_dir = BASE / "usage_log" / (sys.argv[1] if len(sys.argv) > 1 else "ab")
cfg = scanner.load_config()

def mode_cfg(mode):
    c = copy.deepcopy(cfg)
    q = c.setdefault("quota", {})
    if mode == "baseline":
        q["cache"] = {"enabled": False}
        q["ds_batch_enrich"] = False
        q["negative_cache"] = {"hard_reject_ttl_s": 0, "critical_ttl_s": 0}
        q["breaker"] = {"enabled": False}
        q["round_caps"] = {}
    return c

res = {}
for mode in sys.argv[2:] or ["baseline", "optimized"]:
    c = mode_cfg(mode)
    callmeter.METER = callmeter.Meter(c, proc=mode, log_dir=out_dir)
    http = scanner.Http(timeout=float(c["scan"].get("request_timeout", 20)),
                        sleep_s=float(c["scan"].get("sleep_between_requests", 0.35)))
    sm = smart_money.SmartMoney(c, http)
    sm = sm if sm.enabled else None
    if sm: sm.begin_round(c)
    seen = scanner.load_seen()
    stats = {}
    t0 = time.time()
    callmeter.METER.begin_round(1, t0 + float(c["scan"].get("round_timeout_seconds") or 270))
    pushes = scanner.process_round(c, http, seen, "", dry_run=True, stats=stats, sm=sm,
                                   deadline=t0 + float(c["scan"].get("round_timeout_seconds") or 270))
    rep = callmeter.METER.end_round({"pushes": pushes})
    res[mode] = {"elapsed_s": round(time.time() - t0, 1), "calls_total": rep["calls_total"], "calls": rep["calls"],
                 "cache_hits": rep["hits_total"], "skips": rep["skips"], "fails": rep["fails"],
                 "would_push": pushes, "collected": stats.get("collected"), "evaluated": stats.get("evaluated"),
                 "hardgate_rejects": stats.get("hardgate_rejects"), "ds_batch": stats.get("ds_batch"),
                 "timed_out": bool(stats.get("round_timed_out"))}
    print(mode, json.dumps(res[mode], ensure_ascii=False), flush=True)
    time.sleep(20)
(out_dir / "ab_result.json").write_text(json.dumps(res, ensure_ascii=False, indent=1))
