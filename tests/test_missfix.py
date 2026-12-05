"""2026-11-04 missfix 测试（零网络）：候选交错/名额/软负缓存/顺延、GT 1h 每轮刷新、候选追踪、漏扫日报。"""
import copy
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "")

import scanner  # noqa: E402
import candidate_trace as ct  # noqa: E402
import miss_report as mr  # noqa: E402
import callmeter  # noqa: E402


def M(tag, i):
    return f"{tag}{i:03d}".ljust(44, "x")


class TestInterleave(unittest.TestCase):
    def test_round_robin_priority_and_dedupe(self):
        src = {"dex_boost_top": [M("d", i) for i in range(3)],
               "gt_trend_1h": [M("g", 0), M("d", 0), M("g", 1)],
               "gt_trend_5m": [M("f", 0)]}
        out = scanner.interleave_candidates(src)
        self.assertEqual(out[0], M("g", 0))          # GT 1h 第一
        self.assertEqual(out[1], M("f", 0))          # 5m 第二
        self.assertEqual(out[2], M("d", 0))          # 然后 dex
        self.assertEqual(len(out), len(set(out)))
        self.assertEqual(set(out), {M("d", 0), M("d", 1), M("d", 2), M("g", 0), M("g", 1), M("f", 0)})

    def test_impeach_case_not_starved(self):
        """复现 $Impeach：58 个 dex + 新池 40 + GT 1h 第 12 位 → 旧排序位置 >80；交错后必进前 80。"""
        imp = "F2xQeTCTqnczXxXQaBWAfDpUnpxn4wQHRPSqvUYJpump"
        g1h = [M("g", i) for i in range(11)] + [imp] + [M("g", i) for i in range(11, 16)]
        src = {"dex_boost_top": [M("a", i) for i in range(26)], "dex_boost_latest": [M("b", i) for i in range(7)],
               "dex_profiles": [M("c", i) for i in range(25)], "gt_trend_1h": g1h,
               "gt_new": [M("n", i) for i in range(40)], "gt_h24_volume_usd_desc": [M("v", i) for i in range(13)]}
        keep, tail, skips = scanner.select_candidates(src, 80, lambda m: None, lambda m: None, set())
        self.assertIn(imp, keep)
        self.assertEqual(len(keep), 80)
        self.assertEqual(len(tail), sum(len(v) for v in src.values()) - 80)
        self.assertLess(keep.index(imp), 80)

    def test_unknown_source_last(self):
        out = scanner.interleave_candidates({"zzz": [M("z", 0)], "gt_new": [M("n", 0)]})
        self.assertEqual(out, [M("n", 0), M("z", 0)])


class TestSelect(unittest.TestCase):
    def test_skips_negcache_bypass_and_cap(self):
        src = {"gt_trend_1h": [M("h", 0)], "dex_profiles": [M("p", i) for i in range(5)]}
        neg = {M("p", 0): "gate:热榜:insiders", M("h", 0): "window"}
        keep, tail, skips = scanner.select_candidates(
            src, 2, lambda m: "already_pushed" if m == M("p", 1) else None,
            lambda m: neg.get(m), bypass={M("h", 0)})
        self.assertEqual(keep, [M("h", 0), M("p", 2)])     # h 在热度源 → 不吃负缓存
        self.assertEqual(tail, [M("p", 3), M("p", 4)])
        self.assertEqual(skips[M("p", 0)], "neg_cache:gate:热榜:insiders")
        self.assertEqual(skips[M("p", 1)], "already_pushed")

    def test_soft_neg_eligible(self):
        for o in ("gate:热榜:insiders", "hot_veto:insiders", "window", "prefilter:mc_low", "prefilter:liq_low",
                  "prefilter:name_collision", "tighten:稳健"):
            self.assertTrue(ct.soft_neg_eligible(o), o)
        for o in ("prefilter:age_young", "prefilter:vol_low", "hot_cand", "hot_nosignal", "no_track", "cut_by_cap",
                  "pushed:热榜", "rugcheck_miss", "?"):
            self.assertFalse(ct.soft_neg_eligible(o), o)
        self.assertIsNone(ct.usable_soft_neg("prefilter:vol_low"))
        self.assertIsNone(ct.usable_soft_neg(None))
        self.assertEqual(ct.usable_soft_neg("hot_veto:insiders"), "hot_veto:insiders")


class FakeHttp:
    def __init__(self, gt):
        self.gt = gt
        self.calls = []

    def get(self, url):
        self.calls.append(url)
        if "dexscreener" in url:
            return []
        return self.gt.get(url.split("?", 1)[1] if "?" in url else url, {"data": []})


