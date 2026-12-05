"""2026-12-01：热榜按币龄分档去重（≤72h 仍 24h，>72h 改为 72h）+ 撞名体育简称。零网络。"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "")

import yaml  # noqa: E402
import reliab  # noqa: E402
import scanner as S  # noqa: E402


def _cfg():
    return yaml.safe_load((BASE / "config.yaml").read_text(encoding="utf-8"))


HOT_CFG = {
    "dedupe_hours": 24,
    "dedupe_hours_old": 72,
    "dedupe_old_age_hours": 72,
}


class TestHotlistAgeDedupe(unittest.TestCase):
    def test_hours_tier(self):
        self.assertEqual(S.hotlist_dedupe_hours(HOT_CFG, 12), 24)
        self.assertEqual(S.hotlist_dedupe_hours(HOT_CFG, 71.9), 24)
        self.assertEqual(S.hotlist_dedupe_hours(HOT_CFG, 72), 24)  # 未超过 72h
        self.assertEqual(S.hotlist_dedupe_hours(HOT_CFG, 72.01), 72)
        self.assertEqual(S.hotlist_dedupe_hours(HOT_CFG, 200), 72)
        self.assertEqual(S.hotlist_dedupe_hours(HOT_CFG, None), 24)
        self.assertEqual(S.hotlist_dedupe_hours(HOT_CFG, "bad"), 24)

    def test_missing_old_keys_keep_24h(self):
        self.assertEqual(S.hotlist_dedupe_hours({"dedupe_hours": 24}, 200), 24)

    def test_config_values_not_global(self):
        cfg = _cfg()
        self.assertEqual(cfg["hotlist"]["dedupe_hours"], 24)
        self.assertEqual(cfg["hotlist"]["dedupe_hours_old"], 72)
        self.assertEqual(cfg["hotlist"]["dedupe_old_age_hours"], 72)
        self.assertEqual(cfg["scan"]["dedupe_hours"], 24)
        self.assertEqual(cfg["hotlist"]["age_hours_max"], 504)
        self.assertEqual(cfg["hotlist"]["mc_max"], 5000000)
        self.assertEqual(cfg["susie_webhook_url"], "")
        self.assertEqual(cfg["viral"]["min_same_symbol_peers"], 3)
        g = cfg["x_heat"]["author_gate"]
        self.assertEqual(g["min_authors"], 8)
        self.assertEqual(g["min_aged_authors"], 10)
        self.assertEqual(g["per_source"]["kol_inbox"]["min_authors"], 3)
        self.assertEqual(g["per_source"]["kol_inbox"]["min_aged_authors"], 5)

    def test_young_token_still_24h(self):
        now = 2_000_000.0
        mint = "YoungMint11111111111111111111111111111111"
        # 30h ago: young token should be free to re-push
        st = {mint: {"ts": now - 30 * 3600}}
        seen = {mint: {"last_ts": now - 30 * 3600}}
        self.assertFalse(S.hotlist_dedupe_blocked(HOT_CFG, 50, mint, st, seen, now=now))
        # 10h ago: still blocked
        st = {mint: {"ts": now - 10 * 3600}}
        seen = {mint: {"last_ts": now - 10 * 3600}}
        self.assertTrue(S.hotlist_dedupe_blocked(HOT_CFG, 50, mint, st, seen, now=now))
        # just inside / outside 24h
        st = {mint: {"ts": now - 24 * 3600 + 1}}
        self.assertTrue(S.hotlist_dedupe_blocked(HOT_CFG, 20, mint, st, {}, now=now))
        st = {mint: {"ts": now - 24 * 3600}}
        self.assertFalse(S.hotlist_dedupe_blocked(HOT_CFG, 20, mint, st, {}, now=now))

    def test_old_token_uses_72h(self):
        now = 2_000_000.0
        mint = "OldMint1111111111111111111111111111111111"
        # 30h / 55h ago: would have passed 24h, and 55h would have passed old 48h; must stay blocked at 72h
        st = {mint: {"ts": now - 30 * 3600}}
        seen = {mint: {"last_ts": now - 30 * 3600}}
        self.assertTrue(S.hotlist_dedupe_blocked(HOT_CFG, 116, mint, st, seen, now=now))
        self.assertTrue(S.hotlist_dedupe_blocked(HOT_CFG, 80, mint, st, seen, now=now))
        st = {mint: {"ts": now - 55 * 3600}}
        seen = {mint: {"last_ts": now - 55 * 3600}}
        self.assertTrue(S.hotlist_dedupe_blocked(HOT_CFG, 116, mint, st, seen, now=now))
        # 48h elapsed: still blocked under 72h window
        st = {mint: {"ts": now - 48 * 3600}}
        seen = {mint: {"last_ts": now - 48 * 3600}}
        self.assertTrue(S.hotlist_dedupe_blocked(HOT_CFG, 116, mint, st, seen, now=now))
        # 72h elapsed: allowed
        st = {mint: {"ts": now - 72 * 3600}}
        seen = {mint: {"last_ts": now - 72 * 3600}}
        self.assertFalse(S.hotlist_dedupe_blocked(HOT_CFG, 116, mint, st, seen, now=now))
        # just inside 72h
        st = {mint: {"ts": now - 72 * 3600 + 1}}
        self.assertTrue(S.hotlist_dedupe_blocked(HOT_CFG, 200, mint, st, {}, now=now))
        # seen last_ts alone also counts (other-track push)
        self.assertTrue(S.hotlist_dedupe_blocked(
            HOT_CFG, 100, mint, {}, {mint: {"last_ts": now - 36 * 3600}}, now=now))
        self.assertTrue(S.hotlist_dedupe_blocked(
            HOT_CFG, 100, mint, {}, {mint: {"last_ts": now - 48 * 3600}}, now=now))
        self.assertFalse(S.hotlist_dedupe_blocked(
            HOT_CFG, 100, mint, {}, {mint: {"last_ts": now - 72 * 3600}}, now=now))

    def test_never_pushed_not_blocked(self):
        now = 2_000_000.0
        mint = "FreshMint11111111111111111111111111111111"
        self.assertFalse(S.hotlist_dedupe_blocked(HOT_CFG, 10, mint, {}, {}, now=now))
        self.assertFalse(S.hotlist_dedupe_blocked(HOT_CFG, 200, mint, {}, {}, now=now))


class TestSportsMajors(unittest.TestCase):
    SPORTS = ["NBA", "NFL", "UFC", "FIFA", "MLB", "NHL"]

    def test_sports_in_shared_majors_list(self):
        cfg = _cfg()
        majors = cfg["name_collision"]["majors"]
        self.assertEqual(cfg["x_heat"]["no_ca_cashtag_ignore"], majors)
        for t in self.SPORTS:
            self.assertIn(t, majors)
        # 只加这 6 个体育简称：清单仍含既有美股代码
        for t in ("AMD", "TSLA", "NFLX", "MAGA"):
            self.assertIn(t, majors)

    def test_collision_matches_like_amd_tsla(self):
        cfg = _cfg()
        for t in self.SPORTS:
            self.assertTrue(reliab.name_collision(t, "whatever", cfg), t)
            self.assertTrue(reliab.name_collision(f"${t.lower()}", "x", cfg), t)
            self.assertTrue(reliab.name_collision("XYZ", t, cfg), t)
        self.assertTrue(reliab.name_collision("AMD", "x", cfg))
        self.assertTrue(reliab.name_collision("TSLA", "x", cfg))
        self.assertFalse(reliab.name_collision("NBAPEPE", "NBAPEPE", cfg))
        self.assertFalse(reliab.name_collision("WNBA", "WNBA", cfg))


if __name__ == "__main__":
    unittest.main()
