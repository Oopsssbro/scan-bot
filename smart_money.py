"""Zero-cost, zero-AI "smart money" bonus signal for scan-bot.

Forward accumulation: sample early buyers of young mints (GeckoTerminal trades,
latest 300, once per mint) -> early_buyers.json. Once per ~24h evaluate tracked
mints via DexScreener (peak MC) -> winners/losers -> smart_wallets.json.
At push time only: tag candidates with smart-wallet buys. Never triggers pushes,
never relaxes thresholds. All failures are swallowed (WARNING) by the caller.

Cluster voting: wallets that share the same winners-set are one cluster; push-time
credit counts unique clusters (not raw address count), so a same-wave pack of 40
addresses only counts as 1 vote.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

BASE_DIR = Path(__file__).resolve().parent
EARLY_PATH = BASE_DIR / "early_buyers.json"
WALLETS_PATH = BASE_DIR / "smart_wallets.json"
STATE_PATH = BASE_DIR / "smart_state.json"

GT_TRADES = "https://api.geckoterminal.com/api/v2/networks/solana/pools/{}/trades"
DS_TOKENS_V1 = "https://api.dexscreener.com/tokens/v1/solana/{}"

DAY = 86400.0
log = logging.getLogger("scan-bot")

DEFAULTS = {
    "enabled": True,
    "sample_per_round": 6,
    "sample_max_age_h": 6,
    "sample_min_vol_1h": 10000,
    "min_buy_usd": 100,
    "bot_max_trades": 15,
    "max_tracked_mints": 3000,
    "prune_days": 7,
    "eval_interval_h": 24,
    "winner_mc": 1000000,
    "loser_min_age_days": 2,          # 数据较新：2 天即可判输家（原 3）
    "loser_mc_ratio": 0.2,
    "loser_mc_abs": 10000,
    "loser_peak_dump_ratio": 0.2,     # last_mc < 0.2 * peak_mc → 从峰值砸盘
    "loser_peak_max": 100000,         # 年龄够且峰值从未接近赢家门槛
    "min_hits": 2,
    "wallet_expire_days": 30,
    "min_smart_buyers": 2,            # 次要门槛：至少 N 个地址
    "min_smart_clusters": 2,          # 主门槛：至少 N 个不同 winners 簇
    "gt_budget_per_round": 8,
    "gt_sleep_s": 4.0,
    "trades_cache_s": 60,
}


def scfg(cfg: dict) -> dict:
    out = dict(DEFAULTS)
    out.update((cfg or {}).get("smart") or {})
    return out


def _load(path: Path, default):
    if not path.exists():
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log.warning("smart: load %s failed: %s", path.name, e)
        return default


def _save(path: Path, obj) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(path)


def short(addr: str) -> str:
    return f"{addr[:4]}…{addr[-4:]}" if addr and len(addr) > 10 else (addr or "?")


# ---------------------------------------------------------------- pure logic

def winners_syms(w: dict) -> List[str]:
    """Normalized non-empty winner symbols."""
    return [s for s in (w.get("winners") or []) if s]


def cluster_key(w: dict) -> str:
    """Stable string form of a wallet's winners frozenset (sorted, '|' joined)."""
    return "|".join(sorted(winners_syms(w)))


def cluster_frozenset(w: dict) -> frozenset:
    return frozenset(winners_syms(w))


def extract_buyers(trades: List[dict], pool: Optional[str], exclude: set,
                   min_buy_usd: float, bot_max_trades: int) -> Dict[str, float]:
    """trades = GeckoTerminal `data` list. Returns {address: total_buy_usd}."""
    counts: Dict[str, int] = {}
    buys: Dict[str, float] = {}
    for t in trades or []:
        a = (t or {}).get("attributes") or {}
        addr = a.get("tx_from_address")
        if not addr:
            continue
        counts[addr] = counts.get(addr, 0) + 1
        if a.get("is_anomalous"):
            continue
        if str(a.get("kind")).lower() != "buy":
            continue
        try:
            usd = float(a.get("volume_in_usd") or 0)
        except Exception:
            usd = 0.0
        buys[addr] = buys.get(addr, 0.0) + usd
    bad = set(exclude or ())
    if pool:
        bad.add(pool)
    return {
        addr: round(usd, 2)
        for addr, usd in buys.items()
        if usd >= min_buy_usd and addr not in bad and counts.get(addr, 0) <= bot_max_trades
    }


