"""硬门槛（hardgate）一票否决规则：零成本、零 AI，纯函数，便于离线测试。

每条规则返回 (status, detail)，status ∈ {"pass", "fail", "missing"}。
"""
from __future__ import annotations

import statistics
from typing import Any, Dict, List, Optional, Tuple

BURN_OWNERS = {
    "11111111111111111111111111111111",            # system program (burned / closed)
    "1nc1nerator11111111111111111111111111111111",  # incinerator
}
POOL_TYPES = {"AMM", "LOCKER", "BURN"}

DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "exclude_owners": [],
    "on_missing": "flag",          # flag = 跳过该条但在候选文本标注；reject = 当否决；skip = 静默跳过
    "uniform": {"enabled": True, "rank_from": 2, "rank_to": 20, "min_holders": 10,
                 "min_pct": 0.1, "cv_max": 0.15},
    "insiders": {"enabled": True, "max": 0},
    "concentration": {"enabled": True, "top10_max_pct": 24.0, "single_max_pct": 5.0},
    "liq_mc": {"enabled": True, "min_ratio": 0.10},
    "vol_liq": {"enabled": True, "max_ratio": 15.0, "mode": "veto"},  # 原规格：1h vol > 15× Liq → 硬否决
}


def merged_cfg(cfg: Optional[dict]) -> dict:
    hg = (cfg or {}).get("hardgate") or {}
    out: Dict[str, Any] = {}
    for k, v in DEFAULTS.items():
        if isinstance(v, dict):
            sub = dict(v)
            sub.update(hg.get(k) or {})
            out[k] = sub
        else:
            out[k] = hg.get(k, v)
    for k, v in hg.items():  # extras like viral_rules
        out.setdefault(k, v)
    return out


def extract_nonpool_holders(report: dict, extra_exclude: Optional[List[str]] = None) -> Optional[List[dict]]:
    """RugCheck full report → topHolders 去掉池子/LP/锁仓合约/销毁地址，保留原排名顺序。
    None = 报告里没有 topHolders 字段。"""
    if not isinstance(report, dict):
        return None
    top = report.get("topHolders")
    if top is None:
        return None
    excl = set(BURN_OWNERS) | set(extra_exclude or [])
    for m in report.get("markets") or []:
        if not isinstance(m, dict):
            continue
        for k in ("pubkey", "liquidityA", "liquidityB"):
            if isinstance(m.get(k), str):
                excl.add(m[k])
        for k in ("liquidityAAccount", "liquidityBAccount"):
            acc = m.get(k)
            if isinstance(acc, dict) and isinstance(acc.get("owner"), str):
                excl.add(acc["owner"])
    for addr, info in (report.get("knownAccounts") or {}).items():
        if isinstance(info, dict) and str(info.get("type", "")).upper() in POOL_TYPES:
            excl.add(addr)
    out = []
    for h in top:
        if not isinstance(h, dict):
            continue
        if (h.get("address") in excl) or (h.get("owner") in excl):
            continue
        try:
            pct = float(h.get("pct") or 0)
        except Exception:
            continue
        out.append({"address": h.get("address"), "owner": h.get("owner"), "pct": pct})
    return out


# ---------- rules ----------

def rule_uniform(holders: Optional[List[dict]], c: dict) -> Tuple[str, str]:
    """LEONIDA 型整齐分仓：非池第 rank_from..rank_to 名持仓 CV(std/mean) < cv_max。
    只统计 pct ≥ min_pct 的地址，且至少 min_holders 个，避免尾部灰尘地址/死盘误杀。"""
    if holders is None:
        return "missing", "无topHolders"
    a, b = int(c.get("rank_from", 2)), int(c.get("rank_to", 20))
    # 名次按「池子剔除后」计：非池第1名=整体第2名（池子通常第1）
    seg = [h["pct"] for h in holders[a - 2: b - 1]] if a >= 2 else [h["pct"] for h in holders[: b]]
    seg = [p for p in seg if p >= float(c.get("min_pct", 0.1))]
    if len(seg) < int(c.get("min_holders", 10)):
        return "pass", f"样本{len(seg)}<{c.get('min_holders')}"
    mean = statistics.fmean(seg)
    cv = statistics.pstdev(seg) / mean if mean > 0 else 0.0
    d = f"CV{cv:.3f}(n={len(seg)},均{mean:.2f}%)"
    return ("fail" if cv < float(c.get("cv_max", 0.15)) else "pass"), d