def gt_body(mints):
    return {"data": [{"relationships": {"base_token": {"data": {"id": "solana_" + m}}}} for m in mints]}


class TestGtEveryRound(unittest.TestCase):
    def setUp(self):
        scanner._HOT_GT_CACHE.clear()

    def test_1h_every_round_others_rotate(self):
        cfg = copy.deepcopy(scanner.load_config())
        cfg["hotlist"]["gt_sleep_s"] = 0
        imp = M("i", 0)
        http = FakeHttp({"duration=1h": gt_body([imp])})
        called = []
        for _ in range(5):
            http.calls.clear()
            scanner.collect_hot_mints(http, cfg, None, gt_live=True)
            gt = [u for u in http.calls if "geckoterminal" in u]
            self.assertTrue(any("duration=1h" in u for u in gt), gt)
            self.assertEqual(len(gt), 2)    # 1h + 1 个轮换源
            called += [u for u in gt if "duration=1h" not in u]
        self.assertEqual(len(set(called)), 4)  # 其余 4 个源 4 轮轮完

    def test_cache_keeps_cross_source_dupes(self):
        cfg = copy.deepcopy(scanner.load_config())
        cfg["hotlist"]["gt_sleep_s"] = 0
        dup = M("d", 0)

        class H(FakeHttp):
            def get(self, url):
                if "token-boosts/top" in url:
                    return [{"chainId": "solana", "tokenAddress": dup}]
                return super().get(url)
        http = H({"duration=1h": gt_body([dup])})
        scanner.collect_hot_mints(http, cfg, None, gt_live=True)
        src = {}
        scanner.collect_hot_mints(http, cfg, None, gt_live=False, src_lists=src)
        self.assertIn(dup, src.get("gt_trend_1h") or [])   # 缓存读出也带 gt_trend_1h 标签
        self.assertIn(dup, src.get("dex_boost_top") or [])


class TestProcessRoundSelection(unittest.TestCase):
    def test_round_caps_and_traces(self):
        cfg = copy.deepcopy(scanner.load_config())
        cfg["scan"]["max_candidates_per_round"] = 3
        for k in ("viral", "breakout_recheck", "rh_scan", "meme_watch", "smart", "wallet_watch"):
            if isinstance(cfg.get(k), dict):
                cfg[k]["enabled"] = False
        hot = [M("h", i) for i in range(2)]
        other = [M("o", i) for i in range(4)]

        def fake_collect(http, c, stats=None, src_lists=None):
            for m in other:
                scanner._src_add(src_lists, "gt_new", m)
            if stats is not None:
                stats["cap"] = 3
            return list(other)

        def fake_hot(http, c, stats=None, gt_live=False, src_lists=None):
            for m in hot:
                scanner._src_add(src_lists, "gt_trend_1h", m)
            return list(hot)

        class H:
            def prefetch_ds_tokens(self, mints, n):
                return {}

            def get(self, url):
                return None
        stats = {"round_n": 1}
        with mock.patch.object(scanner, "collect_mints", fake_collect), \
                mock.patch.object(scanner, "collect_hot_mints", fake_hot), \
                mock.patch.object(scanner, "enrich_dexscreener", lambda h, m: None), \
                mock.patch.object(scanner, "load_hotlist_state", lambda: {}), \
                mock.patch.object(scanner, "save_hotlist_state", lambda s: None), \
                mock.patch.object(scanner, "rh_scan", None), mock.patch.object(scanner, "meme_watch", None):
            scanner.process_round(cfg, H(), {}, "", dry_run=True, stats=stats)
        self.assertEqual(stats["evaluated"], 3)
        self.assertEqual(stats["cut_by_cap"], 3)
        self.assertEqual(stats["collected"], 6)
        self.assertEqual(stats["hot_evaluated"], 2)   # 两个 GT 1h 都在前 3


