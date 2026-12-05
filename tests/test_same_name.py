"""same_name: cross-chain same-ticker peers (DexScreener search). Offline mocks only."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import same_name as sn  # noqa: E402


SOL = "So11111111111111111111111111111111111111112"
BASE_CA = "0xAbcDef0000000000000000000000000000000001"
ETH_CA = "0x1111111111111111111111111111111111111111"
DUST_CA = "0xDust000000000000000000000000000000000002"
BSC_CA = "0xBsc0000000000000000000000000000000000003"


def pair(chain, addr, sym, mc, liq, **kw):
    p = {
        "chainId": chain,
        "pairAddress": "P" + addr[-8:],
        "url": f"https://dexscreener.com/{chain}/{addr}",
        "dexId": kw.pop("dexId", "uniswap"),
        "marketCap": mc,
        "fdv": mc,
        "liquidity": {"usd": liq},
        "baseToken": {"address": addr, "symbol": sym, "name": sym + " Token"},
    }
    p.update(kw)
    return p


class FakeHttp:
    def __init__(self, mapping=None, raise_on=None):
        self.mapping = mapping or {}
        self.calls = []
        self.raise_on = raise_on

    def get(self, url, **kw):
        self.calls.append(url)
        if self.raise_on:
            raise self.raise_on
        for k, v in self.mapping.items():
            if k in url:
                return v
        return None


CFG = {
    "same_name_peers": {
        "enabled": True,
        "min_mc_usd": 50000,
        "min_liq_usd": 10000,
        "max_peers": 5,
        "chains": ["solana", "base", "ethereum", "bsc", "arbitrum", "robinhood"],
        "cache_ttl_s": 600,
        "max_lookups_per_round": 8,
    }
}


class TestParse(unittest.TestCase):
    def test_keeps_liquid_other_chains_drops_dust_and_self(self):
        data = {
            "pairs": [
                pair("solana", SOL, "FOO", 200000, 40000),           # same chain as alert
                pair("base", BASE_CA, "FOO", 120000, 25000),         # keep
                pair("ethereum", ETH_CA, "FOO", 80000, 15000),       # keep
                pair("base", DUST_CA, "FOO", 8000, 2000),            # dust MC+Liq
                pair("bsc", BSC_CA, "FOO", 60000, 5000),             # liq dust
                pair("base", "0xOther", "BAR", 999999, 99999),       # different symbol
                pair("polygon", "0xPoly", "FOO", 500000, 50000),     # chain not allowed
            ]
        }
        peers = sn.parse_search_pairs(
            data, needle="FOO",
            exclude_mint=SOL, exclude_chain="solana",
            min_mc=50000, min_liq=10000, max_peers=5,
        )
        mints = {p["mint"].lower() for p in peers}
        self.assertIn(BASE_CA.lower(), mints)
        self.assertIn(ETH_CA.lower(), mints)
        self.assertNotIn(DUST_CA.lower(), mints)
        self.assertNotIn(BSC_CA.lower(), mints)
        self.assertNotIn(SOL, mints)
        self.assertTrue(all(p["chain"] != "solana" for p in peers))
        self.assertTrue(all(p["chain"] != "polygon" for p in peers))

    def test_norm_symbol_match(self):
        data = {"pairs": [pair("base", BASE_CA, "gta-vi", 100000, 20000)]}
        peers = sn.parse_search_pairs(data, needle="GTAVI", exclude_chain="solana")
        self.assertEqual(len(peers), 1)
        self.assertEqual(peers[0]["mint"], BASE_CA)

    def test_dedupe_same_mint_keeps_best_liq(self):
        data = {
            "pairs": [
                pair("base", BASE_CA, "FOO", 100000, 10000),
                pair("base", BASE_CA, "FOO", 100000, 40000),
                pair("base", BASE_CA.upper().replace("0X", "0x"), "FOO", 100000, 20000),
            ]
        }
        peers = sn.parse_search_pairs(data, needle="FOO", exclude_chain="solana")
        self.assertEqual(len(peers), 1)
        self.assertEqual(peers[0]["liq"], 40000)

    def test_max_peers(self):
        data = {
            "pairs": [
                pair("base", f"0x{'%02d' % i}{'0'*38}", "FOO", 100000, 10000 + i * 1000)
                for i in range(8)
            ]
        }
        peers = sn.parse_search_pairs(data, needle="FOO", exclude_chain="solana", max_peers=3)
        self.assertEqual(len(peers), 3)
        self.assertGreaterEqual(peers[0]["liq"], peers[1]["liq"])


class TestFormat(unittest.TestCase):
    def test_block_has_code_and_chain(self):
        peers = [{"chain": "base", "mint": BASE_CA, "mc": 120000, "liq": 25000}]
        block = sn.format_peers_block(peers)
        self.assertIn("同名他链", block)
        self.assertIn("Base", block)
        self.assertIn(f"<code>{BASE_CA}</code>", block)
        self.assertIn("MC$", block)
        self.assertIn("Liq$", block)

    def test_multiline(self):
        peers = [
            {"chain": "base", "mint": BASE_CA, "mc": 120000, "liq": 25000},
            {"chain": "ethereum", "mint": ETH_CA, "mc": 80000, "liq": 15000},
        ]
        block = sn.format_peers_block(peers)
        self.assertIn("\n· ", block)
        self.assertIn("ETH", block)

    def test_empty(self):
        self.assertEqual(sn.format_peers_block([]), "")


class TestFindAndAnnotate(unittest.TestCase):
    def setUp(self):
        sn._reset_for_tests()

    def tearDown(self):
        sn._reset_for_tests()

    def test_find_peers_http(self):
        data = {
            "pairs": [
                pair("solana", SOL, "FOO", 200000, 40000),
                pair("base", BASE_CA, "FOO", 120000, 25000),
            ]
        }
        http = FakeHttp({"/latest/dex/search": data})
        peers = sn.find_peers(http, "FOO", exclude_mint=SOL, exclude_chain="solana", cfg=CFG)
        self.assertEqual(len(peers), 1)
        self.assertEqual(peers[0]["mint"], BASE_CA)
        self.assertEqual(len(http.calls), 1)
        # cache hit — no second lookup
        peers2 = sn.find_peers(http, "FOO", exclude_mint=SOL, exclude_chain="solana", cfg=CFG)
        self.assertEqual(len(peers2), 1)
        self.assertEqual(len(http.calls), 1)

    def test_api_fail_quiet(self):
        http = FakeHttp(raise_on=RuntimeError("boom"))
        self.assertEqual(
            sn.find_peers(http, "FOO", exclude_mint=SOL, exclude_chain="solana", cfg=CFG),
            [],
        )
        msg = "【激进】$FOO | MC $100k\n\nCA: <code>xxx</code>\n交接: Susie"
        out = sn.annotate_message(msg, http, symbol="FOO", mint=SOL, chain="solana", cfg=CFG)
        self.assertEqual(out, msg)

    def test_budget(self):
        data = {"pairs": [pair("base", BASE_CA, "FOO", 120000, 25000)]}
        http = FakeHttp({"/latest/dex/search": data})
        cfg = {"same_name_peers": {**CFG["same_name_peers"], "max_lookups_per_round": 1, "cache_ttl_s": 0}}
        self.assertTrue(sn.find_peers(http, "FOO", exclude_chain="solana", cfg=cfg))
        # second distinct symbol should be skipped by budget
        self.assertEqual(sn.find_peers(http, "BAR", exclude_chain="solana", cfg=cfg), [])
        sn.begin_round()
        # after reset, FOO still works (cache off)
        http2 = FakeHttp({"/latest/dex/search": data})
        self.assertTrue(sn.find_peers(http2, "FOO", exclude_chain="solana", cfg=cfg))

    def test_disabled(self):
        http = FakeHttp({"/latest/dex/search": {"pairs": [pair("base", BASE_CA, "FOO", 1e6, 1e5)]}})
        cfg = {"same_name_peers": {"enabled": False}}
        self.assertEqual(sn.find_peers(http, "FOO", cfg=cfg), [])
        self.assertEqual(len(http.calls), 0)

    def test_annotate_inserts_before_handoff(self):
        data = {"pairs": [pair("base", BASE_CA, "FOO", 120000, 25000)]}
        http = FakeHttp({"/latest/dex/search": data})
        msg = "\n".join([
            "【激进】$FOO | MC $200k | Liq $40k",
            "",
            f"CA: <code>{SOL}</code>",
            "初筛理由: ok",
            "交接: Susie二筛 → 过则 @memeboss 深挖",
        ])
        out = sn.annotate_message(msg, http, symbol="FOO", mint=SOL, chain="solana", cfg=CFG)
        self.assertIn("同名他链", out)
        self.assertIn(BASE_CA, out)
        # peer block before 交接
        self.assertLess(out.index("同名他链"), out.index("交接:"))
        # original CA still present
        self.assertIn(SOL, out)

    def test_rh_chain_exclude(self):
        rh = "0xRh00000000000000000000000000000000000001"
        data = {
            "pairs": [
                pair("robinhood", rh, "MEME", 500000, 80000),
                pair("base", BASE_CA, "MEME", 200000, 30000),
            ]
        }
        peers = sn.parse_search_pairs(
            data, needle="MEME",
            exclude_mint=rh, exclude_chain="robinhood",
            min_mc=50000, min_liq=10000,
        )
        self.assertEqual(len(peers), 1)
        self.assertEqual(peers[0]["chain"], "base")


class TestFmtUsd(unittest.TestCase):
    def test_short(self):
        self.assertEqual(sn.fmt_usd_short(120000), "$120k")
        self.assertIn("M", sn.fmt_usd_short(2_500_000))
        self.assertEqual(sn.fmt_usd_short(None), "?")


if __name__ == "__main__":
    unittest.main()
