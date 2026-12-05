"""tighten — 2026-10-28 Kyxos「全部选项修改到位」：72h 评审里只用免费接口已有数据的收紧门槛。
零 Grok、零额外请求：数据全部来自本轮已拉的 DexScreener 行 + RugCheck 报告（hg_holders = 剔池后持仓）。
每条规则在 config.yaml tighten.<rule>.enabled 单独可关；整个 tighten.enabled=false 回到旧行为。
返回 [(rule, detail)]，空列表 = 通过。只会少推，不会多推。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

LABEL = {
    "chips": "筹码预挡", "bundle": "捆绑分仓", "hot_mc": "热榜MC下限", "hot_liq": "热榜Liq下限",
    "hot_liq_mc": "热榜Liq/MC", "hot_vol_liq": "热榜量池比", "hot_ath": "热榜ATH回撤",
    "viral_age": "爆火名池龄", "viral_holders": "爆火名持有人", "name_collision": "撞名",
    "xheat_no_ca": "X热无CA",
}


def _c(cfg: dict, rule: str) -> Optional[dict]:
    t = (cfg or {}).get("tighten") or {}
    if not t.get("enabled", False):
        return None
    c = t.get(rule)
    if not isinstance(c, dict) or not c.get("enabled", True):
        return None
    return c


def _applies(c: dict, track: str) -> bool:
    tr = c.get("tracks")
    return tr is None or track in tr


def chips(row: dict, cfg: dict, track: str) -> List[Tuple[str, str]]:
    c = _c(cfg, "chips")
    if not c or not _applies(c, track):
        return []
    h = row.get("hg_holders")
    if h is None:
        return [("chips", "无RugCheck持仓数据")] if c.get("reject_missing", True) else []
    pcts = [float(x.get("pct") or 0) for x in h]
    mx = max(pcts) if pcts else 0.0
    top10 = sum(pcts[:10])
    out = []
    if mx > float(c.get("single_max_pct", 5)):
        out.append(("chips", f"剔池后单地址{mx:.1f}%>{c.get('single_max_pct', 5)}%"))
    if top10 > float(c.get("top10_max_pct", 25)):
        out.append(("chips", f"剔池后前10合计{top10:.1f}%>{c.get('top10_max_pct', 25)}%"))
    return out[:1] if out else []


def bundle(row: dict, cfg: dict, track: str) -> List[Tuple[str, str]]:
    """剔池后第 rank_from..rank_to 大持有人 max/min < ratio → 捆绑（整齐分仓）。样本不足不判。"""
    c = _c(cfg, "bundle")
    if not c or not _applies(c, track):
        return []
    h = row.get("hg_holders")
    if h is None:
        return []
    a, b = int(c.get("rank_from", 6)), int(c.get("rank_to", 20))
    seg = [float(x.get("pct") or 0) for x in h[a - 1:b]]
    seg = [p for p in seg if p > 0]
    if len(seg) < int(c.get("min_holders", 10)):
        return []
    r = max(seg) / min(seg)
    if r < float(c.get("max_min_ratio", 1.8)):
        return [("bundle", f"第{a}-{a + len(seg) - 1}名 max/min={r:.2f}<{c.get('max_min_ratio', 1.8)}")]
    return []


def hotlist(row: dict, cfg: dict) -> List[Tuple[str, str]]:
    c = _c(cfg, "hotlist")
    if not c:
        return []
    mc, liq, v1 = row.get("mc"), row.get("liq"), row.get("vol_1h")
    out = []
    if mc is None or float(mc) < float(c.get("mc_min", 150000)):
        out.append(("hot_mc", f"MC{mc}<{c.get('mc_min', 150000)}"))
    if liq is None or float(liq) < float(c.get("liq_min", 30000)):
        out.append(("hot_liq", f"Liq{liq}<{c.get('liq_min', 30000)}"))
    if liq is not None and mc and float(liq) / float(mc) < float(c.get("liq_mc_min", 0.10)):
        out.append(("hot_liq_mc", f"Liq/MC{float(liq) / float(mc) * 100:.1f}%<{float(c.get('liq_mc_min', 0.10)) * 100:.0f}%"))
    # vol_liq_block=false（默认）：只靠热榜轨的 overheat 警告，不在此硬拦（邦少 2026-10-28）
    if c.get("vol_liq_block", False) and liq and v1 is not None and float(v1) / float(liq) > float(c.get("vol_liq_max", 15)):
        out.append(("hot_vol_liq", f"v1h/Liq{float(v1) / float(liq):.1f}x>{c.get('vol_liq_max', 15)}"))
    # Susie: 偏好 24h turnover ≤8× — 只记差一点，不硬拦
    prefer = c.get("vol24_liq_prefer_max")
    if prefer is not None and liq and float(liq) > 0:
        v24 = row.get("vol_24h")
        if v24 is not None and float(v24) / float(liq) > float(prefer):
            try:
                import evolve72h
                evolve72h.record_near_miss(
                    track="热榜", symbol=row.get("symbol"), mint=str(row.get("mint") or ""),
                    gate="vol24_liq_prefer", value=float(v24) / float(liq), threshold=float(prefer),
                    detail=f"v24h/Liq{float(v24)/float(liq):.1f}x>{prefer}（偏好，不硬拦）",
                    cfg={"near_miss": {"enabled": True}},
                )
            except Exception:
                pass
    ath = c.get("ath") or {}
    if ath.get("enabled", False):
        dd = row.get("ath_drawdown_pct")  # 仅在有数据时判；免费接口目前不给 ATH → 一般为 None
        h1 = row.get("chg_h1")
        if dd is not None and h1 is not None and float(dd) > float(ath.get("drawdown_pct", 70)) \
                and float(h1) < float(ath.get("h1_max", -10)):
            out.append(("hot_ath", f"ATH回撤{dd:.0f}%且1h{h1:.0f}%"))
    return out


def viral(row: dict, cfg: dict) -> List[Tuple[str, str]]:
    c = _c(cfg, "viral")
    if not c:
        return []
    out = []
    age = row.get("age_h")
    if age is None or float(age) * 60 < float(c.get("age_min_minutes", 30)):
        out.append(("viral_age", f"池龄{(float(age) * 60 if age is not None else -1):.0f}m<{c.get('age_min_minutes', 30)}m"))
    hold = row.get("holders")
    if hold is None or int(hold) < int(c.get("holders_min", 800)):
        out.append(("viral_holders", f"持有人{hold}<{c.get('holders_min', 800)}"))
    return out


def for_track(row: dict, cfg: dict, track: str) -> List[Tuple[str, str]]:
    fails: List[Tuple[str, str]] = []
    if track == "热榜":
        fails += hotlist(row, cfg)
    if track == "爆火名":
        fails += viral(row, cfg)
    fails += chips(row, cfg, track)
    fails += bundle(row, cfg, track)
    return fails


def fmt(fails: List[Tuple[str, str]]) -> str:
    return "; ".join(f"{LABEL.get(r, r)}:{d}" for r, d in fails)


def count(stats: Optional[dict], fails: List[Tuple[str, str]]) -> None:
    """每条规则的实际拦截数（同一币多条命中各计 1）。"""
    if stats is None or not fails:
        return
    t = stats.setdefault("tighten", {})
    for r in {r for r, _ in fails}:
        t[r] = int(t.get(r) or 0) + 1