class TestHotlistInsiders50(unittest.TestCase):
    """2026-11-04 Kyxos 亲口恢复 50（仅热榜轨）：热榜 14 过、62 拒；全局/主轨 14 仍拒。"""

    def test_prod_config(self):
        import hardgate
        cfg = scanner.load_config()
        self.assertEqual(cfg["hotlist"]["hardgate_overrides"]["insiders_max"], 50)
        self.assertEqual(cfg["hardgate"]["insiders"]["max"], 0)
        row = {"hg_insiders": 14}
        hot = scanner.hotlist_hg_cfg(cfg)
        self.assertTrue(hardgate.evaluate(row, hot, rules=["insiders"])["ok"])
        self.assertFalse(hardgate.evaluate({"hg_insiders": 62}, hot, rules=["insiders"])["ok"])
        self.assertFalse(hardgate.evaluate(row, cfg, rules=["insiders"])["ok"])   # 全局/主轨
        self.assertFalse(hardgate.evaluate(row, cfg)["ok"])
        self.assertEqual(cfg["hardgate"]["insiders"]["max"], 0)   # hotlist_hg_cfg 不污染原 cfg


class TestTrace(unittest.TestCase):
    def test_append_prune_summarize(self):
        d = Path(tempfile.mkdtemp())
        p = d / "t.jsonl"
        now = time.time()
        ct.append_rows([{"ts": now - 4 * 86400, "mint": "A", "o": "window"},
                        {"ts": now - 60, "mint": "A", "src": ["gt_new"], "o": "cut_by_cap"},
                        {"ts": now - 30, "mint": "A", "src": ["gt_trend_1h"], "o": "hot_veto:insiders"},
                        {"ts": now - 10, "mint": "A", "src": ["gt_trend_1h"], "o": "hot_veto:insiders"}], p)
        self.assertEqual(ct.prune(p, now=now), 1)
        rows = ct.rows_for(["A", "B"], 72, p, now=now)
        self.assertEqual(len(rows["A"]), 3)
        s = ct.summarize(rows["A"])
        self.assertEqual(s["top_outcome"], "hot_veto:insiders")
        self.assertIn("insiders", s["reason"])
        self.assertFalse(ct.summarize(rows["B"])["seen"])
        self.assertIn("从未", ct.summarize([])["reason"])

    def test_cli_runs(self):
        with mock.patch.object(ct, "TRACE_PATH", Path(tempfile.mkdtemp()) / "none.jsonl"):
            self.assertEqual(ct.cli(["X" * 44]), 0)


class TestMissReport(unittest.TestCase):
    def _pool(self, mint, pct, mc, name="FOO / SOL"):
        return {"attributes": {"name": name, "price_change_percentage": {"h24": str(pct)},
                               "market_cap_usd": str(mc), "reserve_in_usd": "80000",
                               "pool_created_at": "2026-11-03T21:18:08Z", "volume_usd": {"h24": "1000000"}},
                "relationships": {"base_token": {"data": {"id": "solana_" + mint}}}}

    def test_pick(self):
        pools = mr.parse_pools({"data": [self._pool("A", 1792, 690000), self._pool("B", 300, 900000),
                                         self._pool("C", 900, 200000), self._pool("D", 500, 2e6),
                                         self._pool("A", 1792, 650000)]}, "t")
        rows = {"A": [{"ts": time.time(), "mint": "A", "o": "cut_by_cap", "src": ["gt_trend_1h"]}]}
        out = mr.pick_misses(pools, lambda m: m == "D", rows)
        self.assertEqual([p["mint"] for p in out], ["A"])   # B 涨不够，C MC 小，D 推过
        self.assertEqual(out[0]["mult"], 18.9)
        self.assertIn("名额", out[0]["trace"]["reason"])
        md = mr.build_markdown("20261104", out)
        self.assertIn("`A`", md)
        tg = mr.build_tg("20261104", out, scanner._tg_esc, scanner._tg_code)
        self.assertIn("<code>A</code>", tg)

    def test_liq_min_drops_fake_pools(self):
        pool = self._pool("Q", 900, 5e6)
        pool["attributes"]["reserve_in_usd"] = "2"
        out = mr.pick_misses(mr.parse_pools({"data": [pool]}, "t"), lambda m: False, {}, liq_min=20000)
        self.assertEqual(out, [])

    def test_empty_never_seen(self):
        pools = mr.parse_pools({"data": [self._pool("Z", 600, 800000)]}, "t")
        out = mr.pick_misses(pools, lambda m: False, {})
        self.assertIn("从未", out[0]["trace"]["reason"])


GTA = "DSKM3d518BBaQShSKqaqZcG1XMRf81UFB6a1eavhSTNK"


def _row(mint, *, vol_1h=0, vol_5m=0, buys_5m=0, mc=80000, liq=30000, age_h=2.0, symbol="GTACOIN"):
    return {"mint": mint, "symbol": symbol, "name": symbol, "mc": mc, "liq": liq, "age_h": age_h,
            "vol_1h": vol_1h, "vol_5m": vol_5m, "vol_6h": 0, "vol_24h": 0, "buys_5m": buys_5m,
            "sells_5m": 0, "buys_1h": 0, "sells_1h": 0, "buys_sells": 0, "txns_1h": 0,
            "chg_h1": 0, "chg_h6": 0, "chg_h24": 0, "price_usd": "0.001"}


