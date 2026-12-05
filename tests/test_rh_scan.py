"""Unit tests for Robinhood (RH) scan track — no live network required for pure helpers."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import rh_scan  # noqa: E402


class FakeHttp:
    def __init__(self, mapping=None):
        self.mapping = mapping or {}
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        for k, v in self.mapping.items():
            if k in url:
                return v
        return None


CFG = {
    "rh": {
        "enabled": True,
        "use_gt": True,
        "use_goplus": True,
        "block_honeypot": True,
        "block_blacklist": True,
        "block_risky_flags": True,
        "block_goplus_flags": ["owner_change_balance"],
        "push_susie": False,
        "max_candidates_per_round": 10,
        "max_pushes_per_round": 2,
        "age_hours_min": 0.1,
        "age_hours_max": 200,
        "mc_min": 30000,
        "mc_max": 8000000,
        "liq_min": 10000,
        "vol_1h_min": 10000,
        "buys_sells_min": 0.9,
        "buys_sells_max": 8.0,
        "liq_mc_min_ratio": 0.05,
        "ignore_addresses": [
            "0x0bd7d308f8e1639fab988df18a8011f41eacad73",
            "0x5fc5360d0400a0fd4f2af552add042d716f1d168",
        ],
        "goplus_chain_id": 4663,
    },
    "ignore_mints": [],
}


class TestRhHelpers(unittest.TestCase):
    def test_seen_key(self):
        self.assertEqual(rh_scan.seen_key("0xAbC"), "rh:0xabc")
        self.assertTrue(rh_scan.seen_key("0x385f4f8ae47651ce5f58f5265395a669f8281e18").startswith("rh:0x"))

    def test_is_rh_ca(self):
        self.assertTrue(rh_scan._is_rh_ca("0x385f4f8ae47651ce5f58f5265395a669f8281e18"))
        self.assertFalse(rh_scan._is_rh_ca("So11111111111111111111111111111111111111112"))
        self.assertFalse(rh_scan._is_rh_ca("0xshort"))

    def test_collect_filters_chain_and_ignore(self):
        http = FakeHttp({
            "token-profiles": [
                {"chainId": "solana", "tokenAddress": "So11111111111111111111111111111111111111112"},
                {"chainId": "robinhood", "tokenAddress": "0x1111111111111111111111111111111111111111"},
                {"chainId": "robinhood", "tokenAddress": "0x0bd7d308f8e1639fab988df18a8011f41eacad73"},  # WETH ignore
            ],
            "token-boosts/top": [
                {"chainId": "robinhood", "tokenAddress": "0x2222222222222222222222222222222222222222"},
            ],
            "token-boosts/latest": [],
            "new_pools": {"data": [
                {"relationships": {"base_token": {"data": {"id": "robinhood_0x3333333333333333333333333333333333333333"}}}},
            ]},
            "trending_pools": {"data": []},
        })
        cas = rh_scan.collect_rh_cas(http, CFG)
        self.assertIn("0x1111111111111111111111111111111111111111", cas)
        self.assertIn("0x2222222222222222222222222222222222222222", cas)
        self.assertIn("0x3333333333333333333333333333333333333333", cas)
        self.assertNotIn("0x0bd7d308f8e1639fab988df18a8011f41eacad73", cas)
        self.assertTrue(all(c.startswith("0x") and len(c) == 42 for c in cas))

    def test_enrich_picks_robinhood_base(self):
        ca = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        http = FakeHttp({
            f"tokens/{ca}": {
                "pairs": [
                    {"chainId": "solana", "liquidity": {"usd": 999999}, "baseToken": {"address": ca, "symbol": "X"}},
                    {
                        "chainId": "robinhood",
                        "liquidity": {"usd": 50000},
                        "volume": {"h1": 20000, "m5": 1000},
                        "txns": {"h1": {"buys": 40, "sells": 20}, "m5": {"buys": 5, "sells": 2}},
                        "marketCap": 120000,
                        "pairCreatedAt": None,
                        "dexId": "uniswap",
                        "url": "https://dexscreener.com/robinhood/0xpair",
                        "baseToken": {"address": ca, "symbol": "FOO", "name": "Foo"},
                        "priceChange": {"h1": 12},
                        "priceUsd": "0.01",
                    },
                ]
            }
        })
        row = rh_scan.enrich_rh(http, ca)
        self.assertIsNotNone(row)
        self.assertEqual(row["symbol"], "FOO")
        self.assertEqual(row["chain"], "robinhood")
        self.assertEqual(row["mc"], 120000)
        self.assertEqual(row["liq"], 50000)
        self.assertTrue(row["pair_url"].endswith("0xpair") or "robinhood" in row["pair_url"])

    def test_passes_and_message_tag(self):
        row = {
            "mint": "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "symbol": "FOO",
            "mc": 120000,
            "liq": 50000,
            "vol_1h": 25000,
            "vol_5m": 2000,
            "buys_1h": 40,
            "sells_1h": 20,
            "buys_sells": 2.0,
            "age_h": 3.0,
            "platform": "uniswap",
            "dexId": "uniswap",
            "pair_url": "https://dexscreener.com/robinhood/x",
        }
        ok, why = rh_scan.passes_rh(row, CFG, {"ok": True, "holder_count": None})
        self.assertTrue(ok, why)
        msg = rh_scan.build_rh_message(row, why, {"ok": True, "is_honeypot": "0", "flags": []})
        self.assertTrue(msg.startswith("【RH】"))
        self.assertIn("Robinhood", msg)
        self.assertIn("未跑 RugCheck", msg)
        self.assertNotIn("【热榜】", msg)
        self.assertNotIn("【激进】", msg)

    def test_honeypot_blocks_push(self):
        ca = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        pair = {
            "chainId": "robinhood",
            "liquidity": {"usd": 50000},
            "volume": {"h1": 30000, "m5": 2000},
            "txns": {"h1": {"buys": 50, "sells": 20}, "m5": {"buys": 5, "sells": 2}},
            "marketCap": 150000,
            "pairCreatedAt": None,
            "dexId": "univ3",
            "url": "https://dexscreener.com/robinhood/p",
            "baseToken": {"address": ca, "symbol": "BAD", "name": "Bad"},
            "priceChange": {},
            "priceUsd": "0.02",
        }
        http = FakeHttp({
            "token-profiles": [{"chainId": "robinhood", "tokenAddress": ca}],
            "token-boosts/top": [],
            "token-boosts/latest": [],
            "new_pools": {"data": []},
            "trending_pools": {"data": []},
            f"tokens/{ca}": {"pairs": [pair]},
            "token_security": {
                "code": 1,
                "result": {ca: {"is_honeypot": "1", "is_blacklisted": "0", "transfer_pausable": "0"}},
            },
        })
        sent = []

        def send_tg(*a, **k):
            sent.append(k)
            return True

        stats = {"tracks": {}}
        n = rh_scan.process_rh_round(
            CFG, http, {}, "tok", 1, send_tg=send_tg, dry_run=False, stats=stats,
        )
        self.assertEqual(n, 0)
        self.assertEqual(stats.get("rh_reject_honeypot"), 1)
        self.assertEqual(sent, [])

    def test_seen_dedupe_prefix(self):
        ca = "0xcccccccccccccccccccccccccccccccccccccccc"
        pair = {
            "chainId": "robinhood",
            "liquidity": {"usd": 50000},
            "volume": {"h1": 30000, "m5": 2000},
            "txns": {"h1": {"buys": 50, "sells": 20}, "m5": {"buys": 5, "sells": 2}},
            "marketCap": 150000,
            "pairCreatedAt": None,
            "dexId": "univ3",
            "url": "https://dexscreener.com/robinhood/p",
            "baseToken": {"address": ca, "symbol": "OK", "name": "Ok"},
            "priceChange": {},
            "priceUsd": "0.02",
        }
        http = FakeHttp({
            "token-profiles": [{"chainId": "robinhood", "tokenAddress": ca}],
            "token-boosts/top": [],
            "token-boosts/latest": [],
            "new_pools": {"data": []},
            "trending_pools": {"data": []},
            f"tokens/{ca}": {"pairs": [pair]},
            "token_security": {
                "code": 1,
                "result": {ca: {
                    "is_honeypot": "0", "is_blacklisted": "0", "transfer_pausable": "0",
                    "owner_change_balance": "0", "can_take_back_ownership": "0",
                }},
            },
        })
        seen = {rh_scan.seen_key(ca): {"track": "RH"}}
        stats = {"tracks": {}}
        n = rh_scan.process_rh_round(
            CFG, http, seen, "tok", 1, send_tg=lambda *a, **k: True, dry_run=False, stats=stats,
        )
        self.assertEqual(n, 0)
        self.assertEqual(stats.get("rh_seen_skip"), 1)

    def test_vol_liq_and_mc_gates(self):
        row = {
            "mint": "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "symbol": "FOO",
            "mc": 120000,
            "liq": 30000,
            "vol_1h": 500000,  # vol/liq ≈ 16.7
            "buys_sells": 2.0,
            "age_h": 3.0,
        }
        cfg = {"rh": {**CFG["rh"], "vol1h_liq_max": 10, "mc_min": 100000, "liq_min": 25000,
                      "liq_mc_min_ratio": 0.10, "vol_1h_min": 30000, "age_hours_min": 1.0}}
        ok, why = rh_scan.passes_rh(row, cfg, {"ok": True})
        self.assertFalse(ok)
        self.assertIn("量池比", why)

        row2 = dict(row, vol_1h=200000, mc=90000)  # mc below 100k
        ok2, why2 = rh_scan.passes_rh(row2, cfg, {"ok": True})
        self.assertFalse(ok2)
        self.assertIn("MC", why2)

        row_age = dict(row, vol_1h=200000, mc=150000, liq=30000, age_h=0.6)
        ok_a, why_a = rh_scan.passes_rh(row_age, cfg, {"ok": True})
        self.assertFalse(ok_a)
        self.assertIn("年龄", why_a)

        row3 = dict(row, vol_1h=200000, mc=150000, liq=30000, age_h=3.0)  # 200k/30k≈6.7 OK
        ok3, why3 = rh_scan.passes_rh(row3, cfg, {"ok": True})
        self.assertTrue(ok3, why3)

    def test_symbol_cooldown_blocks_second_ca(self):
        ca1 = "0xdddddddddddddddddddddddddddddddddddddddd"
        ca2 = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
        import time
        seen = {
            rh_scan.seen_key(ca1): {
                "track": "RH", "symbol": "DUP", "first_ts": time.time(), "last_ts": time.time(),
            }
        }
        self.assertTrue(rh_scan._rh_symbol_on_cooldown(seen, "dup", ca2, 6))
        self.assertFalse(rh_scan._rh_symbol_on_cooldown(seen, "dup", ca1, 6))
        self.assertFalse(rh_scan._rh_symbol_on_cooldown(seen, "OTHER", ca2, 6))



    def test_cjk_symbol_and_chinese_name_blocked(self):
        base = {
            "mint": "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "mc": 200000, "liq": 50000, "vol_1h": 80000,
            "buys_sells": 2.0, "age_h": 3.0,
        }
        cfg = {"rh": {**CFG["rh"], "mc_min": 100000, "liq_min": 25000, "vol_1h_min": 30000,
                      "vol1h_liq_max": 10, "liq_mc_min_ratio": 0.10, "age_hours_min": 1.0,
                      "block_cjk_symbol": True, "block_chinese_person_name": True}}
        ok, why = rh_scan.passes_rh({**base, "symbol": "小小徐", "name": "小小徐"}, cfg)
        self.assertFalse(ok)
        self.assertIn("中文", why)

        ok2, why2 = rh_scan.passes_rh({**base, "symbol": "???", "name": "小小徐"}, cfg)
        self.assertFalse(ok2)
        self.assertIn("人名", why2)

        # English ticker + Chinese name → allowed by narrative rule
        ok3, why3 = rh_scan.passes_rh({**base, "symbol": "XUXU", "name": "小小徐"}, cfg)
        self.assertTrue(ok3, why3)

        self.assertTrue(rh_scan._has_cjk("小小徐"))
        self.assertFalse(rh_scan._has_cjk("FOREVER"))
        self.assertTrue(rh_scan._looks_like_chinese_person_name("小小徐"))
        self.assertTrue(rh_scan._is_normal_english_ticker("hedge"))

    def test_name_collision_blocks_stock_ticker(self):
        """2026-11-04 72h：RH 走 name_collision，拦 AMD 等美股代码。"""
        base = {
            "mint": "0xcccccccccccccccccccccccccccccccccccccccc",
            "mc": 200000, "liq": 50000, "vol_1h": 80000,
            "buys_sells": 2.0, "age_h": 3.0,
            "symbol": "AMD", "name": "AMD Token",
        }
        cfg = {
            "rh": {**CFG["rh"], "mc_min": 100000, "liq_min": 25000, "vol_1h_min": 30000,
                   "vol1h_liq_max": 10, "liq_mc_min_ratio": 0.10, "age_hours_min": 1.0},
            "name_collision": {
                "enabled": True,
                "majors": ["AMD", "BTC"],
                "major_names": [],
                "brand_substr": [],
                "brand_words": [],
            },
        }
        ok, why = rh_scan.passes_rh(base, cfg)
        self.assertFalse(ok)
        self.assertIn("撞名", why)

        ok2, why2 = rh_scan.passes_rh({**base, "symbol": "WANDER", "name": "Wander"}, cfg)
        self.assertTrue(ok2, why2)

    def test_political_names_and_tickers_in_prod_majors(self):
        """2026-11-04 72h-b：生产 config majors 含美股代码 + 政治人名；RH 撞名拦截。"""
        import yaml
        cfg = yaml.safe_load((Path(__file__).resolve().parent.parent / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(cfg["rh"]["mc_min"], 100000)
        base = {"mint": "0xcccccccccccccccccccccccccccccccccccccccc", "mc": 200000, "liq": 50000,
                "vol_1h": 80000, "buys_sells": 2.0, "age_h": 3.0}
        for sym in ("AMD", "AMC", "TSLA", "NVDA", "PLTR", "GME", "AAPL", "TRUMP", "MELANIA", "BIDEN"):
            ok, why = rh_scan.passes_rh({**base, "symbol": sym, "name": sym.title()}, cfg)
            self.assertFalse(ok, sym)
            self.assertIn("撞名", why)

    def test_english_person_name_warns_not_blocks(self):
        import yaml
        cfg = yaml.safe_load((Path(__file__).resolve().parent.parent / "config.yaml").read_text(encoding="utf-8"))
        row = {"mint": "0xcccccccccccccccccccccccccccccccccccccccc", "mc": 200000, "liq": 50000,
               "vol_1h": 80000, "buys_sells": 2.0, "age_h": 3.0, "symbol": "NATHALIA", "name": "Nathalia"}
        ok, why = rh_scan.passes_rh(row, cfg)
        self.assertTrue(ok, why)  # 不硬拦
        w = rh_scan.rh_person_name_warning(row, cfg)
        self.assertIn("人名", w)
        msg = rh_scan.build_rh_message(row, why, {}, warn=w)
        self.assertIn("疑似英文人名", msg)
        self.assertTrue(rh_scan.rh_person_name_warning({"symbol": "JD", "name": "John Doe"}, cfg))
        self.assertEqual(rh_scan.rh_person_name_warning({"symbol": "WANDER", "name": "Wander"}, cfg), "")
        self.assertEqual(rh_scan.rh_person_name_warning({"symbol": "MAG", "name": "MAG"}, cfg), "")
        self.assertNotIn("疑似英文人名", rh_scan.build_rh_message(row, why, {}))

    def test_same_creator_honeypot_blocks_push(self):

        ca = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        pair = {
            "chainId": "robinhood",
            "liquidity": {"usd": 50000},
            "volume": {"h1": 40000, "m5": 2000},
            "txns": {"h1": {"buys": 50, "sells": 20}, "m5": {"buys": 5, "sells": 2}},
            "marketCap": 200000,
            "pairCreatedAt": None,
            "dexId": "univ3",
            "url": "https://dexscreener.com/robinhood/p",
            "baseToken": {"address": ca, "symbol": "SCAM", "name": "Scam"},
            "priceChange": {},
            "priceUsd": "0.02",
        }
        http = FakeHttp({
            "token-profiles": [{"chainId": "robinhood", "tokenAddress": ca}],
            "token-boosts/top": [],
            "token-boosts/latest": [],
            "new_pools": {"data": []},
            "trending_pools": {"data": []},
            f"tokens/{ca}": {"pairs": [pair]},
            "token_security": {
                "code": 1,
                "result": {ca: {
                    "is_honeypot": "0", "is_blacklisted": "0", "transfer_pausable": "0",
                    "owner_change_balance": "0", "can_take_back_ownership": "0",
                    "honeypot_with_same_creator": "3",
                }},
            },
        })
        cfg = {"rh": {**CFG["rh"], "block_honeypot_same_creator_min": 1,
                      "mc_min": 100000, "liq_min": 25000, "vol_1h_min": 30000,
                      "age_hours_min": 0.1, "max_pushes_per_round": 2}}
        stats = {"tracks": {}}
        n = rh_scan.process_rh_round(
            cfg, http, {}, "tok", 1, send_tg=lambda *a, **k: True, dry_run=False, stats=stats,
        )
        self.assertEqual(n, 0)
        self.assertEqual(stats.get("rh_reject_same_creator_hp"), 1)

    def test_fetch_goplus_parses_same_creator(self):
        ca = "0xcccccccccccccccccccccccccccccccccccccccc"
        http = FakeHttp({
            "token_security": {
                "code": 1,
                "result": {ca: {"is_honeypot": "0", "honeypot_with_same_creator": "2", "holder_count": "88"}},
            }
        })
        gp = rh_scan.fetch_goplus(http, ca, 4663)
        self.assertTrue(gp["ok"])
        self.assertEqual(gp["honeypot_with_same_creator"], 2.0)
        self.assertEqual(gp["holder_count"], 88.0)



# 2026-11-05 rhlplock
CREATOR = "0x0435d298ff584364be5121430e6bc04fe2a87556"
V4PM = "0x58daec3116aae6d93017baaea7749052e8a04fa7"


class RpcHttp(FakeHttp):
    def __init__(self, mapping=None, owners=None, codes=None, fail=False):
        super().__init__(mapping)
        self.owners = owners or {}
        self.codes = codes or {}
        self.fail = fail

    def post_json(self, url, payload):
        if self.fail:
            return None
        m, prm = payload["method"], payload["params"]
        if m == "eth_call":
            tid = int(prm[0]["data"][10:], 16)
            if prm[0]["to"] == V4PM and tid in self.owners:
                return {"result": "0x" + "0" * 24 + self.owners[tid][2:]}
            return {"error": {"message": "nonexistent"}}
        if m == "eth_getCode":
            return {"result": self.codes.get(prm[0].lower(), "0x")}
        return None


LPCFG = {"rh": {**CFG["rh"], "lp_lock_gate": {"enabled": True, "min_locked_ratio": 0.9}}}


def _gp(holders):
    return {"ok": True, "creator_address": CREATOR, "lp_holders": holders, "flags": []}


class TestLpLockGate(unittest.TestCase):
    def test_mosque_like_v4_nft_creator_veto(self):
        gp = _gp([{"address": CREATOR, "value": "37966", "is_locked": 0,
                   "NFT_list": [{"NFT_id": "4187998", "value": "37966"}]}])
        http = RpcHttp(owners={4187998: CREATOR})
        chk = rh_scan.lp_lock_check(http, gp, LPCFG)
        self.assertTrue(chk["verified"])
        self.assertEqual(chk["ratio"], 0.0)
        dec, lab = rh_scan.lp_lock_decision(chk, LPCFG)
        self.assertEqual((dec, lab), ("veto", "LP锁0%"))

    def test_burn_and_locked_pass(self):
        gp = _gp([
            {"address": "0x000000000000000000000000000000000000dead", "value": "60", "is_locked": 0},
            {"address": "0x1111111111111111111111111111111111111111", "value": "40", "is_locked": 1},
        ])
        chk = rh_scan.lp_lock_check(RpcHttp(), gp, LPCFG)
        self.assertEqual(rh_scan.lp_lock_decision(chk, LPCFG), ("ok", "LP锁100%"))

    def test_eoa_unlocked_minority_still_veto_below_90(self):
        gp = _gp([
            {"address": "0x000000000000000000000000000000000000dead", "value": "85"},
            {"address": "0x2222222222222222222222222222222222222222", "value": "15", "is_locked": 0},
        ])
        chk = rh_scan.lp_lock_check(RpcHttp(), gp, LPCFG)
        self.assertEqual(rh_scan.lp_lock_decision(chk, LPCFG)[0], "veto")

    def test_rpc_failure_vetoes(self):
        gp = _gp([{"address": "0x3333333333333333333333333333333333333333", "value": "10",
                   "NFT_list": [{"NFT_id": "5", "value": "10"}]}])
        chk = rh_scan.lp_lock_check(RpcHttp(fail=True), gp, LPCFG)
        self.assertFalse(chk["verified"])
        dec, lab = rh_scan.lp_lock_decision(chk, LPCFG)
        self.assertEqual(dec, "veto")
        self.assertIn("未核实", lab)
        self.assertTrue(rh_scan.lp_is_unverified_veto(chk, LPCFG))

    def test_missing_lp_holders_vetoes(self):
        chk = rh_scan.lp_lock_check(RpcHttp(), {"ok": True, "lp_holders": None}, LPCFG)
        self.assertEqual(rh_scan.lp_lock_decision(chk, LPCFG), ("veto", "LP锁未核实"))
        self.assertTrue(rh_scan.lp_is_unverified_veto(chk, LPCFG))

    def test_unknown_contract_is_unverified_veto(self):
        a = "0x4444444444444444444444444444444444444444"
        gp = _gp([{"address": a, "value": "10", "is_locked": 0}])
        chk = rh_scan.lp_lock_check(RpcHttp(codes={a: "0x6080"}), gp, LPCFG)
        self.assertEqual(rh_scan.lp_lock_decision(chk, LPCFG)[0], "veto")
        self.assertTrue(rh_scan.lp_is_unverified_veto(chk, LPCFG))

    def test_message_shows_lp_and_red_warning(self):
        row = {"symbol": "X", "mint": "0xabc", "mc": 1e5, "liq": 3e4, "platform": "u", "dexId": "u"}
        msg = rh_scan.build_rh_message(row, "r", {"ok": True, "is_honeypot": "0"},
                                       lp_label="LP锁未核实", lp_unverified=True)
        self.assertTrue(msg.startswith("🔴⚠️ LP 锁未核实"))
        msg2 = rh_scan.build_rh_message(row, "r", {"ok": True, "is_honeypot": "0"}, lp_label="LP锁100%")
        self.assertIn("LP锁100%", msg2)

    def test_round_vetoes_unlocked(self):
        ca = "0xdddddddddddddddddddddddddddddddddddddddd"
        pair = {"chainId": "robinhood", "liquidity": {"usd": 50000}, "volume": {"h1": 30000, "m5": 2000},
                "txns": {"h1": {"buys": 50, "sells": 20}, "m5": {"buys": 5, "sells": 2}},
                "marketCap": 150000, "pairCreatedAt": None, "dexId": "uniswap",
                "url": "u", "baseToken": {"address": ca, "symbol": "MSQ", "name": "Msq"},
                "priceChange": {}, "priceUsd": "0.02"}
        http = RpcHttp({
            "token-profiles": [{"chainId": "robinhood", "tokenAddress": ca}],
            "token-boosts/top": [], "token-boosts/latest": [],
            "new_pools": {"data": []}, "trending_pools": {"data": []},
            f"tokens/{ca}": {"pairs": [pair]},
            "token_security": {"code": 1, "result": {ca: {
                "is_honeypot": "0", "is_blacklisted": "0", "transfer_pausable": "0",
                "creator_address": CREATOR,
                "lp_holders": [{"address": CREATOR, "value": "100", "is_locked": 0,
                                "NFT_list": [{"NFT_id": "7", "value": "100"}]}],
            }}},
        }, owners={7: CREATOR})
        sent = []
        stats = {"tracks": {}}
        n = rh_scan.process_rh_round(LPCFG, http, {}, "tok", 1,
                                     send_tg=lambda *a, **k: sent.append(1) or True,
                                     dry_run=True, stats=stats)
        self.assertEqual(n, 0)
        self.assertEqual(stats.get("rh_reject_lp_unlocked"), 1)


    def test_round_vetoes_unverified_logs_near_miss_once(self):
        """查询失败/未核实不再推送；near_miss reason=lp_unverified；同 CA 24h 只记一次。"""
        ca = "0xcccccccccccccccccccccccccccccccccccccccc"
        pair = {"chainId": "robinhood", "liquidity": {"usd": 50000}, "volume": {"h1": 30000, "m5": 2000},
                "txns": {"h1": {"buys": 50, "sells": 20}, "m5": {"buys": 5, "sells": 2}},
                "marketCap": 150000, "pairCreatedAt": None, "dexId": "uniswap",
                "url": "u", "baseToken": {"address": ca, "symbol": "UVF", "name": "Unverified"},
                "priceChange": {}, "priceUsd": "0.02"}
        http = RpcHttp({
            "token-profiles": [{"chainId": "robinhood", "tokenAddress": ca}],
            "token-boosts/top": [], "token-boosts/latest": [],
            "new_pools": {"data": []}, "trending_pools": {"data": []},
            f"tokens/{ca}": {"pairs": [pair]},
            "token_security": {"code": 1, "result": {ca: {
                "is_honeypot": "0", "is_blacklisted": "0", "transfer_pausable": "0",
                "creator_address": CREATOR,
                "lp_holders": [{"address": "0x3333333333333333333333333333333333333333",
                                "value": "100", "is_locked": 0,
                                "NFT_list": [{"NFT_id": "9", "value": "100"}]}],
            }}},
        }, fail=True)
        sent = []
        stats = {"tracks": {}}
        rh_scan._NM_LP_UNVERIFIED.clear()
        with tempfile.TemporaryDirectory() as d:
            nm = Path(d) / "near_miss.jsonl"
            cfg = {**LPCFG, "near_miss": {"enabled": True}}
            import evolve72h
            with mock.patch.object(evolve72h, "NEAR_MISS_LOG", nm):
                n = rh_scan.process_rh_round(cfg, http, {}, "tok", 1,
                                             send_tg=lambda *a, **k: sent.append(1) or True,
                                             dry_run=True, stats=stats)
                self.assertEqual(n, 0)
                self.assertEqual(sent, [])
                self.assertEqual(stats.get("rh_reject_lp_unverified"), 1)
                self.assertFalse(stats.get("rh_reject_lp_unlocked"))
                self.assertTrue(nm.exists())
                rows = [json.loads(x) for x in nm.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertEqual(row["track"], "RH")
                self.assertEqual(row["symbol"], "UVF")
                self.assertEqual(row["mint"], ca)
                self.assertEqual(row["gate"], "lp_unverified")
                self.assertIn("reason=lp_unverified", row["detail"])
                self.assertIn("mc=150000", row["detail"])
                self.assertIn("liq=50000", row["detail"])
                # 同窗再跑，同一 CA 不重复记
                stats2 = {"tracks": {}}
                n2 = rh_scan.process_rh_round(cfg, http, {}, "tok", 1,
                                              send_tg=lambda *a, **k: sent.append(1) or True,
                                              dry_run=True, stats=stats2)
                self.assertEqual(n2, 0)
                self.assertEqual(stats2.get("rh_reject_lp_unverified"), 1)
                rows2 = [json.loads(x) for x in nm.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(rows2), 1)



if __name__ == "__main__":
    unittest.main()
