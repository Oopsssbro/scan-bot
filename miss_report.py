"""每日漏扫报告（2026-11-04 missfix，Kyxos 批准）：零 AI、零付费。

基准：GT solana trending 24h（p1,p2）+ trending 6h + 24h 成交额榜（p1,p2）≈ 5 次 GT（走 callmeter 全局 GT 限流/退避）。
条件：24h 涨幅 ≥ min_mult 倍（默认 5x = +400%）且 MC ≥ mc_min（默认 $50万）且 72h 内我们没推过。
原因来自 state/candidate_trace.jsonl：从未进入候选 / 名额截掉 / 预筛 / 硬门槛规则 …
输出：state/miss_report/YYYYMMDD.md（北京日期）+ 非空时一条 Telegram（带 CA → 单独消息）。空 → 不发。
用法：python3 miss_report.py --dry-run（只打印，不写文件不发）| --send（定时任务用）
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import candidate_trace  # noqa: E402

BJ = timezone(timedelta(hours=8))
GT = "https://api.geckoterminal.com/api/v2/networks/solana"
BENCH_URLS = [
    (f"{GT}/trending_pools?duration=24h&page=1", "gt_trend_24h"),
    (f"{GT}/trending_pools?duration=24h&page=2", "gt_trend_24h_p2"),
    (f"{GT}/trending_pools?duration=6h&page=1", "gt_trend_6h"),
    (f"{GT}/pools?sort=h24_volume_usd_desc&page=1", "gt_h24_volume"),
    (f"{GT}/pools?sort=h24_volume_usd_desc&page=2", "gt_h24_volume_p2"),
]


def _f(v: Any) -> Optional[float]:
    try:
        return float(v) if v is not None else None
    except Exception:
        return None


def parse_pools(data: Any, src: str) -> List[dict]:
    out = []
    for it in (data or {}).get("data") or []:
        try:
            a = it.get("attributes") or {}
            mint = it["relationships"]["base_token"]["data"]["id"].replace("solana_", "")
            pct = _f((a.get("price_change_percentage") or {}).get("h24"))
            mc = _f(a.get("market_cap_usd")) or _f(a.get("fdv_usd"))
            created = a.get("pool_created_at")
            age_h = None
            if created:
                try:
                    age_h = (time.time() - datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()) / 3600
                except Exception:
                    age_h = None
            out.append({"mint": mint, "name": a.get("name") or "", "pct24": pct, "mc": mc,
                        "liq": _f(a.get("reserve_in_usd")), "vol24": _f((a.get("volume_usd") or {}).get("h24")),
                        "age_h": age_h, "pool": a.get("address"), "src": src})
        except Exception:
            continue
    return out


def _has_hardgate_record(rows: List[dict]) -> bool:
    """候选轨迹里是否有硬门槛/热榜否决评估记录。"""
    for r in rows or []:
        o = str(r.get("o") or "")
        if o.startswith("gate:") or o.startswith("hot_veto:") or "hardgate" in o.lower():
            return True
    return False


def classify_verdict(trace: dict, rows: Optional[List[dict]] = None) -> str:
    """真漏 / 正确拦截 / 待复核。有硬门槛评估记录的不标成未进入候选。"""
    rows = rows if rows is not None else []
    reason = str((trace or {}).get("reason") or "")
    outcomes = (trace or {}).get("outcomes") or {}
    last = str((trace or {}).get("last_real_outcome") or (trace or {}).get("last_outcome") or "")
    keys = [str(k) for k in list(outcomes) + [last, reason]]
    if _has_hardgate_record(rows) or any(
        k.startswith("gate:") or k.startswith("hot_veto:") or "硬门槛" in k for k in keys
    ):
        return "正确拦截"
    if any(k.startswith("tighten:") or k.startswith("prefilter:") or "新门槛" in k or "预筛" in k for k in keys):
        return "正确拦截"
    if not (trace or {}).get("seen") or "从未进入" in reason:
        return "真漏"
    if last.startswith("cut_by_cap") or "名额" in reason:
        return "真漏"
    return "待复核"


def _attach_trace(p: dict, rows: List[dict]) -> dict:
    s = candidate_trace.summarize(rows)
    if _has_hardgate_record(rows):
        # 有硬门槛评估记录的币不要标 no_track / 从未进入候选
        hg = ""
        for r in sorted(rows, key=lambda r: float(r.get("ts") or 0)):
            o = str(r.get("o") or "")
            if o.startswith("gate:") or o.startswith("hot_veto:") or "hardgate" in o.lower():
                hg = o
        reason = str(s.get("reason") or "")
        if (not s.get("seen")) or "从未进入" in reason or "no_track" in reason or str(s.get("last_real_outcome") or "") == "no_track":
            if hg.startswith("gate:") or hg.startswith("hot_veto:"):
                s["reason"] = "硬门槛否决（" + hg.split(":", 1)[1] + "）"
            else:
                s["reason"] = "硬门槛否决（" + (hg or "hardgate") + "）"
            s["seen"] = True
            if hg:
                s["last_real_outcome"] = hg
    s["verdict"] = classify_verdict(s, rows)
    p["trace"] = s
    return p


def pick_misses(pools: List[dict], pushed, trace_rows: Dict[str, List[dict]], *, min_mult: float = 5.0,
                mc_min: float = 500000, ignore: Optional[set] = None, liq_min: float = 0.0) -> List[dict]:
    """纯函数：基准池 → 去重（同 mint 取 MC 最大）→ 过滤涨幅/MC/已推 → 附 trace 原因。"""
    ignore = ignore or set()
    best: Dict[str, dict] = {}
    for p in pools:
        m = p["mint"]
        if m in ignore:
            continue
        if m not in best or float(p.get("mc") or 0) > float(best[m].get("mc") or 0):
            best[m] = dict(p)
    out = []
    for m, p in best.items():
        pct = p.get("pct24")
        if pct is None or (1 + pct / 100.0) < float(min_mult):
            continue
        if float(p.get("mc") or 0) < float(mc_min):
            continue
        if float(p.get("liq") or 0) < float(liq_min):   # 剔除 Liq≈0 的假池/刷量池
            continue
        if pushed(m):
            continue
        p["mult"] = round(1 + pct / 100.0, 1)
        _attach_trace(p, trace_rows.get(m) or [])
        out.append(p)
    out.sort(key=lambda x: -float(x.get("mc") or 0))
    return out


def _usd(n: Any) -> str:
    n = _f(n)
    if n is None:
        return "?"
    if n >= 1e6:
        return f"${n/1e6:.2f}M"
    if n >= 1e3:
        return f"${n/1e3:.0f}k"
    return f"${n:.0f}"


def _sym(p: dict) -> str:
    return (p.get("name") or "?").split(" / ")[0].strip()


def build_markdown(day: str, misses: List[dict]) -> str:
    lines = [f"# 漏扫报告 {day}（北京时间）", "",
             f"基准：GT trending 24h/6h + 24h 成交额榜；24h 涨 ≥5x、MC ≥ $50万、72h 内没推。共 {len(misses)} 个。", ""]
    for p in misses:
        s = p["trace"]
        verdict = s.get("verdict") or classify_verdict(s)
        lines.append(f"- [{verdict}] ${_sym(p)} `{p['mint']}` ×{p['mult']} MC {_usd(p['mc'])} Liq {_usd(p['liq'])} "
                     f"年龄 {p['age_h']:.0f}h — {s['reason']}" if p.get("age_h") is not None else
                     f"- [{verdict}] ${_sym(p)} `{p['mint']}` ×{p['mult']} MC {_usd(p['mc'])} Liq {_usd(p['liq'])} — {s['reason']}")
        if s.get("seen"):
            lines.append(f"  - 记录 {s['rounds']} 轮；来源 {s['sources']}；结局 {s['outcomes']}")
    return "\n".join(lines) + "\n"


def build_tg(day: str, misses: List[dict], esc, code) -> str:
    lines = [f"【漏扫日报】{esc(day)}（北京时间）24h 涨≥5x · MC≥$50万 · 我们没推：{len(misses)} 个"]
    for p in misses:
        s = p["trace"]
        age = f" · {p['age_h']:.0f}h" if p.get("age_h") is not None else ""
        verdict = s.get("verdict") or classify_verdict(s)
        lines.append(f"• [{esc(verdict)}] ${esc(_sym(p))} ×{p['mult']} · MC {_usd(p['mc'])}{age}\n  {code(p['mint'])}\n  原因：{esc(s['reason'])}")
    lines.append("（零 AI；明细 state/miss_report/）")
    return "\n".join(lines)


def run(argv: List[str]) -> int:
    import scanner  # 复用 Http（callmeter 计量 + GT 全局限流/退避）与 TG 发送
    import callmeter
    import alert_journal
    dry = "--dry-run" in argv
    cfg = scanner.load_config()
    mc_cfg = cfg.get("miss_report") or {}
    if not mc_cfg.get("enabled", True) and not dry:
        print("miss_report disabled")
        return 0
    callmeter.configure(cfg, "miss_report")
    http = scanner.Http(timeout=15.0, sleep_s=2.5)
    pools: List[dict] = []
    for url, src in BENCH_URLS:
        data = http.get(url)
        if isinstance(data, dict):
            pools += parse_pools(data, src)
        else:
            scanner.log.warning("miss_report: %s unavailable", src)
        time.sleep(2.5)
    seen = scanner.load_seen()
    hot_state = scanner.load_hotlist_state()
    cut = time.time() - 72 * 3600

    def pushed(m: str) -> bool:
        if m in seen:
            return True
        if float((hot_state.get(m) or {}).get("ts") or 0) >= cut:
            return True
        return any(float(r.get("ts") or 0) >= cut for r in alert_journal.prior_alerts(m))

    cands = {p["mint"] for p in pools}
    trace_rows = candidate_trace.rows_for(cands, hours=72)
    misses = pick_misses(pools, pushed, trace_rows, min_mult=float(mc_cfg.get("min_mult", 5.0)),
                         mc_min=float(mc_cfg.get("mc_min", 500000)), ignore=set(cfg.get("ignore_mints") or []),
                         liq_min=float(mc_cfg.get("liq_min", 20000)))
    misses = misses[: int(mc_cfg.get("max_items", 15))]
    day = datetime.now(BJ).strftime("%Y%m%d")
    md = build_markdown(day, misses)
    print(f"benchmark pools={len(pools)} unique={len(cands)} misses={len(misses)}")
    print(md)
    if dry:
        return 0
    out_dir = BASE_DIR / str(mc_cfg.get("out_dir") or "state/miss_report")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{day}.md").write_text(md, encoding="utf-8")
    if not misses:
        return 0
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        scanner.log.error("miss_report: TELEGRAM_BOT_TOKEN missing")
        return 1
    text = build_tg(day, misses, scanner._tg_esc, scanner._tg_code)
    ok = scanner.send_telegram(http, token, int(cfg["telegram"]["chat_id"]), text,
                               mint=misses[0]["mint"], track="漏扫日报", kind="alert")
    print(f"telegram sent ok={ok}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