class TestVolLowNegCache(unittest.TestCase):
    """2026-11-15：过时 prefilter:vol_low 负缓存不得挡住后来已放量的盘；硬否决仍可缓存。"""

    def _neg_soft_from_cache(self, m):
        v = callmeter.METER.cache.get("nsoft:" + m)
        if v is callmeter.MISS:
            return None
        return ct.usable_soft_neg(v)

    def test_first_seen_vol_low_not_cached(self):
        self.assertFalse(ct.soft_neg_eligible("prefilter:vol_low"))
        callmeter.METER.cache.set("nsoft:" + GTA, "prefilter:vol_low", 1800)
        src = {"dex_profiles": [GTA]}
        keep, tail, skips = scanner.select_candidates(
            src, 80, lambda m: None, self._neg_soft_from_cache, set())
        self.assertEqual(keep, [GTA])
        self.assertNotIn(GTA, skips)

    def test_stale_vol_low_cache_does_not_skip_later_high_vol(self):
        """后来成交/市值已高：即使缓存里还留着旧 vol_low，也要进入本轮检查。"""
        callmeter.METER.cache.set("nsoft:" + GTA, "prefilter:vol_low", 1800)
        src = {"dex_profiles": [GTA], "gt_trend_6h": [GTA]}
        keep, tail, skips = scanner.select_candidates(
            src, 80, lambda m: None, self._neg_soft_from_cache, set())
        self.assertIn(GTA, keep)
        self.assertNotIn(GTA, skips)
        self.assertFalse(any(str(v).startswith("neg_cache:") for v in skips.values()))

    def test_hard_veto_still_cached(self):
        other = M("h", 0)
        callmeter.METER.cache.set("nsoft:" + other, "hot_veto:insiders", 1800)
        callmeter.METER.cache.set("nsoft:" + GTA, "gate:激进:insiders", 1800)
        src = {"dex_profiles": [other, GTA]}
        keep, tail, skips = scanner.select_candidates(
            src, 80, lambda m: None, self._neg_soft_from_cache, set())
        self.assertEqual(keep, [])
        self.assertEqual(skips[other], "neg_cache:hot_veto:insiders")
        self.assertEqual(skips[GTA], "neg_cache:gate:激进:insiders")

    def test_gtacoin_replay_not_missed_by_stale_vol_low(self):
        """复现 $gtacoin：先 vol_low，再留下 30min 缓存；放量后只在 6h/boost 源上也应复评，不能只因旧缓存漏掉。"""
        cfg = copy.deepcopy(scanner.load_config())
        for k in ("viral", "breakout_recheck", "rh_scan", "meme_watch", "smart", "wallet_watch"):
            if isinstance(cfg.get(k), dict):
                cfg[k]["enabled"] = False
        cfg["candidate_trace"] = {"enabled": False}
        callmeter.METER.cache.set("nsoft:" + GTA, "prefilter:vol_low", 1800)

        rows = {GTA: _row(GTA, vol_1h=200000, vol_5m=40000, buys_5m=20, mc=549000, liq=58000, age_h=22.0)}
        enriched = []

        def fake_collect(http, c, stats=None, src_lists=None):
            scanner._src_add(src_lists, "gt_trend_6h", GTA)
            scanner._src_add(src_lists, "dex_boost_top", GTA)
            if stats is not None:
                stats["cap"] = 80
            return [GTA]

        def fake_hot(http, c, stats=None, gt_live=False, src_lists=None):
            return []

        def fake_enrich(http, mint):
            enriched.append(mint)
            return rows.get(mint)

        class H:
            def prefetch_ds_tokens(self, mints, n):
                return {}

            def get(self, url):
                return None

            def post_json(self, url, payload):
                return None

        stats = {"round_n": 1, "cap": 80}
        with mock.patch.object(scanner, "collect_mints", fake_collect),                 mock.patch.object(scanner, "collect_hot_mints", fake_hot),                 mock.patch.object(scanner, "enrich_dexscreener", fake_enrich),                 mock.patch.object(scanner, "load_hotlist_state", lambda: {}),                 mock.patch.object(scanner, "save_hotlist_state", lambda s: None),                 mock.patch.object(scanner, "rh_scan", None), mock.patch.object(scanner, "meme_watch", None):
            scanner.process_round(cfg, H(), {}, "", dry_run=True, stats=stats)
        self.assertIn(GTA, enriched)  # 走到了 Dex 复评，没有被旧 vol_low 缓存跳过
        self.assertEqual(stats.get("neg_soft_skip") or 0, 0)
        self.assertGreaterEqual(stats.get("evaluated") or 0, 1)

    def test_process_round_records_vol_low_and_does_not_write_cache(self):
        cfg = copy.deepcopy(scanner.load_config())
        for k in ("viral", "breakout_recheck", "rh_scan", "meme_watch", "smart", "wallet_watch"):
            if isinstance(cfg.get(k), dict):
                cfg[k]["enabled"] = False
        cfg["candidate_trace"] = {"enabled": False}
        mint = M("v", 0)
        # 清掉可能残留的条目
        callmeter.METER.cache.invalidate("nsoft:" + mint)

        def fake_collect(http, c, stats=None, src_lists=None):
            scanner._src_add(src_lists, "dex_profiles", mint)
            if stats is not None:
                stats["cap"] = 80
            return [mint]

        class H:
            def prefetch_ds_tokens(self, mints, n):
                return {}

            def get(self, url):
                return None

        writes = []
        real_set = callmeter.METER.cache.set

        def spy_set(key, value, ttl):
            writes.append((key, value, ttl))
            return real_set(key, value, ttl)

        stats = {"round_n": 1, "cap": 80}
        with mock.patch.object(scanner, "collect_mints", fake_collect),                 mock.patch.object(scanner, "collect_hot_mints", lambda *a, **k: []),                 mock.patch.object(scanner, "enrich_dexscreener",
                                  lambda h, m: _row(m, vol_1h=100, vol_5m=10, buys_5m=0, mc=80000, age_h=2.0)),                 mock.patch.object(scanner, "load_hotlist_state", lambda: {}),                 mock.patch.object(scanner, "save_hotlist_state", lambda s: None),                 mock.patch.object(scanner, "save_carry", lambda mints: None),                 mock.patch.object(scanner, "load_carry", lambda: []),                 mock.patch.object(scanner, "rh_scan", None), mock.patch.object(scanner, "meme_watch", None),                 mock.patch.object(scanner, "flush_susie_outbox", lambda *a, **k: None),                 mock.patch.object(scanner, "flush_tg_outbox", lambda *a, **k: {}),                 mock.patch.object(callmeter.METER.cache, "set", spy_set):
            scanner.process_round(cfg, H(), {}, "", dry_run=False, stats=stats)
        nsoft_writes = [(k, v) for k, v, _ in writes if k == "nsoft:" + mint]
        self.assertEqual(nsoft_writes, [])
        v = callmeter.METER.cache.get("nsoft:" + mint)
        self.assertIs(v, callmeter.MISS)


