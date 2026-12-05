#!/workspace/scan-bot/.venv/bin/python
"""Offline force-eval for smart money: use last_mc/peak_mc already in early_buyers
(no network). Marks losers that pass age + dead rules, rescored wallets, saves.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import yaml
import smart_money as sm


def main() -> None:
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
    sc = sm.scfg(cfg)
    early = sm._load(sm.EARLY_PATH, {})
    wallets = sm._load(sm.WALLETS_PATH, {})
    state = sm._load(sm.STATE_PATH, {})

    before_smart = {a: w for a, w in wallets.items() if sm.is_smart(w, sc)}
    before_clusters = len({sm.cluster_key(w) for w in before_smart.values()})
    before_losses = sum(1 for w in wallets.values() if (w.get("losses") or 0) > 0)

    # Offline MC map from fields already stored (no HTTP)
    cur = {}
    for mint, rec in early.items():
        if rec.get("outcome"):
            continue
        mc = rec.get("last_mc")
        if mc is not None:
            cur[mint] = float(mc)

    now = time.time()
    res = sm.evaluate(early, wallets, cur, sc, now)
    after_smart = {a: w for a, w in wallets.items() if sm.is_smart(w, sc)}
    after_clusters = len({sm.cluster_key(w) for w in after_smart.values()})
    after_losses = sum(1 for w in wallets.values() if (w.get("losses") or 0) > 0)
    res["smart"] = len(after_smart)
    res["smart_clusters"] = after_clusters

    state["last_eval_ts"] = now
    state["last_eval_result"] = res
    state["last_force_eval"] = "offline_fields"

    sm._save(sm.EARLY_PATH, early)
    sm._save(sm.WALLETS_PATH, wallets)
    sm._save(sm.STATE_PATH, state)

    out = {
        "before": {
            "smart_n": len(before_smart),
            "clusters_n": before_clusters,
            "wallets_with_losses": before_losses,
            "wallets_n": len(before_smart) and None,
        },
        "after": {
            "smart_n": len(after_smart),
            "clusters_n": after_clusters,
            "wallets_with_losses": after_losses,
            "wallets_n": len(wallets),
        },
        "eval": res,
        "note": "offline: ages mostly < loser_min_age_days so losers may stay 0 until mints age",
    }
    # fix wallets_n before
    out["before"]["wallets_n"] = sum(1 for _ in sm._load(sm.WALLETS_PATH, {}))  # already saved
    # recompute before wallets from numbers we had
    out["before"]["wallets_n"] = "see_before_snapshot"
    print(json.dumps(out, ensure_ascii=False, indent=2))
    print(
        f"SUMMARY before_smart={len(before_smart)} clusters={before_clusters} "
        f"losses_wallets={before_losses} | after_smart={len(after_smart)} "
        f"clusters={after_clusters} losses_wallets={after_losses} | eval={res}"
    )


if __name__ == "__main__":
    main()