def _is_loser(rec: dict, sc: dict, age_days: float) -> bool:
    """True if mint qualifies as loser under tightened rules (age already checked)."""
    last = rec.get("last_mc")
    if last is None:
        return False
    last = float(last)
    first = rec.get("first_mc")
    peak = rec.get("peak_mc")
    # existing: absolute floor or dump from first sample
    if last < float(sc["loser_mc_abs"]):
        return True
    if first is not None and last < float(sc["loser_mc_ratio"]) * float(first):
        return True
    # NEW: dump from peak
    if peak is not None and float(peak) > 0:
        if last < float(sc["loser_peak_dump_ratio"]) * float(peak):
            return True
    # NEW: never mooned — peak stayed far below winner threshold
    if peak is not None and float(peak) < float(sc["loser_peak_max"]):
        return True
    return False


def evaluate(early: dict, wallets: dict, current_mc: Dict[str, Optional[float]],
             sc: dict, now: float) -> dict:
    """Update peaks/outcomes in `early`, hits/losses in `wallets`; prune both.
    Returns counters. Each mint credits its buyers at most once (outcome is final)."""
    res = {"winners": 0, "losers": 0, "pruned_mints": 0, "removed_wallets": 0}
    for mint, rec in list(early.items()):
        mc = current_mc.get(mint)
        if mc is not None:
            rec["peak_mc"] = max(float(rec.get("peak_mc") or 0), float(mc))
            rec["last_mc"] = float(mc)
        if rec.get("outcome"):
            continue
        sym = rec.get("symbol") or "?"
        if float(rec.get("peak_mc") or 0) >= sc["winner_mc"]:
            rec["outcome"] = "winner"
            rec["outcome_ts"] = now
            res["winners"] += 1
            for addr in (rec.get("buyers") or {}):
                w = wallets.setdefault(addr, {"hits": 0, "losses": 0, "score": 0.0,
                                              "winners": [], "losers": [],
                                              "last_hit_ts": None})
                w.setdefault("losers", [])
                w["hits"] += 1
                w["last_hit_ts"] = now
                if sym not in w["winners"]:
                    w["winners"] = (w["winners"] + [sym])[-10:]
            continue
        age_days = (now - float(rec.get("first_sampled_ts") or now)) / DAY + \
            float(rec.get("age_h_at_sample") or 0) / 24.0
        if age_days >= float(sc["loser_min_age_days"]) and _is_loser(rec, sc, age_days):
            rec["outcome"] = "loser"
            rec["outcome_ts"] = now
            res["losers"] += 1
            for addr in (rec.get("buyers") or {}):
                w = wallets.get(addr)
                if w is None:
                    # no hits yet -> score would be <=0 -> not stored (spec)
                    continue
                w.setdefault("losers", [])
                w["losses"] = int(w.get("losses") or 0) + 1
                if sym not in w["losers"]:
                    w["losers"] = (w["losers"] + [sym])[-10:]
    # wallet scores + removal
    for addr, w in list(wallets.items()):
        w["score"] = round(w.get("hits", 0) - 0.5 * w.get("losses", 0), 2)
        lh = w.get("last_hit_ts") or 0
        if w["score"] <= 0 or now - lh > sc["wallet_expire_days"] * DAY:
            del wallets[addr]
            res["removed_wallets"] += 1
    # prune mints
    for mint, rec in list(early.items()):
        age = now - float(rec.get("first_sampled_ts") or now)
        if rec.get("outcome") == "winner":
            if age > sc["wallet_expire_days"] * DAY:
                del early[mint]
                res["pruned_mints"] += 1
        elif age > sc["prune_days"] * DAY:
            del early[mint]
            res["pruned_mints"] += 1
    cap = int(sc["max_tracked_mints"])
    if len(early) > cap:
        order = sorted(early.items(), key=lambda kv: (kv[1].get("outcome") == "winner",
                                                      kv[1].get("first_sampled_ts") or 0))
        for mint, _ in order[: len(early) - cap]:
            del early[mint]
            res["pruned_mints"] += 1
    return res


def smart_buyers_in(trades: List[dict], wallets: dict) -> List[str]:
    found: List[str] = []
    for t in trades or []:
        a = (t or {}).get("attributes") or {}
        addr = a.get("tx_from_address")
        if not addr or str(a.get("kind")).lower() != "buy" or a.get("is_anomalous"):
            continue
        if addr in wallets and addr not in found:
            found.append(addr)
    return found