class TestMissReasonPrefersLastReal(unittest.TestCase):
    def test_gtacoin_like_not_labeled_neg_cache(self):
        now = time.time()
        rows = ([{"ts": now - 3600, "mint": GTA, "o": "prefilter:vol_low", "src": ["gt_trend_1h"]}] * 25
                + [{"ts": now - 1800, "mint": GTA, "o": "neg_cache:prefilter:vol_low", "src": ["gt_trend_6h"]}] * 43
                + [{"ts": now - 60, "mint": GTA, "o": "hot_veto:insiders", "src": ["dex_boost_top"]}]
                + [{"ts": now - 10, "mint": GTA, "o": "hot_veto:insiders/liq_mc", "src": ["dex_boost_top"]}])
        s = ct.summarize(rows)
        self.assertEqual(s["top_outcome"], "neg_cache:prefilter:vol_low")
        self.assertEqual(s["last_real_outcome"], "hot_veto:insiders/liq_mc")
        self.assertIn("硬门槛否决", s["reason"])
        self.assertIn("insiders/liq_mc", s["reason"])
        self.assertNotIn("负缓存跳过", s["reason"])

    def test_all_cache_skips_unwrap_reason(self):
        now = time.time()
        rows = [{"ts": now - i, "mint": "A", "o": "neg_cache:hot_veto:concentration"} for i in range(10)]
        s = ct.summarize(rows)
        self.assertIn("硬门槛否决", s["reason"])
        self.assertIn("concentration", s["reason"])
        self.assertNotIn("负缓存跳过", s["reason"])


if __name__ == "__main__":
    unittest.main()
