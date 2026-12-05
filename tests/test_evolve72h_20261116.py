"""2026-11-16 72h：激进短窗改为必须同时满足持有人增长+买压；X热 kol 3/5、keyword/dex 8；定向 keyword 灌帖。零网络。"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "")

import yaml  # noqa: E402
import evolve72h  # noqa: E402
import scanner as S  # noqa: E402
import x_heat  # noqa: E402


def _cfg():
    return yaml.safe_load((BASE / "config.yaml").read_text(encoding="utf-8"))


def _load_fill_mod():
    path = BASE / "scripts" / "x_heat_keyword_fill.py"
    spec = importlib.util.spec_from_file_location("x_heat_keyword_fill", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _agg_row(**over):
    row = {
        "mint": "FoodMint11111111111111111111111111111111",
        "symbol": "FOOD",
        "age_h": 0.6,
        "mc": 120000,
        "liq": 40000,
        "vol_1h": 60000,
        "vol_5m": 8000,
        "buys_5m": 0,
        "sells_5m": 0,
        "buys_sells": 1.3,
        "holders": 250,
        "lp_locked_pct": 95,
    }
    row.update(over)
    return row


class TestAggressiveConfirmAnd(unittest.TestCase):
    def test_age_hours_min_still_0_5_window_still_2h(self):
        cfg = _cfg()
        self.assertEqual(cfg["aggressive"]["age_hours_min"], 0.5)
        self.assertEqual(cfg["aggressive"]["confirm_under_hours"], 2)
        ok, why = S.passes_aggressive(_agg_row(age_h=0.5, buys_5m=0, sells_5m=10), cfg)
        self.assertTrue(ok, why)
        ok_young, why_young = S.passes_aggressive(_agg_row(age_h=0.4), cfg)
        self.assertFalse(ok_young)
        self.assertIn("年龄", why_young)

    def test_first_sight_no_push_even_with_buy_pressure(self):
        cfg = _cfg()
        st = {}
        row = _agg_row(age_h=0.6, buys_5m=12, sells_5m=10, holders=250)
        ok, why, info = evolve72h.aggressive_confirm_ok(row, cfg, st, now=1_800_000_000.0)
        self.assertFalse(ok)
        self.assertEqual(why, "confirm_pending")
        self.assertTrue(info["buy_pressure"])
        self.assertFalse(info["holder_growth"])
        self.assertEqual(info["n_prior"], 0)
        self.assertEqual(len(st[row["mint"]]["obs"]), 1)

    def test_holders_up_and_buy_ge_sell_can_push(self):
        cfg = _cfg()
        now = 1_800_000_000.0
        st = {}
        first = _agg_row(age_h=0.6, holders=200, buys_5m=12, sells_5m=10)
        ok1, why1, _ = evolve72h.aggressive_confirm_ok(first, cfg, st, now=now)
        self.assertFalse(ok1)
        self.assertEqual(why1, "confirm_pending")
        second = _agg_row(age_h=0.8, holders=260, buys_5m=15, sells_5m=10)
        ok2, why2, info2 = evolve72h.aggressive_confirm_ok(second, cfg, st, now=now + 900)
        self.assertTrue(ok2, why2)
        self.assertEqual(why2, "holder_growth_buy_pressure")
        self.assertTrue(info2["holder_growth"])
        self.assertTrue(info2["buy_pressure"])

    def test_holders_up_but_sell_pressure_no_push(self):
        cfg = _cfg()
        now = 1_800_000_000.0
        st = {}
        evolve72h.aggressive_confirm_ok(
            _agg_row(age_h=0.6, holders=200, buys_5m=1, sells_5m=9), cfg, st, now=now)
        ok, why, info = evolve72h.aggressive_confirm_ok(
            _agg_row(age_h=0.9, holders=260, buys_5m=1, sells_5m=9), cfg, st, now=now + 800)
        self.assertFalse(ok)
        self.assertEqual(why, "sell_pressure")
        self.assertTrue(info["holder_growth"])
        self.assertFalse(info["buy_pressure"])

    def test_buy_ge_sell_but_no_holder_growth_no_push(self):
        cfg = _cfg()
        now = 1_800_000_000.0
        st = {}
        evolve72h.aggressive_confirm_ok(
            _agg_row(age_h=0.6, holders=200, buys_5m=12, sells_5m=10), cfg, st, now=now)
        ok, why, info = evolve72h.aggressive_confirm_ok(
            _agg_row(age_h=0.8, holders=200, buys_5m=20, sells_5m=10), cfg, st, now=now + 800)
        self.assertFalse(ok)
        self.assertEqual(why, "no_holder_growth")
        self.assertTrue(info["buy_pressure"])
        self.assertFalse(info["holder_growth"])

    def test_second_volume_burst_alone_no_push(self):
        cfg = _cfg()
        now = 1_800_000_000.0
        st = {}
        evolve72h.aggressive_confirm_ok(
            _agg_row(age_h=0.6, holders=200, buys_5m=1, sells_5m=9, vol_5m=2000, vol_1h=20000),
            cfg, st, now=now)
        ok, why, info = evolve72h.aggressive_confirm_ok(
            _agg_row(age_h=0.8, holders=200, buys_5m=1, sells_5m=9, vol_5m=4000, vol_1h=20000),
            cfg, st, now=now + 800)
        self.assertFalse(ok)
        self.assertEqual(why, "no_holder_growth")
        self.assertTrue(info["second_volume"])

    def test_age_ge_2h_skips_gate(self):
        cfg = _cfg()
        st = {}
        row = _agg_row(age_h=2.0, buys_5m=0, sells_5m=20, holders=200)
        ok, why, info = evolve72h.aggressive_confirm_ok(row, cfg, st, now=1_800_000_000.0)
        self.assertTrue(ok)
        self.assertEqual(why, "confirm_skip_age")
        self.assertEqual(st, {})
        ok2, why2, _ = evolve72h.aggressive_confirm_ok(
            {**row, "age_h": 3.5}, cfg, {}, now=1_800_000_000.0)
        self.assertTrue(ok2)
        self.assertEqual(why2, "confirm_skip_age")


class TestXheatThresholdsAndKeywordSkip(unittest.TestCase):
    def test_thresholds_kol_3_5_keyword_dex_8(self):
        g = _cfg()["x_heat"]["author_gate"]
        self.assertEqual(g["min_authors"], 8)
        self.assertEqual(g["min_aged_authors"], 10)
        self.assertEqual(g["window_h"], 2)
        self.assertEqual(g["per_source"]["kol_inbox"]["min_authors"], 3)
        self.assertEqual(g["per_source"]["kol_inbox"]["min_aged_authors"], 5)
        # 合格作者口径未另开一套
        self.assertEqual(g["min_account_age_days"], 30)
        self.assertEqual(_cfg()["viral"]["min_same_symbol_peers"], 3)

    def test_keyword_posts_with_authors_count_toward_gate(self):
        mint = "KwMintNew11111111111111111111111111pump"
        now = time.time()
        ac = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60 * 86400))
        posts = [{
            "username": f"kwauthor{i}",
            "text": f"look {mint} is moving",
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 1800)),
            "author_created_at": ac,
        } for i in range(10)]
        sigs = [x_heat.keyword_signal_from_post(p, query="GTA") for p in posts]
        self.assertTrue(all(sg["handles"] and sg["source"] == "keyword" for sg in sigs))
        ok, why, info = evolve72h.xheat_author_gate(
            mint, sigs, _cfg(), source="keyword", now=now, has_keyword_inbox_input=True)
        self.assertTrue(ok, why)
        self.assertEqual(info["authors"], 10)
        self.assertEqual(info["aged"], 10)

    def test_dex_only_no_keyword_inbox_is_skip_not_veto(self):
        mint = "KwMintSkip22222222222222222222222pump"
        now = time.time()
        dex_kw = {
            "source": "keyword", "mint": mint, "handles": [], "cas": [mint],
            "cashtags": ["GTA"], "ts": now - 600, "text": "keyword:GTA",
        }
        cfg = _cfg()
        ok, why, info = evolve72h.xheat_author_gate(
            mint, [dex_kw], cfg, source="keyword", now=now, symbol="GTA",
            has_keyword_inbox_input=False)
        self.assertFalse(ok)
        self.assertEqual(why, "keyword_no_input")
        self.assertTrue(info.get("no_input"))
        self.assertEqual(info["authors"], 0)
        # empty handles still do not pass
        self.assertNotIn("CA作者", why)

        # same Dex-only item, but keyword inbox input exists → real author_gate fail
        ok2, why2, info2 = evolve72h.xheat_author_gate(
            mint, [dex_kw], cfg, source="keyword", now=now, symbol="GTA",
            has_keyword_inbox_input=True)
        self.assertFalse(ok2)
        self.assertIn("<8", why2)
        self.assertEqual(info2["authors"], 0)
        self.assertNotEqual(why2, "keyword_no_input")

    def test_has_keyword_inbox_input_and_chatter_not_collected(self):
        mint = "KwMintChat3333333333333333333333pump"
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            inbox = Path(td)
            self.assertFalse(x_heat.has_keyword_inbox_input({"inbox_max_age_hours": 18}, inbox_dir=inbox))
            payload = {
                "source": "x_mcp_keyword",
                "posts": [
                    {
                        "username": "alice",
                        "text": f"buying {mint}",
                        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 120)),
                    },
                    {
                        "username": "chatter",
                        "text": "solana season is here, pump fun go brr",
                        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60)),
                    },
                    {
                        "username": "cashtagonly",
                        "text": "love $KIMCHI tonight",
                        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 30)),
                    },
                ],
            }
            (inbox / "keyword_fill_test.json").write_text(json.dumps(payload), encoding="utf-8")
            (inbox / "kol_fill_test.json").write_text(json.dumps({
                "source": "x_mcp_search_posts_all",
                "posts": [{"username": "kolguy", "text": f"kol {mint}",
                           "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 10))}],
            }), encoding="utf-8")
            self.assertTrue(x_heat.has_keyword_inbox_input({"inbox_max_age_hours": 18}, inbox_dir=inbox))
            posts = x_heat.collect_keyword_posts({"inbox_max_age_hours": 18}, inbox_dir=inbox)
            handles = [p["handles"][0] if p["handles"] else "" for p in posts]
            self.assertIn("alice", handles)
            self.assertIn("cashtagonly", handles)
            self.assertNotIn("chatter", handles)
            self.assertNotIn("kolguy", handles)


class TestKeywordFillScript(unittest.TestCase):
    def test_queries_use_ca_and_cashtag_not_names_or_majors(self):
        fill = _load_fill_mod()
        cands = [
            {"mint": "FoodMint11111111111111111111111111111111", "symbol": "FOOD", "ts": 1},
            {"mint": "GtaMint222222222222222222222222222222222", "symbol": "BTC", "ts": 2},  # major cashtag dropped
            {"symbol": "SOL", "ts": 3},
        ]
        qs = fill.build_queries(cands, max_candidates=12, max_queries=3)
        self.assertTrue(qs)
        blob = " ".join(qs)
        self.assertIn("FoodMint11111111111111111111111111111111", blob)
        self.assertIn("$FOOD", blob)
        self.assertIn("GtaMint222222222222222222222222222222222", blob)
        self.assertNotIn("$BTC", blob)
        self.assertNotIn("$SOL", blob)
        self.assertNotIn("solana", blob.lower().replace("-is:retweet", ""))
        for q in qs:
            self.assertLessEqual(len(q), 512)
            self.assertIn("-is:retweet", q)

    def test_write_keeps_ca_cashtag_drops_chatter_and_skips_empty(self):
        fill = _load_fill_mod()
        mint = "WriteMint4444444444444444444444444pump"
        now = time.time()
        created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60))
        posts = [
            {"id": "1", "username": "alice", "text": f"buying {mint}", "created_at": created},
            {"id": "2", "username": "bob", "text": "just solana chatter, no ticker", "created_at": created},
            {"id": "3", "username": "carol", "text": "entry $KIMCHI", "created_at": created},
        ]
        with tempfile.TemporaryDirectory() as td:
            inbox = Path(td)
            path = fill.write_keyword_fill(posts, inbox_dir=inbox, now=now)
            self.assertIsNotNone(path)
            self.assertTrue(path.name.startswith("keyword_fill_"))
            obj = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(obj["source"], "x_mcp_keyword")
            names = [p["username"] for p in obj["posts"]]
            self.assertEqual(names, ["alice", "carol"])
            self.assertNotIn("bob", names)
            # chatter-only batch writes nothing (no empty keyword file)
            path2 = fill.write_keyword_fill(
                [posts[1]], inbox_dir=inbox, now=now + 1)
            self.assertIsNone(path2)
            self.assertEqual(len(list(inbox.glob("keyword_fill_*.json"))), 1)
