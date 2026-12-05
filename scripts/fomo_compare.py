"""热榜对照 dry-run（零 Grok、不发 TG、不写 seen）：拿当下热门榜上的 Solana 币，按「改动前」和「改动后」规则各评一遍。
fomo.family 没有公开网页榜单/JSON（只有 App）→ 用同类热榜：GeckoTerminal Solana trending(1h/6h/24h) + DexScreener boosts top。
用法：.venv/bin/python scripts/fomo_compare.py [--max 60] [--out exports/fomo_compare_YYYYMMDD.json]
"""
import argparse
import copy
import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import callmeter  # noqa: E402
import hardgate  # noqa: E402
import reliab  # noqa: E402
import scanner as S  # noqa: E402
import tighten  # noqa: E402


def hot_list(http, max_n):
    out, src = [], {}

    def add(m, s):
        if m and len(m) >= 32 and m not in src and m not in set(S.load_config().get("ignore_mints") or []):
            src[m] = s
            out.append(m)
    for d in ("1h", "6h", "24h"):
        data = http.get(f"{S.GT_TREND}?duration={d}")
        for it in (data or {}).get("data") or []:
            try:
                add(it["relationships"]["base_token"]["data"]["id"].replace("solana_", ""), f"gt_trend_{d}")
            except Exception:
                pass
    data = http.get(S.DS_BOOSTS)
    for it in data if isinstance(data, list) else []:
        if it.get("chainId") == "solana":
            add(it.get("tokenAddress"), "dex_boost_top")
    return out[:max_n], src


def build_row(http, mint):
    row = S.enrich_dexscreener(http, mint)
    if not row:
        return None, "无DexScreener数据"
    rc = S.rugcheck_report(http, mint)
    if rc is None:
        return row, "RugCheck miss"
    raw = rc.get("raw") or {}
    row.update({"holders": rc.get("holders"), "top10_pct": rc.get("top10_pct"), "rc_score": rc.get("score_normalised"),
                "mintAuthority": rc.get("mintAuthority"), "freezeAuthority": rc.get("freezeAuthority"),
                "lp_status": rc.get("lp_status"), "lp_locked_pct": rc.get("lp_locked_pct"),
                "rugged": rc.get("rugged"), "critical": bool(rc.get("critical")), "transfer_fee_pct": None})
    row["hg_holders"] = hardgate.extract_nonpool_holders(raw, hardgate.merged_cfg(S.load_config()).get("exclude_owners"))
    row["hg_insiders"] = raw.get("graphInsidersDetected")
    return row, ""


