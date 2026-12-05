#!/usr/bin/env python3
"""硬门槛回测：拉当前 RugCheck + DexScreener，跑 hardgate 规则。用法: hardgate_backtest.py MINT [MINT...]"""
import sys, json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import requests, yaml
import hardgate as hg
cfg = yaml.safe_load(open(Path(__file__).resolve().parent.parent / "config.yaml"))
for mint in sys.argv[1:]:
    rc = requests.get(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report", timeout=20).json()
    ds = requests.get(f"https://api.dexscreener.com/latest/dex/tokens/{mint}", timeout=20).json()
    pairs = [p for p in ds.get("pairs") or [] if p.get("chainId") == "solana" and (p.get("baseToken") or {}).get("address") == mint]
    p = max(pairs, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0) if pairs else {}
    row = {"liq": (p.get("liquidity") or {}).get("usd"), "mc": p.get("marketCap") or p.get("fdv"),
           "vol_1h": (p.get("volume") or {}).get("h1"),
           "hg_holders": hg.extract_nonpool_holders(rc), "hg_insiders": rc.get("graphInsidersDetected")}
    res = hg.evaluate(row, cfg)
    sym = (p.get("baseToken") or {}).get("symbol") or (rc.get("tokenMeta") or {}).get("symbol")
    print(f"== {sym} {mint}  dex={p.get('dexId')} MC={row['mc']} Liq={row['liq']} v1h={row['vol_1h']} holders={rc.get('totalHolders')}")
    print("   non-pool top:", [round(h['pct'], 3) for h in (row['hg_holders'] or [])[:20]])
    for r, (st, d) in res["details"].items():
        print(f"   {r:14s} {st:8s} {d}")
    print("   =>", "REJECT " + hg.fmt_fails(res) if not res["ok"] else "PASS " + hg.flag_text(res, cfg))
