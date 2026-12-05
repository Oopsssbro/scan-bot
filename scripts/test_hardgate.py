#!/usr/bin/env python3
"""离线单测：hardgate 规则函数（无网络）。"""
import sys, random
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import yaml, hardgate as hg
cfg = yaml.safe_load(open(Path(__file__).resolve().parent.parent / "config.yaml"))
H = lambda ps: [{"pct": p} for p in ps]
random.seed(1)
cases = [
  ("LEONIDA型 19×~0.28%", {"liq": 40e3, "mc": 170e3, "vol_1h": 80e3, "hg_insiders": 0,
     "hg_holders": H([0.28 * (1 + random.uniform(-0.04, 0.04)) for _ in range(19)])}, False, "uniform"),
  ("自然梯度 4.2→0.95", {"liq": 40e3, "mc": 300e3, "vol_1h": 80e3, "hg_insiders": 0,
     "hg_holders": H([4.2 - i * 0.17 for i in range(19)])}, False, "concentration"),
  ("干净分散", {"liq": 40e3, "mc": 300e3, "vol_1h": 80e3, "hg_insiders": 0,
     "hg_holders": H([2.4, 2.0, 1.8, 1.5, 1.3, 1.2, 1.1, 1.0, 0.9, 0.8, 0.7, 0.6, 0.6, 0.5, 0.5])}, True, None),
  ("insiders=3", {"liq": 40e3, "mc": 300e3, "vol_1h": 80e3, "hg_insiders": 3, "hg_holders": H([1.0])}, False, "insiders"),
  ("单地址6%", {"liq": 40e3, "mc": 300e3, "vol_1h": 80e3, "hg_insiders": 0, "hg_holders": H([6.0, 1.0])}, False, "concentration"),
  ("Liq/MC 8%", {"liq": 24e3, "mc": 300e3, "vol_1h": 80e3, "hg_insiders": 0, "hg_holders": H([1.0])}, False, "liq_mc"),
  ("v1h/Liq 20x", {"liq": 40e3, "mc": 300e3, "vol_1h": 800e3, "hg_insiders": 0, "hg_holders": H([1.0])}, False, "vol_liq"),
  ("缺RugCheck字段→reject拒", {"liq": 40e3, "mc": 300e3, "vol_1h": 80e3, "hg_insiders": None, "hg_holders": None}, False, None),
  ("缺liq→reject拒", {"liq": None, "mc": 300e3, "vol_1h": 80e3, "hg_insiders": 0, "hg_holders": H([1.0])}, False, None),
]
bad = 0
for name, row, exp_ok, exp_rule in cases:
    r = hg.evaluate(row, cfg)
    fired = [x for x, _ in r["fails"]]
    ok = (r["ok"] == exp_ok) and (exp_rule is None or exp_rule in fired)
    bad += not ok
    print(("PASS" if ok else "FAIL"), f"{name:24s} ok={r['ok']} fails={hg.fmt_fails(r) if r['fails'] else '-'} flag={hg.flag_text(r, cfg) or '-'}")
# on_missing=flag variant（显式放宽）仍不拒
c2 = dict(cfg); c2["hardgate"] = dict(cfg["hardgate"], on_missing="flag")
r = hg.evaluate(cases[7][1], c2); print(("PASS" if r["ok"] else "FAIL"), "on_missing=flag 缺字段→放行", hg.fmt_fails(r)); bad += (not r["ok"])
# pool exclusion on a real saved report
import json
rc = json.load(open("/workspace/rc_jarvis.json"))
h = hg.extract_nonpool_holders(rc)
ok = all(x["owner"] != "F4HUqBcVefM5XX8QcG9SN2guusa7exfyfAb7nFVaf9yX" for x in h) and len(h) == 19
print(("PASS" if ok else "FAIL"), "剔除池子(JARVIS pump_fun_amm 8.8%)", [round(x["pct"], 2) for x in h[:4]]); bad += not ok
print("ALL OK" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
