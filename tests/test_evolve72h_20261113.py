"""2026-11-13 72h：热榜年龄 14→21 天试行 + X热 keyword handles 接线 + 激进轨 <2h 短窗确认。零网络。"""
from __future__ import annotations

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
import hardgate  # noqa: E402
import scanner as S  # noqa: E402
import x_heat  # noqa: E402


def _cfg():
    return yaml.safe_load((BASE / "config.yaml").read_text(encoding="utf-8"))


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


class TestHotlistAgeCap21d(unittest.TestCase):
    def test_config_and_min_age_untouched(self):
        cfg = _cfg()
        self.assertEqual(cfg["hotlist"]["age_hours_max"], 504)
        self.assertEqual(cfg["hotlist"]["age_hours_min"], 6)
        # 只动热榜上限；激进最低币龄仍 0.5；爆火名 peers 仍 3
        self.assertEqual(cfg["aggressive"]["age_hours_min"], 0.5)
        self.assertEqual(cfg["viral"]["min_same_symbol_peers"], 3)
        self.assertEqual(cfg["aggressive"].get("confirm_under_hours"), 2)

    def test_406h_no_longer_age_old(self):
        cfg = _cfg()
        row = {"age_h": 406.0, "mc": 1_000_000, "liq": 200_000, "vol_1h": 50_000}
        ok, why = S.hotlist_window_ok(row, cfg)
        self.assertTrue(ok, why)
        self.assertNotIn("年龄", why)

    def test_over_504h_still_blocked(self):
        cfg = _cfg()
        row = {"age_h": 505.0, "mc": 1_000_000, "liq": 200_000, "vol_1h": 50_000}
        ok, why = S.hotlist_window_ok(row, cfg)
        self.assertFalse(ok)
        self.assertIn("年龄", why)
        ok2, _ = S.hotlist_window_ok({**row, "age_h": 600.0}, cfg)
        self.assertFalse(ok2)

    def test_concentration_still_vetoes(self):
        cfg = _cfg()
        row = {
            "age_h": 406.0, "mc": 1_000_000, "liq": 200_000, "vol_1h": 50_000,
            "hg_holders": [{"pct": 8.0} for _ in range(9)] + [{"pct": 6.0}],
        }
        ok, why = S.hotlist_window_ok(row, cfg)
        self.assertTrue(ok, why)
        hgr = hardgate.evaluate(row, S.hotlist_hg_cfg(cfg),
                                rules=["uniform", "insiders", "concentration", "liq_mc", "vol_liq"])
        self.assertFalse(hgr["ok"], hgr)
        self.assertTrue(any(r == "concentration" for r, _ in hgr.get("fails") or []), hgr)
        # 阈值未放宽：top10 默认仍 24
        self.assertEqual((cfg.get("hardgate") or {}).get("concentration", {}).get("top10_max_pct"), 24.0)


