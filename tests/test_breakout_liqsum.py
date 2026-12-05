"""2026-11-04：全池流动性合计 + 【突破重检】观察名单。纯离线（假 Http），零网络。"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import breakout  # noqa: E402
import liqsum  # noqa: E402

MINT = "A" * 44
MINT2 = "B" * 44


class FakeHttp:
    def __init__(self, mapping=None):
        self.mapping = mapping or {}
        self.calls = []

    def get(self, url, **kw):
        self.calls.append(url)
        for k, v in self.mapping.items():
            if k in url:
                return v
        return None


def pair(addr, liq, base=MINT, chain="solana", **kw):
    p = {"chainId": chain, "pairAddress": addr, "liquidity": ({"usd": liq} if liq is not None else {}),
         "baseToken": {"address": base, "symbol": "AAA", "name": "Aaa"}}
    p.update(kw)
    return p


# --------------------------------------------------------------------------- liqsum
class TestLiqSum(unittest.TestCase):
    def setUp(self):
        liqsum.configure({"liquidity": {"sum_all_pools": True}})

    def tearDown(self):
        liqsum.configure({})

    def test_sum_dedupe_missing_other_chain_quote(self):
        pairs = [
            pair("P1", 30000), pair("P2", 12000.5), pair("P2", 12000.5),       # 重复 pairAddress
            pair("P3", None),                                                   # 缺失按 0
            pair("P4", 99999, chain="robinhood"),                               # 其它链
            pair("P5", 77777, base="So11111111111111111111111111111111111111112"),  # 本币在 quote 侧
        ]
        total, n = liqsum.sum_pools(pairs, MINT, "solana")
        self.assertAlmostEqual(total, 42000.5)
        self.assertEqual(n, 3)

    def test_no_match(self):
        self.assertEqual(liqsum.sum_pools([pair("P1", 1, base=MINT2)], MINT, "solana"), (None, 0))

    def test_evm_case_insensitive(self):
        ca = "0xAbCdEf0000000000000000000000000000000001"
        pairs = [pair("0xP1", 100, base=ca.lower(), chain="robinhood"), pair("0xp1", 100, base=ca, chain="robinhood"),
                 pair("0xP2", 50, base=ca.upper().replace("0X", "0x"), chain="robinhood")]
        self.assertEqual(liqsum.sum_pools(pairs, ca, "robinhood"), (150.0, 2))

    def test_disabled_fallback(self):
        liqsum.configure({"liquidity": {"sum_all_pools": False}})
        row = liqsum.apply({"liq": 30000.0}, [pair("P1", 30000), pair("P2", 5000)], MINT, "solana")
        self.assertEqual(row["liq"], 30000.0)
        self.assertEqual(row["liq_pools"], 2)
        self.assertEqual(liqsum.pools_suffix(row), "")

    def test_suffix(self):
        self.assertEqual(liqsum.pools_suffix({"liq_pools": 3}), "(3池)")
        self.assertEqual(liqsum.pools_suffix({"liq_pools": 1}), "")

    def test_scanner_enrich_uses_sum_but_main_pool_price(self):
        import scanner
        main = pair("MAIN", 30000, priceUsd="0.002", marketCap=300000, volume={"h1": 5000, "h24": 24000},
                    url="https://dexscreener.com/solana/main", dexId="raydium")
        side = pair("SIDE", 15000, priceUsd="0.0021", marketCap=310000, volume={"h1": 999999}, dexId="meteora")
        http = FakeHttp({f"tokens/{MINT}": {"pairs": [side, main]}})
        row = scanner.enrich_dexscreener(http, MINT)
        self.assertEqual(row["liq"], 45000.0)
        self.assertEqual(row["liq_main"], 30000.0)
        self.assertEqual(row["liq_pools"], 2)
        self.assertEqual(row["price_usd"], "0.002")
        self.assertEqual(row["vol_1h"], 5000.0)
        self.assertEqual(row["pair_address"], "MAIN")
        self.assertIn("(2池)", scanner.build_message("激进", dict(row, holders=1), "x"))
        # Liq/MC 硬门槛用合计：45k/300k=15% 过；主池 30k/300k=10% 也过；改 MC 让只有合计能过
        import hardgate
        r2 = dict(row, mc=400000.0)  # 合计 11.25% ≥10% 过；主池 7.5% 会被拒
        st, _ = hardgate.rule_liq_mc(r2["liq"], r2["mc"], {"min_ratio": 0.10})
        self.assertEqual(st, "pass")

    def test_scanner_enrich_disabled_keeps_main(self):
        import scanner
        liqsum.configure({"liquidity": {"sum_all_pools": False}})
        http = FakeHttp({f"tokens/{MINT}": {"pairs": [pair("MAIN", 30000), pair("SIDE", 15000)]}})
        self.assertEqual(scanner.enrich_dexscreener(http, MINT)["liq"], 30000.0)

    def test_rh_enrich_sum(self):
        import rh_scan
        ca = "0x" + "a" * 40
        http = FakeHttp({f"tokens/{ca}": {"pairs": [
            pair("0xp1", 50000, base=ca, chain="robinhood", marketCap=120000, priceUsd="0.01"),
            pair("0xp2", 20000, base=ca, chain="robinhood"),
            pair("0xp3", 999999, base=ca, chain="solana"),
        ]}})
        row = rh_scan.enrich_rh(http, ca)
        self.assertEqual(row["liq"], 70000.0)
        self.assertEqual(row["liq_main"], 50000.0)
        self.assertEqual(row["mc"], 120000)

    def test_xheat_best_pair_sum(self):
        import x_heat
        http = FakeHttp({MINT: {"pairs": [pair("P1", 40000, marketCap=1e6), pair("P2", 10000)]}})
        row = x_heat.best_sol_pair(http, MINT)
        self.assertEqual(row["liq"], 50000.0)
        self.assertEqual(row["liq_pools"], 2)


# --------------------------------------------------------------------------- breakout pure logic
class TestBreakoutLogic(unittest.TestCase):
    def test_add_ingest_prune_due(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as d:
            nm = Path(d) / "near_miss.jsonl"
            rows = [
                {"ts": now - 3600, "track": "激进", "symbol": "AAA", "mint": MINT, "gate": "liq_min", "detail": "x"},
                {"ts": now - 80 * 3600, "track": "激进", "symbol": "OLD", "mint": "C" * 44, "gate": "mc_min"},
                {"ts": now - 10, "track": "RH", "symbol": "EVM", "mint": "0x" + "b" * 40, "gate": "liq"},
            ]
            nm.write_text("".join(json.dumps(r) + "\n" for r in rows))
            st = {"watch": {}, "nm_offset": 0}
            self.assertEqual(breakout.ingest_near_miss(st, nm, now=now, hours=72), 1)
            self.assertIn(MINT, st["watch"])
            self.assertNotIn("C" * 44, st["watch"])      # 超 72h
            # 增量：再读不重复；追加一行才新增
            self.assertEqual(breakout.ingest_near_miss(st, nm, now=now), 0)
            with open(nm, "a") as f:
                f.write(json.dumps({"ts": now, "track": "热榜", "symbol": "BBB", "mint": MINT2, "gate": "g"}) + "\n")
            self.assertEqual(breakout.ingest_near_miss(st, nm, now=now), 1)
            breakout.add(st, "D" * 44, symbol="DDD", source="hardgate:激进", ts=now - 73 * 3600)
            st["watch"][MINT2]["dead"] = "Liq1<3000"
            breakout.add(st, "E" * 44, source="tighten:稳健", ts=now)
            seen = {"E" * 44: {"track": "热榜"}}
            pr = breakout.prune(st, now=now, hours=72, seen=seen)
            self.assertEqual(pr["expired"], 1)
            self.assertEqual(pr["dead"], 1)
            self.assertEqual(pr["pushed_elsewhere"], 1)
            self.assertEqual(list(st["watch"]), [MINT])
            # dead 不复活
            st["watch"][MINT]["dead"] = "x"
            self.assertFalse(breakout.add(st, MINT, ts=now))

    def test_due_limit_interval(self):
        now = 1_800_000_000.0
        st = {"watch": {}}
        for i in range(40):
            m = chr(65 + i % 26) * 43 + str(i % 10) if i < 26 else ("Z" * 42 + f"{i:02d}")
            breakout.add(st, m, ts=now)
            st["watch"][m]["last_check_ts"] = now - i * 100
        d = breakout.due(st, now=now, limit=30, interval_s=600)
        self.assertEqual(len(d), 30)
        self.assertTrue(all(now - st["watch"][m]["last_check_ts"] >= 600 for m in d))
        self.assertEqual(st["watch"][d[0]]["last_check_ts"], now - 3900)  # 最久没查的优先

    def test_vol_spike(self):
        self.assertEqual(breakout.vol_spike({"vol_1h": 3100, "vol_24h": 24000})[0], True)   # 3100 > 1000×3
        self.assertEqual(breakout.vol_spike({"vol_1h": 3000, "vol_24h": 24000})[0], False)  # 等于不算
        self.assertEqual(breakout.vol_spike({"vol_1h": 5000, "vol_24h": 0})[0], False)
        self.assertEqual(breakout.vol_spike({"vol_1h": 3100, "vol_24h": 24000}, vol_1h_min=5000)[0], False)

    def test_range_ceiling_excludes_current_and_old(self):
        now = 1_800_000_000.0
        cs = 14400
        ohlcv = [
            [now - 1000, 1, 9.9, 1, 9.0, 1],          # 当前未收 K（含突破）→ 排除
            [now - cs - 10, 1, 2.0, 1, 1.8, 1],
            [now - 3 * cs, 1, 2.5, 1, 1.5, 1],
            [now - 8 * 86400, 1, 50, 1, 40, 1],      # >7 天 → 排除
        ]
        self.assertEqual(breakout.range_ceiling(ohlcv, now=now, days=7, candle_s=cs, mode="high"), (2.5, 2))
        self.assertEqual(breakout.range_ceiling(ohlcv, now=now, days=7, candle_s=cs, mode="close"), (1.8, 2))
        self.assertEqual(breakout.range_ceiling([], now=now), (None, 0))
        self.assertTrue(breakout.is_breakout("2.6", 2.5))
        self.assertFalse(breakout.is_breakout("2.5", 2.5))
        self.assertFalse(breakout.is_breakout(None, 2.5))

    def test_parse_and_url(self):
        c = breakout.cfg_of({})
        u = breakout.ohlcv_url("POOL", c)
        self.assertIn("/pools/POOL/ohlcv/hour?aggregate=4&limit=44", u)
        self.assertIn("token=base", u)
        self.assertIn(f"token={MINT}", breakout.ohlcv_url("POOL", c, token=MINT))
        import callmeter
        self.assertEqual(callmeter.classify(u), ("geckoterminal", "gt_ohlcv"))
        self.assertEqual(breakout.parse_ohlcv({"data": {"attributes": {"ohlcv_list": [[1, 2, 3, 4, 5, 6]]}}}),
                         [[1, 2, 3, 4, 5, 6]])
        self.assertEqual(breakout.parse_ohlcv(None), [])

    def test_can_push_24h(self):
        now = 1_800_000_000.0
        self.assertTrue(breakout.can_push({}, now=now))
        self.assertFalse(breakout.can_push({"last_push_ts": now - 3600}, now=now))
        self.assertTrue(breakout.can_push({"last_push_ts": now - 25 * 3600}, now=now))
        self.assertFalse(breakout.can_push({}, now=now, journal_rows=[{"track": "突破重检", "ts": now - 60}]))
        self.assertTrue(breakout.can_push({}, now=now, journal_rows=[{"track": "热榜", "ts": now - 60}]))

    def test_dead_reason(self):
        c = breakout.cfg_of({})
        self.assertTrue(breakout.dead_reason({"liq": 100, "mc": 50000}, c))
        self.assertTrue(breakout.dead_reason({"liq": 50000, "mc": 5000}, c))
        self.assertEqual(breakout.dead_reason({"liq": 50000, "mc": 500000}, c), "")

    def test_enabled_switch(self):
        self.assertFalse(breakout.enabled({}))
        self.assertTrue(breakout.enabled({"breakout_recheck": {"enabled": True}}))


# --------------------------------------------------------------------------- breakout integration
class TestBreakoutRecheck(unittest.TestCase):
    def _setup(self, now):
        import scanner
        liqsum.configure({})
        cs = 14400
        ohlcv = {"data": {"attributes": {"ohlcv_list":
                 [[now - 100, 1, 0.003, 1, 0.003, 1]] + [[now - cs * (i + 1) - 5, 1, 0.0015, 1, 0.0014, 1] for i in range(10)]}}}
        dex = {"pairs": [pair("MAINPOOL", 40000, priceUsd="0.002", marketCap=400000,
                              volume={"h1": 6000, "h24": 24000}, url="https://dexscreener.com/solana/x"),
                         pair("SIDE", 10000)]}
        http = FakeHttp({"/ohlcv/": ohlcv, f"tokens/{MINT}": dex})
        cfg = {"telegram": {"chat_id": 1}, "breakout_recheck": {"enabled": True}, "hardgate": {"enabled": True},
               "generic_symbols": []}
        st = {"watch": {}, "nm_offset": 0}
        breakout.add(st, MINT, symbol="AAA", source="near_miss:激进/liq_min", ts=now - 3600)
        return scanner, http, cfg, st

    def _patches(self, scanner, rc=None, hg_ok=True):
        rc = rc if rc is not None else {"rugged": False, "critical": False, "score_normalised": 10,
                                        "holders": 500, "raw": {}}
        return [
            mock.patch.object(scanner, "check_rpc_authorities",
                              return_value={"mintAuthority": None, "freezeAuthority": None}),
            mock.patch.object(scanner, "rugcheck_report", return_value=rc),
            mock.patch.object(scanner.hardgate, "evaluate",
                              return_value={"ok": hg_ok, "fails": [] if hg_ok else [("insiders", "3")],
                                            "warns": [], "missing": [], "details": {}}),
            mock.patch.object(scanner, "save_seen"),
            mock.patch.object(scanner, "send_telegram", return_value=True),
            mock.patch.object(scanner, "post_susie_webhook", return_value=True),
            mock.patch.object(scanner.alert_journal, "append_alert"),
            mock.patch.object(scanner.alert_journal, "prior_alerts", return_value=[]),
        ]

    def _run(self, scanner, http, cfg, st, seen, webhook="", **pkw):
        ps = self._patches(scanner, **pkw)
        ms = [p.start() for p in ps]
        try:
            stats = {"tracks": {}}
            n = scanner.run_breakout_recheck(cfg, http, seen, "tok", 1, webhook, st, stats=stats, sym_cd=None)
            return n, stats, ms
        finally:
            for p in ps:
                p.stop()

    def test_hit_pushes_tg_once_and_not_susie_when_empty(self):
        now = time.time()
        scanner, http, cfg, st = self._setup(now)
        seen = {}
        n, stats, ms = self._run(scanner, http, cfg, st, seen)
        self.assertEqual(n, 1)
        send_tg, susie, journal = ms[4], ms[5], ms[6]
        self.assertEqual(send_tg.call_count, 1)
        msg = send_tg.call_args[0][3]
        self.assertIn("【突破重检】", msg)
        self.assertIn(f"<code>{MINT}</code>", msg)
        self.assertIn("(2池)", msg)
        self.assertIn("RugCheck</a>", msg)
        susie.assert_not_called()                      # susie_webhook_url 为空 → 不推 Susie
        self.assertEqual(journal.call_args.kwargs["track"], "突破重检")
        self.assertEqual(seen[MINT]["track"], "突破重检")
        self.assertEqual(stats["breakout"]["hits"], 1)
        self.assertEqual(sum(1 for u in http.calls if "/ohlcv/" in u), 1)
        self.assertTrue(any(f"token={MINT}" in u for u in http.calls if "/ohlcv/" in u))
        # 24h 内同 CA 不再推（即使再次放量突破）；上沿走缓存不再拉 GT
        st["watch"][MINT]["last_check_ts"] = 0
        n2, stats2, ms2 = self._run(scanner, http, cfg, st, seen)
        self.assertEqual(n2, 0)
        ms2[4].assert_not_called()
        self.assertEqual(sum(1 for u in http.calls if "/ohlcv/" in u), 1)

    def test_susie_when_webhook_set(self):
        now = time.time()
        scanner, http, cfg, st = self._setup(now)
        n, _, ms = self._run(scanner, http, cfg, st, {}, webhook="https://example.invalid/hook")
        self.assertEqual(n, 1)
        self.assertEqual(ms[5].call_count, 1)
        self.assertEqual(ms[5].call_args[0][2]["track_cn"], "突破重检")

    def test_safety_veto_blocks(self):
        now = time.time()
        scanner, http, cfg, st = self._setup(now)
        n, stats, ms = self._run(scanner, http, cfg, st, {}, rc={"rugged": True, "raw": {}})
        self.assertEqual(n, 0)
        ms[4].assert_not_called()
        self.assertTrue(st["watch"][MINT].get("dead"))

    def test_hardgate_veto_blocks(self):
        now = time.time()
        scanner, http, cfg, st = self._setup(now)
        n, stats, ms = self._run(scanner, http, cfg, st, {}, hg_ok=False)
        self.assertEqual(n, 0)
        ms[4].assert_not_called()
        self.assertFalse(st["watch"][MINT].get("dead"))

    def test_rugcheck_missing_blocks(self):
        now = time.time()
        scanner, http, cfg, st = self._setup(now)
        ps = self._patches(scanner)
        ms = [p.start() for p in ps]
        try:
            with mock.patch.object(scanner, "rugcheck_report", return_value=None):
                n = scanner.run_breakout_recheck(cfg, http, {}, "tok", 1, "", st, stats={"tracks": {}})
        finally:
            for p in ps:
                p.stop()
        self.assertEqual(n, 0)
        ms[4].assert_not_called()

    def test_no_spike_no_gt_call(self):
        now = time.time()
        scanner, http, cfg, st = self._setup(now)
        http.mapping[f"tokens/{MINT}"]["pairs"][0]["volume"] = {"h1": 2000, "h24": 24000}
        n, stats, ms = self._run(scanner, http, cfg, st, {})
        self.assertEqual(n, 0)
        self.assertFalse(any("/ohlcv/" in u for u in http.calls))

    def test_no_breakout_below_ceiling(self):
        now = time.time()
        scanner, http, cfg, st = self._setup(now)
        http.mapping[f"tokens/{MINT}"]["pairs"][0]["priceUsd"] = "0.0014"
        n, stats, ms = self._run(scanner, http, cfg, st, {})
        self.assertEqual(n, 0)
        self.assertEqual(stats["breakout"]["hits"], 0)

    def test_dead_pool_dropped(self):
        now = time.time()
        scanner, http, cfg, st = self._setup(now)
        http.mapping[f"tokens/{MINT}"] = {"pairs": [pair("MAINPOOL", 500, marketCap=400000, priceUsd="0.002",
                                                         volume={"h1": 9000, "h24": 24000})]}
        n, stats, ms = self._run(scanner, http, cfg, st, {})
        self.assertEqual(n, 0)
        self.assertTrue(st["watch"][MINT]["dead"])
        breakout.prune(st, hours=72)
        self.assertNotIn(MINT, st["watch"])

    def test_check_cap(self):
        now = time.time()
        scanner, http, cfg, st = self._setup(now)
        for i in range(50):
            breakout.add(st, ("Q" * 42) + f"{i:02d}", ts=now)
        cfg["breakout_recheck"]["max_checks_per_round"] = 30
        _, stats, _ = self._run(scanner, http, cfg, st, {})
        self.assertEqual(stats["breakout"]["checked"], 30)


if __name__ == "__main__":
    unittest.main()
