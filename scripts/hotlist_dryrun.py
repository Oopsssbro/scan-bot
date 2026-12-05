#!/usr/bin/env python3
"""离线 dry-run：给定 CA，评估 【热榜】/【爆火名】 能否捞到、被哪条否决。不发 TG/Susie，不写任何状态文件。"""
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import scanner as S
import hardgate

CAS = {
 "Dacity": "nxPqZ4F7ux8Vph5NFu25rEP6Kx9Gr1U6Fmj36Rjpump",
 "GANG": "syQqkspvb2PRr1meJ5pJDmhgxwc4hUou2TMjjrTmeta",
 "VEIL": "HgTGdc29D5bDMrDvsCLnorxz899VyDj7ZN7FPa6vpump",
 "CLAUDIA": "2j5SaS7xy776qCBpyPQbZjyQSAtKiFgrwjfErthnW2ZM",
 "MEMEOS": "5q5pEZZwhkuazS4rGa66LcNotdsnUE9KcJ7xQmXSpump",
 "LUKE": "Ez7eEs53hQiXgCGmcbhdX5i1jgg2gC3F6MoeosuVpump",
 "Gato": "55A3VxMBfzw6uSe64zms5iMPw9k6kx9WzzusbCU6pump",
 "FONE": "CTPoyCwkjMvoJwU4xvZZqoD8tiYk6yDchySiN5gGpump",
 "Au": "6mYfg1EmMVjbQv38QGY5XdRUQ4SyNpFauL1aiRiWpump",
 "MASK": "HuAXPyDWDaMYFKuwQHpqL1oPnj93zdzWmtvFGzCeCUa7",
 "NTRNDM": "NTRNDMqQSiwEC2jJs3wJiZS6bpGYQJtMNQJgiX3WyV6",
 "CRAWL": "BXoHJddsWJLHtAopeiSbKUSELsu8hSFMs8baGMDkpump",
 "FTR": "DFMt2FyLpB6ekPNAzVErLXgpSnJ9CRf1VnxBAkTLpump",
 "BORDR": "6Mix12LiHrQFojaQEnfPUC65Qkwd6X4Y5Qg93oFbordr",
 "PHP": "Cbkg5w7V7W2J2sUmecnyN825CbvwvXwasfhduVtNpump",
}
cfg = S.load_config()
http = S.Http(timeout=20, sleep_s=0.35)
rpc = cfg.get("solana_rpc")
out = []
for name, ca in CAS.items():
    r = {"name": name, "ca": ca}
    row = S.enrich_dexscreener(http, ca)
    if not row:
        r["result"] = "Dex 无数据"; out.append(r); continue
    r.update({k: row.get(k) for k in ("symbol","age_h","mc","liq","vol_1h","vol_6h","vol_24h","chg_h1","chg_h6","chg_h24")})
    # 爆火名（单 peer 情形）
    vok, vwhy = S.passes_viral(row, cfg)
    vcfg = cfg["viral"]
    if vok and float(row["mc"] or 0) < float(vcfg.get("single_peer_mc_min", 2e6)):
        vok, vwhy = False, f"单mint且MC<{S.fmt_usd(vcfg.get('single_peer_mc_min'))}（需同名≥{vcfg['min_same_symbol_peers']}）"
    if vok:
        hv = hardgate.evaluate(row, cfg, rules=["liq_mc", "vol_liq"])
        if not hv["ok"]:
            vok, vwhy = False, "hardgate " + hardgate.fmt_fails(hv)
    r["viral"] = ("✅" if vok else "❌ ") + vwhy
    # 热榜
    wok, wwhy = S.hotlist_window_ok(row, cfg)
    if not wok:
        r["hotlist"] = "❌ 窗口: " + wwhy
    else:
        auth = S.check_rpc_authorities(http, rpc, ca)
        rc = S.rugcheck_report(http, ca)
        if rc is None:
            r["hotlist"] = "❌ RugCheck 无数据"
        else:
            ma = auth.get("mintAuthority"); fa = auth.get("freezeAuthority")
            if ma == "unknown": ma = rc.get("mintAuthority")
            if fa == "unknown": fa = rc.get("freezeAuthority")
            raw = rc.get("raw") or {}
            hg = hardgate.merged_cfg(cfg)
            row["hg_holders"] = hardgate.extract_nonpool_holders(raw, hg.get("exclude_owners"))
            row["hg_insiders"] = raw.get("graphInsidersDetected")
            rules = [x for x in ["uniform","insiders","concentration","liq_mc","vol_liq"] if x not in cfg["hotlist"].get("hardgate_skip_rules", ["vol_liq"])]
            hgr = hardgate.evaluate(row, S.hotlist_hg_cfg(cfg), rules=rules)
            r["insiders"] = row.get("hg_insiders")
            has, sc, sig, warn = S.hotlist_signal(row, cfg)
            fails = []
            if ma is not None or fa is not None: fails.append(f"权限 mint={ma} freeze={fa}")
            if rc.get("rugged"): fails.append("rugged")
            if rc.get("critical"): fails.append("Critical:" + ",".join(x.get("name","?") for x in rc["critical"])[:60])
            s_ = rc.get("score_normalised")
            if s_ is not None and s_ > float(cfg["hotlist"]["score_max"]): fails.append(f"RC score {s_}")
            if not hgr["ok"]: fails.append("hardgate " + hardgate.fmt_fails(hgr))
            if not has: fails.append("无发酵/二段信号")
            r["hotlist"] = ("✅ 会进候选 score=%.1f %s %s" % (sc, sig, warn)) if not fails else ("❌ " + "; ".join(fails) + f" (信号{sig} 分{sc})")
    out.append(r)
    print(json.dumps(r, ensure_ascii=False))
Path("/tmp/hotlist_dryrun.json").write_text(json.dumps(out, ensure_ascii=False, indent=2))
