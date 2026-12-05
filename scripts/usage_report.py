#!/usr/bin/env python3
"""离线统计 usage_log（零模型调用、零网络）。
用法: .venv/bin/python scripts/usage_report.py [--hours 24] [--json]
输出：按 service / endpoint / task 的调用量、失败率、429、跳过原因、缓存命中率、平均/总耗时、字节；
      每轮调用量分布；"最浪费"排行（失败+被跳过+重复命中前的真实调用占比）；Grok/LLM 字段汇总（本项目恒为 0）。
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
LOG_DIR = BASE / "usage_log"


def load(kind: str, since: float):
    rows = []
    for p in sorted(LOG_DIR.glob(f"{kind}-*.jsonl")):
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                if float(o.get("ts") or 0) >= since:
                    rows.append(o)
        except Exception:
            continue
    return rows


def summarize(calls, rounds):
    by = collections.defaultdict(lambda: collections.Counter())
    lat = collections.defaultdict(float)
    for c in calls:
        k = (c.get("proc"), c.get("service"), c.get("endpoint"))
        b = by[k]
        if c.get("cache") == "hit":
            b["cache_hit"] += 1
        elif c.get("skipped"):
            b["skip_" + str(c["skipped"])] += 1
        else:
            b["real"] += 1
            b["bytes"] += int(c.get("bytes") or 0)
            lat[k] += float(c.get("latency_ms") or 0)
            if not c.get("ok"):
                b["fail"] += 1
                if c.get("status") == 429:
                    b["429"] += 1
    llm = {"calls": sum(1 for c in calls if c.get("model")),
           "tokens_in": sum(int(c.get("tokens_in") or 0) for c in calls),
           "tokens_out": sum(int(c.get("tokens_out") or 0) for c in calls),
           "cost_usd": round(sum(float(c.get("cost_usd") or 0) for c in calls), 4)}
    table = []
    for k, b in by.items():
        real = b["real"]
        hits = b["cache_hit"]
        skips = sum(v for kk, v in b.items() if kk.startswith("skip_"))
        table.append({
            "proc": k[0], "service": k[1], "endpoint": k[2], "real": real, "fail": b["fail"], "429": b["429"],
            "fail_rate": round(b["fail"] / real, 3) if real else 0.0,
            "cache_hit": hits, "hit_rate": round(hits / (hits + real), 3) if (hits + real) else 0.0,
            "skipped": skips, "skip_detail": {kk[5:]: v for kk, v in b.items() if kk.startswith("skip_")},
            "avg_ms": round(lat[k] / real, 0) if real else 0, "total_s": round(lat[k] / 1000, 1),
            "kb": round(b["bytes"] / 1024, 1),
        })
    table.sort(key=lambda r: -r["real"])
    per_round = collections.defaultdict(list)
    for r in rounds:
        per_round[r.get("proc")].append(r)
    rstat = {}
    for proc, rs in per_round.items():
        tot = [int(r.get("calls_total") or 0) for r in rs]
        hit = [int(r.get("hits_total") or 0) for r in rs]
        rstat[proc] = {
            "rounds": len(rs), "avg_calls": round(sum(tot) / len(tot), 1) if tot else 0,
            "max_calls": max(tot) if tot else 0, "avg_cache_hits": round(sum(hit) / len(hit), 1) if hit else 0,
            "avg_elapsed_s": round(sum(float(r.get("elapsed_s") or 0) for r in rs) / len(rs), 1),
            "timeouts": sum(1 for r in rs if r.get("timed_out")),
            "neg_cache_skip": sum(int(r.get("neg_cache_skip") or 0) for r in rs),
            "pushes": sum(int(r.get("pushes") or 0) for r in rs),
        }
    # 浪费排行：失败的真实调用 + 耗时（失败调用占的秒数）
    waste = sorted(table, key=lambda r: -(r["fail"] * 10 + r["total_s"] * (r["fail_rate"])))[:5]
    return {"by_endpoint": table, "per_round": rstat, "top_waste": [
        {k: w[k] for k in ("proc", "service", "endpoint", "real", "fail", "429", "fail_rate", "total_s")} for w in waste],
        "llm": llm}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    since = time.time() - a.hours * 3600
    calls, rounds = load("calls", since), load("rounds", since)
    rep = summarize(calls, rounds)
    rep["window_h"] = a.hours
    rep["calls_logged"] = len(calls)
    rep["note"] = ("Grok Bot 平台周额度无法从 box 程序读取（只在 App 设置 → Usage & Billing 显示）；"
                   "本报告只统计 scanner/x_heat 的第三方 API 外呼，LLM 字段恒为 0（本项目不调用任何模型）。")
    if a.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return 0
    print(f"== usage_report 最近 {a.hours:g}h  外呼记录 {len(calls)} 条 ==")
    for proc, r in rep["per_round"].items():
        print(f"[{proc}] 轮数 {r['rounds']} | 平均真实调用/轮 {r['avg_calls']} (max {r['max_calls']}) | "
              f"缓存命中/轮 {r['avg_cache_hits']} | 平均耗时 {r['avg_elapsed_s']}s | 超时 {r['timeouts']} | "
              f"负缓存跳过 {r['neg_cache_skip']} | 推送 {r['pushes']}")
    print(f"{'proc':8} {'service':14} {'endpoint':14} {'real':>6} {'fail':>5} {'429':>4} {'hit%':>5} {'skip':>5} {'avg_ms':>7} {'KB':>8}")
    for t in rep["by_endpoint"]:
        print(f"{str(t['proc']):8} {str(t['service']):14} {str(t['endpoint']):14} {t['real']:>6} {t['fail']:>5} {t['429']:>4} "
              f"{t['hit_rate']*100:>4.0f}% {t['skipped']:>5} {t['avg_ms']:>7.0f} {t['kb']:>8.1f}")
    print("最浪费(失败/耗时)：", "; ".join(f"{w['proc']}/{w['endpoint']} fail {w['fail']}/{w['real']}" for w in rep["top_waste"]))
    print("LLM:", rep["llm"])
    print(rep["note"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
