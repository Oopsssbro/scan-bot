"""候选追踪日志（2026-11-04 missfix，Kyxos 批准）：零 AI、零外呼。

state/candidate_trace.jsonl：每轮每个候选一行
  {"ts", "round", "mint", "sym", "src": [...], "rank", "o": outcome}
outcome 前缀：
  pushed:<轨> / hot_cand（热榜候选，轮末排序） / cut_by_cap / neg_cache:<上次原因> /
  already_pushed / hot_dedupe / prefilter:<原因> / window / gate:<轨>:<规则> / tighten:<轨> / ...
保留 3 天（prune 按 ts 重写）。CLI：python3 candidate_trace.py <CA> [hours]
"""
from __future__ import annotations

import json
import os
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

BASE_DIR = Path(__file__).resolve().parent
TRACE_PATH = BASE_DIR / "state" / "candidate_trace.jsonl"
KEEP_S = 3 * 86400

# 这些结局类别在轮内可进软负缓存（不再占名额）；年龄太小不缓存（激进轨要等它长大）。
# 2026-11-15：vol_low 是瞬时成交预筛，不进 30min 缓存，避免放量后仍被过时条目跳过。
SOFT_NEG_PREFIXES = ("prefilter:", "window", "gate:", "tighten:", "hot_veto:")
SOFT_NEG_EXEMPT = ("prefilter:age_young", "prefilter:vol_low")


def soft_neg_eligible(outcome: str) -> bool:
    o = str(outcome or "")
    if any(o.startswith(x) for x in SOFT_NEG_EXEMPT):
        return False
    return any(o.startswith(p) for p in SOFT_NEG_PREFIXES)


def usable_soft_neg(value) -> Optional[str]:
    """缓存里的软否决若仍应跳过则返回原因，否则 None（免除项/空值忽略，含部署前残留的 vol_low）。"""
    if value is None:
        return None
    s = str(value)
    if not s:
        return None
    return s if soft_neg_eligible(s) else None


def append_rows(rows: Iterable[dict], path: Path = TRACE_PATH) -> int:
    rows = list(rows)
    if not rows:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")
    return len(rows)


def prune(path: Path = TRACE_PATH, keep_s: float = KEEP_S, now: Optional[float] = None) -> int:
    """删除早于 keep_s 的行；返回删除行数。原子替换。"""
    if not path.exists():
        return 0
    cutoff = (now if now is not None else time.time()) - float(keep_s)
    kept: List[str] = []
    dropped = 0
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                if float(json.loads(line).get("ts") or 0) >= cutoff:
                    kept.append(line)
                    continue
            except Exception:
                pass
            dropped += 1
    if dropped:
        tmp = path.with_suffix(".jsonl.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(kept)
        os.replace(tmp, path)
    return dropped


def rows_for(mints: Iterable[str], hours: float = 72.0, path: Path = TRACE_PATH,
             now: Optional[float] = None) -> Dict[str, List[dict]]:
    want = set(mints)
    out: Dict[str, List[dict]] = {m: [] for m in want}
    if not path.exists() or not want:
        return out
    cutoff = (now if now is not None else time.time()) - hours * 3600
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            # 快速过滤：mint 字符串不在行里就跳过 json 解析
            if not any(m in line for m in want):
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("mint") in want and float(r.get("ts") or 0) >= cutoff:
                out[r["mint"]].append(r)
    return out


def summarize(rows: List[dict]) -> dict:
    """单个 mint 的追踪汇总：rounds/首次/末次/最常见结局/末次结局/是否推过。"""
    if not rows:
        return {"seen": False, "rounds": 0, "reason": "从未进入候选（发现源没拿到）"}
    rows = sorted(rows, key=lambda r: float(r.get("ts") or 0))
    oc = Counter(_bucket(r.get("o")) for r in rows)
    pushed = [r for r in rows if str(r.get("o") or "").startswith("pushed")]
    srcs = Counter(s for r in rows for s in (r.get("src") or []))
    last = rows[-1]
    top = oc.most_common(1)[0][0]
    real = _last_real_outcome(rows)
    # 原因用最后一次真实复评（解开负缓存）。否则 cache 跳过次数是复评的数倍，
    # 日报会把「硬门槛否决 / 预筛」误写成「负缓存跳过」。
    return {
        "seen": True, "rounds": len(rows), "first_ts": rows[0].get("ts"), "last_ts": last.get("ts"),
        "last_outcome": last.get("o"), "last_real_outcome": real, "top_outcome": top,
        "outcomes": dict(oc.most_common(6)),
        "sources": dict(srcs.most_common(6)), "pushed": bool(pushed),
        "reason": _reason_text(real or top, last.get("o")),
    }


def _last_real_outcome(rows: List[dict]) -> str:
    """最近一次非 neg_cache 结局；若全是缓存跳过则解开最后一条的原因。"""
    for r in reversed(rows):
        o = str(r.get("o") or "")
        if o.startswith("neg_cache:"):
            continue
        return o
    last = str(rows[-1].get("o") or "") if rows else ""
    if last.startswith("neg_cache:"):
        return last[len("neg_cache:"):]
    return last


def _bucket(o: Any) -> str:
    o = str(o or "?")
    if o.startswith("gate:") or o.startswith("hot_veto:"):
        return o  # 规则名有意义，保留
    if o.startswith("neg_cache:"):
        return "neg_cache:" + _bucket(o[len("neg_cache:"):])
    return o


def _reason_text(top: str, last: Any) -> str:
    t = str(top or "")
    if t.startswith("cut_by_cap"):
        return "被每轮名额上限截掉"
    if t.startswith("prefilter:"):
        return "预筛未过（" + t.split(":", 1)[1] + "）"
    if t.startswith("window"):
        return "不在任何轨窗口"
    if t.startswith("gate:") or t.startswith("hot_veto:"):
        return "硬门槛否决（" + t.split(":", 1)[1] + "）"
    if t.startswith("tighten:"):
        return "新门槛拦截（" + t.split(":", 1)[1] + "）"
    if t.startswith("neg_cache:"):
        return "负缓存跳过（之前：" + t.split(":", 1)[1] + "）"
    return f"{t}（末次 {last}）"


def _fmt_ts(ts: Any) -> str:
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(float(ts)))
    except Exception:
        return "?"


def cli(argv: List[str]) -> int:
    if not argv:
        print("用法: scanbot trace <CA> [小时数=72]")
        return 2
    ca = argv[0].strip()
    hours = float(argv[1]) if len(argv) > 1 else 72.0
    rows = rows_for([ca], hours).get(ca) or []
    s = summarize(rows)
    print(f"CA {ca}  近 {hours:g}h：{'检查/记录 %d 轮' % s['rounds'] if s['seen'] else s['reason']}")
    if not s["seen"]:
        return 0
    print(f"首次 {_fmt_ts(s['first_ts'])}  末次 {_fmt_ts(s['last_ts'])}  推过: {'是' if s['pushed'] else '否'}")
    print(f"来源: {s['sources']}")
    print(f"结局分布: {s['outcomes']}")
    print(f"结论: {s['reason']}")
    print("最近 12 条:")
    for r in sorted(rows, key=lambda r: float(r.get("ts") or 0))[-12:]:
        print(f"  {_fmt_ts(r.get('ts'))} 第{r.get('round')}轮 #{r.get('rank')} ${r.get('sym') or '?'} "
              f"src={','.join(r.get('src') or [])} → {r.get('o')}")
    return 0


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