def evaluate(row, cfg, new: bool):
    """返回 {track: (ok, why)}，按 scanner 的判定顺序；new=False 时关掉撞名 + tighten。"""
    c = copy.deepcopy(cfg)
    if not new:
        c.setdefault("tighten", {})["enabled"] = False
        c.setdefault("name_collision", {})["enabled"] = False
    res = {}
    if S.is_generic_symbol(row.get("symbol"), c) or not S.filter_symbol(row.get("symbol") or "", c):
        return {"*": (False, "泛名/排除名")}
    nc = reliab.name_collision(row.get("symbol"), row.get("name"), c)
    if nc:
        return {"*": (False, f"撞名:{nc}")}
    if row.get("mintAuthority") is not None or row.get("freezeAuthority") is not None:
        return {"*": (False, "权限未放弃")}
    if row.get("rugged") or row.get("critical"):
        return {"*": (False, "rugged/critical")}
    score = row.get("rc_score")
    hgr = hardgate.evaluate(row, c)
    # 激进 / 稳健
    for tr, fn, smax in (("激进", S.passes_aggressive, c["public"]["aggressive_score_max"]),
                         ("稳健", S.passes_steady, c["public"]["steady_score_max"])):
        ok, why = fn(row, c)
        if ok and score is not None and score > smax:
            ok, why = False, f"RC score {score}"
        if ok and not hgr["ok"]:
            ok, why = False, "硬门槛:" + hardgate.fmt_fails(hgr)
        if ok:
            tf = tighten.for_track(row, c, tr)
            if tf:
                ok, why = False, "新门槛:" + tighten.fmt(tf)
        res[tr] = (ok, why if not ok else "OK")
    # 二段
    ok, why = S.passes_second(row, c)
    if ok and score is not None and score > float(c["second"].get("score_max", 35)):
        ok, why = False, f"RC score {score}"
    if ok and not hgr["ok"]:
        ok, why = False, "硬门槛:" + hardgate.fmt_fails(hgr)
    res["二段"] = (ok, why if not ok else "OK")
    # 热榜
    h = c.get("hotlist") or {}
    ok, why = S.hotlist_window_ok(row, c)
    if ok and score is not None and score > float(h.get("score_max", 35)):
        ok, why = False, f"RC score {score}"
    if ok:
        rules = [r for r in ["uniform", "insiders", "concentration", "liq_mc", "vol_liq"]
                 if r not in (h.get("hardgate_skip_rules") or ["vol_liq"])]
        hh = hardgate.evaluate(row, S.hotlist_hg_cfg(c), rules=rules)
        if not hh["ok"]:
            ok, why = False, "硬门槛:" + hardgate.fmt_fails(hh)
    if ok:
        tf = tighten.for_track(row, c, "热榜")
        if tf:
            ok, why = False, "新门槛:" + tighten.fmt(tf)
    if ok:
        sig_ok, _, sig, _ = S.hotlist_signal(row, c, hot_src=True)
        if h.get("require_signal", True) and not sig_ok:
            ok, why = False, "无发酵/二段信号"
    res["热榜"] = (ok, why if not ok else "OK")
    # 爆火名（同名扎堆 peers 条件无法离线模拟：只评规则层面）
    ok, why = S.passes_viral(row, c)
    if ok:
        hv = hardgate.evaluate(row, c, rules=["liq_mc", "vol_liq"] + list(hardgate.merged_cfg(c).get("viral_rules") or []))
        if not hv["ok"]:
            ok, why = False, "硬门槛:" + hardgate.fmt_fails(hv)
    if ok:
        tf = tighten.for_track(row, c, "爆火名")
        if tf:
            ok, why = False, "新门槛:" + tighten.fmt(tf)
    res["爆火名"] = (ok, why if not ok else "OK")
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max", type=int, default=60)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    cfg = S.load_config()
    callmeter.configure(cfg, "fomo_dryrun")
    callmeter.METER.begin_round(0, None)
    http = S.Http(timeout=20, sleep_s=0.35)
    mints, src = hot_list(http, a.max)
    rows = []
    for m in mints:
        row, err = build_row(http, m)
        if row is None or err:
            rows.append({"mint": m, "symbol": (row or {}).get("symbol"), "src": src[m], "error": err})
            continue
        old, new = evaluate(row, cfg, False), evaluate(row, cfg, True)
        # 新规则单独命中（不管其它门槛是否已挡）：看新门槛本身会不会把榜上热币全挡掉
        hits = {}
        nc = reliab.name_collision(row.get("symbol"), row.get("name"), cfg)
        if nc:
            hits["name_collision"] = nc
        for tr in ("热榜", "爆火名", "激进"):
            for r, d in tighten.for_track(row, cfg, tr):
                hits.setdefault(r, d)
        rows.append({"mint": m, "symbol": row.get("symbol"), "name": row.get("name"), "src": src[m],
                     "mc": row.get("mc"), "liq": row.get("liq"), "vol_1h": row.get("vol_1h"), "age_h": row.get("age_h"),
                     "holders": row.get("holders"),
                     "old": {k: v for k, v in old.items()}, "new": {k: v for k, v in new.items()},
                     "new_rule_hits": hits})
    rep = callmeter.METER.end_round({"what": "fomo_compare"})
    out = Path(a.out or (BASE / "exports" / "fomo_compare.json"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"rows": rows, "calls": rep["calls"], "skips": rep["skips"]}, ensure_ascii=False, indent=1))
    # 打印
    def passed(d):
        return [k for k, (ok, _) in d.items() if ok]
    n_old = n_new = 0
    for r in rows:
        if r.get("error"):
            print(f"- ${r.get('symbol')} {r['mint'][:8]} [{r['src']}] 跳过：{r['error']}")
            continue
        po, pn = passed(r["old"]), passed(r["new"])
        n_old += bool(po)
        n_new += bool(pn)
        why_new = "" if pn or not po else " ← " + "; ".join(f"{k}:{v[1]}" for k, v in r["new"].items() if k in po or k == "*")
        print(f"- ${r['symbol']} MC{S.fmt_usd(r['mc'])} Liq{S.fmt_usd(r['liq'])} 年龄{S.fmt_age(r['age_h'])} 持有{r['holders']} "
              f"[{r['src']}] 改前可推:{'/'.join(po) or '无'} 改后可推:{'/'.join(pn) or '无'}{why_new}")
    from collections import Counter
    hit_c = Counter(r for x in rows for r in (x.get("new_rule_hits") or {}))
    print("\n新规则单独命中数（榜上币，不管其它门槛）：", dict(hit_c))
    ok_rows = [x for x in rows if not x.get("error")]
    clean = [x["symbol"] for x in ok_rows if not x.get("new_rule_hits")]
    print(f"新规则一条都没命中的：{len(clean)}/{len(ok_rows)} → {clean}")
    old_hot = Counter(str((x["old"].get("热榜") or x["old"].get("*") or (False, "?"))[1]).split(":")[0].split(" ")[0][:14]
                      for x in ok_rows)
    print("改前【热榜】轨不推原因分布：", dict(old_hot))
    print(f"\n合计 {len(rows)} 个；改前可推 {n_old} 个，改后可推 {n_new} 个；外呼 {rep['calls']} 跳过 {rep['skips']}")
    print(f"明细 → {out}")


if __name__ == "__main__":
    main()