def rule_insiders(n: Any, c: dict) -> Tuple[str, str]:
    if n is None:
        return "missing", "无graphInsidersDetected"
    try:
        n = int(n)
    except Exception:
        return "missing", f"insiders非数值{n!r}"
    return ("fail" if n > int(c.get("max", 0)) else "pass"), f"insiders{n}"


def rule_concentration(holders: Optional[List[dict]], c: dict) -> Tuple[str, str]:
    if holders is None:
        return "missing", "无topHolders"
    pcts = [h["pct"] for h in holders]
    top10 = sum(pcts[:10])
    mx = max(pcts) if pcts else 0.0
    d = f"top10池外{top10:.1f}%/单{mx:.1f}%"
    # >= ：Susie 贴线 ≥24% 也否（config top10_max_pct 默认 24）
    if top10 >= float(c.get("top10_max_pct", 24)) or mx >= float(c.get("single_max_pct", 5)):
        return "fail", d
    return "pass", d


def rule_liq_mc(liq: Any, mc: Any, c: dict) -> Tuple[str, str]:
    if liq is None or mc is None or float(mc) <= 0:
        return "missing", "缺liq/mc"
    r = float(liq) / float(mc)
    return ("fail" if r < float(c.get("min_ratio", 0.10)) else "pass"), f"Liq/MC{r*100:.1f}%"


def rule_vol_liq(vol1h: Any, liq: Any, c: dict) -> Tuple[str, str]:
    if vol1h is None or liq is None or float(liq) <= 0:
        return "missing", "缺v1h/liq"
    r = float(vol1h) / float(liq)
    return ("fail" if r > float(c.get("max_ratio", 15)) else "pass"), f"v1h/Liq{r:.1f}x"


RULE_LABEL = {"uniform": "整齐分仓", "insiders": "关联地址", "concentration": "筹码集中",
              "liq_mc": "池浅", "vol_liq": "量池比"}


def evaluate(row: dict, cfg: dict, rules: Optional[List[str]] = None) -> dict:
    """row 需含 liq/mc/vol_1h，及（可选）hg_holders / hg_insiders。
    返回 {ok, fails, warns, missing, details}。
    规则 mode: veto（默认，否决）| warn（只警示，不拦推送——留给高热度泵）。
    """
    hg = merged_cfg(cfg)
    res = {"ok": True, "fails": [], "warns": [], "missing": [], "details": {}}
    if not hg.get("enabled", True):
        return res
    rules = rules or ["uniform", "insiders", "concentration", "liq_mc", "vol_liq"]
    holders = row.get("hg_holders")
    for r in rules:
        c = hg.get(r) or {}
        if not c.get("enabled", True):
            continue
        if r == "uniform":
            st = rule_uniform(holders, c)
        elif r == "insiders":
            st = rule_insiders(row.get("hg_insiders"), c)
        elif r == "concentration":
            st = rule_concentration(holders, c)
        elif r == "liq_mc":
            st = rule_liq_mc(row.get("liq"), row.get("mc"), c)
        elif r == "vol_liq":
            st = rule_vol_liq(row.get("vol_1h"), row.get("liq"), c)
        else:
            continue
        mode = str(c.get("mode") or "veto").lower()
        status, detail = st
        if status == "fail" and mode == "warn":
            status = "warn"
            st = (status, detail)
        res["details"][r] = st
        if status == "fail":
            res["fails"].append((r, detail))
        elif status == "warn":
            res["warns"].append((r, detail))
        elif status == "missing":
            res["missing"].append((r, detail))
    om = str(hg.get("on_missing", "flag")).lower()
    if res["fails"] or (om == "reject" and res["missing"]):
        res["ok"] = False
    return res


def fmt_fails(res: dict) -> str:
    return "; ".join(f"{RULE_LABEL.get(r, r)}:{d}" for r, d in res["fails"]) or \
        "; ".join(f"缺{RULE_LABEL.get(r, r)}:{d}" for r, d in res["missing"])


def flag_text(res: dict, cfg: dict) -> str:
    """推送理由尾注：缺数据标注 + warn 规则警示（不否决）。"""
    parts = []
    om = str(merged_cfg(cfg).get("on_missing", "flag")).lower()
    if om == "flag" and res.get("missing"):
        parts.append("⚠️硬门槛缺数据未判:" + "、".join(RULE_LABEL.get(r, r) for r, _ in res["missing"]))
    if res.get("warns"):
        parts.append("⚠️硬门槛警示:" + "、".join(
            f"{RULE_LABEL.get(r, r)} {d}" for r, d in res["warns"]))
    return "·".join(parts)