def group_by_cluster(addrs: List[str], wallets: dict) -> Dict[str, List[str]]:
    """Map cluster_key -> list of addresses in that cluster."""
    groups: Dict[str, List[str]] = {}
    for addr in addrs:
        w = wallets.get(addr) or {}
        key = cluster_key(w)
        groups.setdefault(key, []).append(addr)
    return groups


def is_smart(w: dict, sc: dict) -> bool:
    # hits=1 不晋升：必须 min_hits（默认 2）且 score>0；约 448 个 hits=1 保持跟踪但不算聪明钱
    return w.get("hits", 0) >= sc["min_hits"] and w.get("score", 0) > 0


# ---------------------------------------------------------------- runtime

class SmartMoney:
    def __init__(self, cfg: dict, http):
        self.sc = scfg(cfg)
        self.http = http
        self.early: dict = _load(EARLY_PATH, {})
        self.wallets: dict = _load(WALLETS_PATH, {})
        self.state: dict = _load(STATE_PATH, {})
        self._cache: Dict[str, tuple] = {}
        self._last_gt = 0.0
        self.budget = 0
        self.rows: Dict[str, dict] = {}
        self.sampled_this_round = 0

    @property
    def enabled(self) -> bool:
        return bool(self.sc.get("enabled"))

    def smart_set(self) -> dict:
        return {a: w for a, w in self.wallets.items() if is_smart(w, self.sc)}

    def smart_cluster_count(self) -> int:
        return len({cluster_key(w) for w in self.smart_set().values()})

    def begin_round(self, cfg: dict) -> None:
        self.sc = scfg(cfg)
        self.budget = int(self.sc["gt_budget_per_round"])
        self.rows = {}
        self.sampled_this_round = 0

    def observe(self, row: dict, creator: Optional[str] = None) -> None:
        """Called for every DexScreener-enriched row of the main scan."""
        m = row.get("mint")
        if not m:
            return
        r = self.rows.setdefault(m, dict(row))
        if creator:
            r["creator"] = creator
        rec = self.early.get(m)
        if rec is not None and row.get("mc") is not None:
            rec["peak_mc"] = max(float(rec.get("peak_mc") or 0), float(row["mc"]))
            rec["last_mc"] = float(row["mc"])
            if creator and not rec.get("creator"):
                rec["creator"] = creator

    @staticmethod
    def _past_deadline(extra_s: float = 0.0) -> bool:
        """2026-10-28：单轮预算到点后不再空等 GT（之前会 sleep 6s+12s 再被 deadline 跳过）。"""
        try:
            import callmeter
            dl = callmeter.METER.deadline
        except Exception:
            return False
        return dl is not None and time.time() + extra_s >= dl

    def _gt_trades(self, pool: str) -> Optional[List[dict]]:
        now = time.time()
        c = self._cache.get(pool)
        if c and now - c[0] < float(self.sc["trades_cache_s"]):
            return c[1]
        if self.budget <= 0:
            log.info("smart: GT budget exhausted, skip %s", pool[:8])
            return None
        if self._past_deadline():
            log.info("smart: round budget used up, skip GT trades %s (下一轮再采)", pool[:8])
            return None
        wait = float(self.sc["gt_sleep_s"]) - (now - self._last_gt)
        if wait > 0:
            time.sleep(wait)
        self.budget -= 1
        self._last_gt = time.time()
        data = self.http.get(GT_TRADES.format(pool))
        retries = int(self.sc.get("gt_retry", 1))
        backoff = float(self.sc.get("gt_retry_backoff_s", 12.0))
        while (not isinstance(data, dict) or not isinstance(data.get("data"), list)) and retries > 0:
            retries -= 1
            if self._past_deadline(backoff):
                break
            log.info("smart: GT trades fail pool=%s, backoff %.0fs then retry", pool[:8], backoff)
            time.sleep(backoff)
            self._last_gt = time.time()
            data = self.http.get(GT_TRADES.format(pool))
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            log.warning("smart: trades fetch failed pool=%s", pool[:8])
            return None
        trades = data["data"]
        self._cache[pool] = (time.time(), trades)
        return trades

    # --- push-time bonus tag
    def tag(self, row: dict) -> List[str]:
        """Return smart buyer addresses if cluster vote passes.

        Primary gate: distinct winners-clusters >= min_smart_clusters.
        Secondary: address count >= min_smart_buyers (default 2).
        Same-wave wallets sharing one winners set count as ONE cluster.
        """
        smart = self.smart_set()
        if not smart or not row.get("pair_address"):
            return []
        trades = self._gt_trades(row["pair_address"])
        if not trades:
            return []
        found = smart_buyers_in(trades, smart)
        if not found:
            return []
        groups = group_by_cluster(found, smart)
        n_clusters = len(groups)
        n_addrs = len(found)
        need_c = int(self.sc.get("min_smart_clusters", 2))
        need_a = int(self.sc.get("min_smart_buyers", 1))
        if n_clusters >= need_c and n_addrs >= need_a:
            return found
        return []

    def tag_line(self, found: List[str]) -> str:
        smart = self.smart_set()
        groups = group_by_cluster(found, smart)
        n_c = len(groups)
        s = ", ".join(short(a) for a in found[:3])
        return f"聪明钱 {n_c} 簇/{len(found)} 地址买入（{s}）"

    # --- end-of-round sampling
    def sample(self) -> int:
        sc = self.sc
        self._sample_fails = 0
        cands = []
        for m, r in self.rows.items():
            if m in self.early or not r.get("pair_address"):
                continue
            age = r.get("age_h")
            if age is None or age >= float(sc["sample_max_age_h"]):
                continue
            if float(r.get("vol_1h") or 0) < float(sc["sample_min_vol_1h"]):
                continue
            cands.append(r)
        cands.sort(key=lambda r: -float(r.get("vol_1h") or 0))
        n = 0
        for r in cands[: int(sc["sample_per_round"])]:
            if self.budget <= 0:
                break
            try:
                trades = self._gt_trades(r["pair_address"])
                if trades is None:
                    # 已含退避重试；连续 2 个币失败才停本轮
                    fails = getattr(self, "_sample_fails", 0) + 1
                    self._sample_fails = fails
                    if fails >= 2:
                        log.info("smart: stop sampling this round after %d failures", fails)
                        break
                    continue
                self._sample_fails = 0
                excl = {x for x in (r.get("creator"),) if x}
                buyers = extract_buyers(trades, r["pair_address"], excl,
                                        float(sc["min_buy_usd"]), int(sc["bot_max_trades"]))
                self.early[r["mint"]] = {
                    "first_sampled_ts": time.time(),
                    "pool": r["pair_address"],
                    "symbol": r.get("symbol"),
                    "age_h_at_sample": round(float(r.get("age_h") or 0), 2),
                    "first_mc": r.get("mc"),
                    "peak_mc": r.get("mc") or 0,
                    "last_mc": r.get("mc"),
                    "creator": r.get("creator"),
                    "n_trades": len(trades),
                    "buyers": buyers,
                }
                n += 1
                log.info("smart: sampled $%s %s buyers=%d (trades=%d)", r.get("symbol"),
                         r["mint"][:8], len(buyers), len(trades))
            except Exception as e:
                log.warning("smart: sample %s failed: %s", r.get("mint", "?")[:8], e)
        self.sampled_this_round = n
        return n

    # --- daily evaluation
    def maybe_evaluate(self, force: bool = False) -> Optional[dict]:
        now = time.time()
        last = float(self.state.get("last_eval_ts") or 0)
        if not force and now - last < float(self.sc["eval_interval_h"]) * 3600:
            return None
        pending = [m for m, r in self.early.items() if not r.get("outcome")]
        cur: Dict[str, Optional[float]] = {}
        for i in range(0, len(pending), 30):
            chunk = pending[i:i + 30]
            data = self.http.get(DS_TOKENS_V1.format(",".join(chunk)))
            if not isinstance(data, list):
                log.warning("smart: DS batch %d failed", i // 30)
                continue
            for p in data:
                b = ((p or {}).get("baseToken") or {}).get("address")
                if b not in chunk:
                    continue
                mc = p.get("marketCap") or p.get("fdv")
                if mc is None:
                    continue
                cur[b] = max(float(mc), cur.get(b) or 0.0)
        res = evaluate(self.early, self.wallets, cur, self.sc, now)
        smart = self.smart_set()
        res["smart"] = len(smart)
        res["smart_clusters"] = len({cluster_key(w) for w in smart.values()})
        self.state["last_eval_ts"] = now
        self.state["last_eval_result"] = res
        log.info("smart: eval done queried=%d got_mc=%d %s wallets=%d",
                 len(pending), len(cur), res, len(self.wallets))
        return res

    def save(self) -> None:
        _save(EARLY_PATH, self.early)
        _save(WALLETS_PATH, self.wallets)
        _save(STATE_PATH, self.state)