class TestKeywordHandles(unittest.TestCase):
    def test_thresholds_unchanged(self):
        g = _cfg()["x_heat"]["author_gate"]
        # 2026-11-16 已改门槛；此处只跟上现行 config。精确新门槛见 test_evolve72h_20261116。
        self.assertEqual((g["min_authors"], g["min_aged_authors"], g["window_h"]), (8, 10, 2))
        self.assertEqual(g["per_source"]["kol_inbox"]["min_authors"], 3)
        self.assertEqual(g["per_source"]["kol_inbox"]["min_aged_authors"], 5)
        self.assertNotIn("keyword", g.get("per_source") or {})

    def test_posts_with_authors_fill_handles_and_count(self):
        mint = "KwMintABC111111111111111111111111111pump"
        now = time.time()
        ac = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60 * 86400))
        posts = []
        for i in range(15):
            posts.append({
                "username": f"kwauthor{i}",
                "text": f"look {mint} is moving",
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 1800)),
                "author_created_at": ac,
            })
        sigs = [x_heat.keyword_signal_from_post(p, query="GTA") for p in posts]
        self.assertTrue(all(sg["handles"] and sg["source"] == "keyword" for sg in sigs))
        self.assertEqual(sigs[0]["handles"], ["kwauthor0"])
        self.assertEqual(sigs[0]["cas"][0], mint)
        authors = evolve72h.ca_mention_authors(sigs, mint, window_h=2, now=now)
        self.assertEqual(len(authors), 15)
        cfg = _cfg()
        ok, why, info = evolve72h.xheat_author_gate(mint, sigs, cfg, source="keyword", now=now)
        self.assertTrue(ok, why)
        self.assertEqual(info["authors"], 15)
        self.assertEqual(info["aged"], 15)

    def test_empty_handles_count_zero_no_false_pass(self):
        mint = "KwMintEmpty22222222222222222222222pump"
        now = time.time()
        # Dex-style keyword item (handles hard-empty) + posts with no author
        dex_kw = {
            "source": "keyword", "mint": mint, "handles": [], "cas": [mint],
            "cashtags": ["GTA"], "ts": now - 600, "text": "keyword:GTA",
        }
        no_author = x_heat.keyword_signal_from_post({
            "username": "", "text": f"CA {mint}", "created_at":
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 600)),
        })
        self.assertEqual(no_author["handles"], [])
        cfg = _cfg()
        ok, why, info = evolve72h.xheat_author_gate(
            mint, [dex_kw, no_author], cfg, source="keyword", now=now, symbol="GTA")
        self.assertFalse(ok)
        self.assertEqual(info["authors"], 0)
        self.assertIn("<8", why)

        # symbol-only mentions must not count on the keyword path (need a known CA)
        tag_only = x_heat.keyword_signal_from_post({
            "username": "someone",
            "text": "love $GTA",
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 600)),
            "author_created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 90 * 86400)),
        })
        self.assertEqual(tag_only["handles"], ["someone"])
        self.assertFalse(tag_only.get("cas"))
        authors = evolve72h.ca_mention_authors(
            [tag_only], mint, window_h=2, now=now, symbol="GTA")
        self.assertEqual(authors, [])

    def test_collect_and_attach_from_inbox_file(self):
        mint = "KwMintAttach3333333333333333333333pump"
        now = time.time()
        ac = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 80 * 86400))
        with tempfile.TemporaryDirectory() as td:
            inbox = Path(td)
            payload = {
                "source": "x_mcp_keyword",
                "query": "kimchi",
                "posts": [
                    {
                        "username": "alice",
                        "text": f"buying {mint}",
                        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 120)),
                        "author_created_at": ac,
                    },
                    {
                        "handle": "bob",
                        "text": f"also {mint}",
                        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60)),
                        "author_created_at": ac,
                    },
                    {
                        "username": "",
                        "text": f"anon {mint}",
                        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 30)),
                    },
                ],
            }
            (inbox / "keyword_fill_test.json").write_text(
                json.dumps(payload), encoding="utf-8")
            # a regular KOL file should be ignored by collect_keyword_posts
            (inbox / "kol_fill_test.json").write_text(json.dumps({
                "source": "x_mcp_search_posts_all",
                "posts": [{"username": "kolguy", "text": f"kol {mint}",
                           "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 10))}],
            }), encoding="utf-8")
            posts = x_heat.collect_keyword_posts({"inbox_max_age_hours": 18}, inbox_dir=inbox)
            self.assertEqual(len(posts), 3)
            self.assertEqual(posts[0]["handles"], ["alice"])
            self.assertEqual(posts[1]["handles"], ["bob"])
            self.assertEqual(posts[2]["handles"], [])
            kw_item = {"source": "keyword", "mint": mint, "handles": [], "cashtags": ["KIMCHI"]}
            x_heat.attach_keyword_handles([kw_item], posts)
            self.assertEqual(kw_item["handles"], ["alice", "bob"])
            # empty handles stay empty when no CA-matching authors
            other = {"source": "keyword", "mint": "XtherMintABCD444444444444444444444pump", "handles": []}
            x_heat.attach_keyword_handles([other], posts)
            self.assertEqual(other["handles"], [])


class TestAggressiveConfirm(unittest.TestCase):
    def test_age_hours_min_still_0_5(self):
        cfg = _cfg()
        self.assertEqual(cfg["aggressive"]["age_hours_min"], 0.5)
        # 刚过最低币龄仍走短窗确认，不因 0.5 被年龄门拦住
        ok, why = S.passes_aggressive(_agg_row(age_h=0.5, buys_5m=0, sells_5m=10), cfg)
        self.assertTrue(ok, why)
        ok_young, why_young = S.passes_aggressive(_agg_row(age_h=0.4), cfg)
        self.assertFalse(ok_young)
        self.assertIn("年龄", why_young)

    def test_first_sight_36m_no_confirm_not_pushed(self):
        cfg = _cfg()
        st = {}
        row = _agg_row(age_h=0.6, buys_5m=0, sells_5m=8, vol_5m=3000)  # 36 min
        ok, why, info = evolve72h.aggressive_confirm_ok(row, cfg, st, now=1_800_000_000.0)
        self.assertFalse(ok)
        self.assertEqual(why, "confirm_pending")
        self.assertEqual(info["n_prior"], 0)
        self.assertFalse(info["buy_pressure"])
        self.assertFalse(info["holder_growth"])
        self.assertFalse(info["second_volume"])
        # first sighting is recorded so a later round can confirm
        self.assertEqual(len(st[row["mint"]]["obs"]), 1)

    def test_any_one_confirmation_no_longer_passes_alone(self):
        """2026-11-16：必须同时满足持有人增长 + 买压；任一单独或二次放量不够。"""
        cfg = _cfg()
        now = 1_800_000_000.0
        # first sight + buy>=sell still does not push
        st = {}
        ok, why, info = evolve72h.aggressive_confirm_ok(
            _agg_row(age_h=0.6, buys_5m=12, sells_5m=10), cfg, st, now=now)
        self.assertFalse(ok)
        self.assertEqual(why, "confirm_pending")
        self.assertTrue(info["buy_pressure"])

        # holders up but sell pressure → no push
        st2 = {}
        row1 = _agg_row(age_h=0.7, holders=200, buys_5m=1, sells_5m=9, vol_5m=1000, vol_1h=10000)
        ok1, why1, _ = evolve72h.aggressive_confirm_ok(row1, cfg, st2, now=now)
        self.assertFalse(ok1)
        self.assertEqual(why1, "confirm_pending")
        row2 = _agg_row(age_h=0.9, holders=260, buys_5m=1, sells_5m=9, vol_5m=1000, vol_1h=10000)
        ok2, why2, info2 = evolve72h.aggressive_confirm_ok(row2, cfg, st2, now=now + 900)
        self.assertFalse(ok2)
        self.assertEqual(why2, "sell_pressure")
        self.assertTrue(info2["holder_growth"])

        # second volume burst alone → no push
        st3 = {}
        row_a = _agg_row(age_h=0.6, holders=200, buys_5m=1, sells_5m=9, vol_5m=2000, vol_1h=20000)
        self.assertFalse(evolve72h.aggressive_confirm_ok(row_a, cfg, st3, now=now)[0])
        row_b = _agg_row(age_h=0.8, holders=200, buys_5m=1, sells_5m=9, vol_5m=4000, vol_1h=20000)
        ok3, why3, info3 = evolve72h.aggressive_confirm_ok(row_b, cfg, st3, now=now + 800)
        self.assertFalse(ok3)
        self.assertEqual(why3, "no_holder_growth")
        self.assertTrue(info3["second_volume"])

        # no growth, sell pressure
        st4 = {}
        self.assertFalse(evolve72h.aggressive_confirm_ok(
            _agg_row(age_h=0.6, holders=200, buys_5m=1, sells_5m=9, vol_5m=2000, vol_1h=20000),
            cfg, st4, now=now)[0])
        ok4, why4, _ = evolve72h.aggressive_confirm_ok(
            _agg_row(age_h=0.8, holders=190, buys_5m=1, sells_5m=9, vol_5m=2100, vol_1h=21000),
            cfg, st4, now=now + 800)
        self.assertFalse(ok4)
        self.assertIn(why4, {"no_holder_growth", "sell_pressure", "confirm_pending"})

    def test_age_ge_2h_skips_gate(self):
        cfg = _cfg()
        st = {}
        row = _agg_row(age_h=2.0, buys_5m=0, sells_5m=20, holders=200)
        ok, why, info = evolve72h.aggressive_confirm_ok(row, cfg, st, now=1_800_000_000.0)
        self.assertTrue(ok)
        self.assertEqual(why, "confirm_skip_age")
        self.assertEqual(st, {})  # 不记短窗、不挡
        ok2, why2, _ = evolve72h.aggressive_confirm_ok(
            {**row, "age_h": 3.5}, cfg, {}, now=1_800_000_000.0)
        self.assertTrue(ok2)
        self.assertEqual(why2, "confirm_skip_age")

    def test_other_tracks_unaffected_helper_is_aggressive_only(self):
        """Helper is opt-in; passes_steady / hotlist 不调用它。年龄≥2h 的稳健窗不受影响。"""
        cfg = _cfg()
        # 稳健最低 2h：短窗确认默认跳过，passes_steady 逻辑不变
        self.assertEqual(cfg["steady"]["age_hours_min"], 2)
        row = {
            "age_h": 4.0, "mc": 400000, "liq": 120000, "vol_1h": 200000,
            "vol_5m": 9000, "buys_sells": 1.4, "holders": 600, "txns_1h": 250,
            "lp_locked_pct": 96, "top10_pct": 15,
        }
        ok, why = S.passes_steady(row, cfg)
        self.assertTrue(ok, why)


if __name__ == "__main__":
    unittest.main()
