"""Unit tests for 2026-11-01 evolve72h helpers — no live network."""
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
import evolve72h  # noqa: E402
import rh_scan  # noqa: E402


class TestNormSym(unittest.TestCase):
    def test_collides_spaces_and_punct(self):
        self.assertEqual(evolve72h.norm_sym("GTA VI"), "GTAVI")
        self.assertEqual(evolve72h.norm_sym("gtavi"), "GTAVI")
        self.assertEqual(evolve72h.norm_sym("$GTA-VI"), "GTAVI")
        self.assertEqual(evolve72h.norm_sym(" GTA_VI "), "GTAVI")
        self.assertNotEqual(evolve72h.norm_sym("GTA"), evolve72h.norm_sym("GTAVI"))


class TestRhCooldownNorm(unittest.TestCase):
    def test_gtavi_variants_collide(self):
        ca1 = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        ca2 = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        seen = {
            rh_scan.seen_key(ca1): {
                "track": "RH", "symbol": "GTA VI",
                "first_ts": time.time(), "last_ts": time.time(),
            }
        }
        self.assertTrue(rh_scan._rh_symbol_on_cooldown(seen, "GTAVI", ca2, 72))
        self.assertTrue(rh_scan._rh_symbol_on_cooldown(seen, "gta-vi", ca2, 72))
        self.assertFalse(rh_scan._rh_symbol_on_cooldown(seen, "OTHER", ca2, 72))


class TestGoplusDefer(unittest.TestCase):
    def test_queue_wait_then_exhaust(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "gp.json"
            cfg = {"rh": {"goplus_defer": {"enabled": True, "recheck_minutes": 0.0001, "max_tries": 2}}}
            # first miss → wait
            w, ent = evolve72h.goplus_defer_should_wait("0xAbC", cfg, st={})
            # use file-backed via patch
            st = {}
            w, ent = evolve72h.goplus_defer_should_wait("0xabc", cfg, now=1000.0, st=st)
            self.assertTrue(w)
            self.assertEqual(ent["tries"], 1)
            # same instant still waiting
            w2, _ = evolve72h.goplus_defer_should_wait("0xabc", cfg, now=1000.0, st=st)
            self.assertTrue(w2)
            # after interval, ready for recheck (not waiting, not exhausted)
            w3, ent3 = evolve72h.goplus_defer_should_wait("0xabc", cfg, now=1000.0 + 1.0, st=st)
            self.assertFalse(w3)
            self.assertFalse(ent3.get("exhausted"))
            # mark failed tries to exhaust
            evolve72h.goplus_defer_mark_try("0xabc", False, cfg, st=st)
            evolve72h.goplus_defer_mark_try("0xabc", False, cfg, st=st)
            self.assertTrue(st["0xabc"].get("exhausted"))
            w4, ent4 = evolve72h.goplus_defer_should_wait("0xabc", cfg, now=2000.0, st=st)
            self.assertFalse(w4)
            self.assertTrue(ent4.get("exhausted"))


class TestNearMiss(unittest.TestCase):
    def test_records_within_slack(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "nm.jsonl"
            cfg = {"near_miss": {"enabled": True}}
            evolve72h.record_near_miss(
                track="激进", symbol="ABC", mint="Mint111", gate="mc_min",
                value=48000, threshold=50000, detail="near", cfg=cfg, path=path,
            )
            lines = path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            row = json.loads(lines[0])
            self.assertEqual(row["gate"], "mc_min")
            evolve72h.maybe_near_miss_numeric(
                track="激进", symbol="ABC", mint="Mint111", gate="mc_min",
                value=48000, threshold=50000, mode="below", slack=0.15, cfg=cfg,
            )
            # default path — just ensure no throw; value path uses NEAR_MISS_LOG
            evolve72h.maybe_near_miss_numeric(
                track="激进", symbol="ABC", mint="Mint111", gate="mc_min",
                value=10000, threshold=50000, mode="below", slack=0.15, cfg=cfg,
            )


class TestAuthorGate(unittest.TestCase):
    def _sig(self, handle, mint, age_h=0.5, author_age_days=60):
        now = time.time()
        ac = None
        if author_age_days is not None:
            ac = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - author_age_days * 86400))
        return {
            "source": "inbox",
            "handles": [handle],
            "cas": [mint],
            "mint": mint,
            "ts": now - age_h * 3600,
            "author_created_at": ac,
        }

    def test_requires_15_and_10_aged(self):
        mint = "So11111111111111111111111111111111111111112"
        cfg = {"x_heat": {"author_gate": {
            "enabled": True, "window_h": 2, "min_authors": 15,
            "min_aged_authors": 10, "min_account_age_days": 30,
        }}}
        sigs = [self._sig(f"u{i}", mint, author_age_days=60) for i in range(15)]
        ok, why, info = evolve72h.xheat_author_gate(mint, sigs, cfg)
        self.assertTrue(ok, why)
        self.assertEqual(info["authors"], 15)
        # only 9 authors
        ok2, why2, _ = evolve72h.xheat_author_gate(mint, sigs[:9], cfg)
        self.assertFalse(ok2)
        self.assertIn("作者", why2)
        # 15 authors but 8 young → aged=7 < 10
        sigs_young = [self._sig(f"y{i}", mint, author_age_days=5) for i in range(8)]
        sigs_old = [self._sig(f"o{i}", mint, author_age_days=90) for i in range(7)]
        ok3, why3, info3 = evolve72h.xheat_author_gate(mint, sigs_young + sigs_old, cfg)
        self.assertFalse(ok3)
        self.assertEqual(info3["authors"], 15)
        self.assertEqual(info3["aged"], 7)

    def test_per_source_kol_inbox_3_5_dex_keyword_8(self):
        """2026-11-16：kol_inbox 3/5；keyword/dex 顶层作者数 15→8（成熟作者仍 10）。"""
        import yaml
        cfg = yaml.safe_load((Path(__file__).resolve().parent.parent / "config.yaml").read_text(encoding="utf-8"))
        mint = "So11111111111111111111111111111111111111112"
        self.assertEqual(cfg["x_heat"]["author_gate"]["per_source"]["kol_inbox"]["min_authors"], 3)
        self.assertEqual(cfg["x_heat"]["author_gate"]["per_source"]["kol_inbox"]["min_aged_authors"], 5)
        sigs5 = [self._sig(f"k{i}", mint, author_age_days=60) for i in range(5)]
        ok5, why5, _ = evolve72h.xheat_author_gate(mint, sigs5, cfg, source="kol_inbox")
        self.assertTrue(ok5, why5)
        ok4, why4, _ = evolve72h.xheat_author_gate(mint, sigs5[:4], cfg, source="kol_inbox")
        self.assertFalse(ok4)
        self.assertIn("<5", why4)
        ok2, why2, _ = evolve72h.xheat_author_gate(mint, sigs5[:2], cfg, source="kol_inbox")
        self.assertFalse(ok2)
        self.assertIn("<3", why2)
        for src in ("dex_boost", "dex_profile", "inbox", "keyword", None):
            okd, whyd, _ = evolve72h.xheat_author_gate(mint, sigs5, cfg, source=src)
            self.assertFalse(okd, src)
            self.assertIn("<8", whyd)
        g = cfg["x_heat"]["author_gate"]
        self.assertEqual((g["min_authors"], g["min_aged_authors"]), (8, 10))

    def test_cashtag_counts_for_kol_inbox_not_dex(self):
        """2026-11-07：KOL inbox 仅 $TICKER cashtag、无 CA 时，symbol 匹配应计作者；dex 不蒙混；错配 mint 不计。"""
        import yaml
        cfg = yaml.safe_load((Path(__file__).resolve().parent.parent / "config.yaml").read_text(encoding="utf-8"))
        mint = "SoMintAbc111111111111111111111111111111111"
        other = "SoMintOther2222222222222222222222222222222"
        now = time.time()

        def cashtag_sig(handle, *, source="kol_inbox", sg_mint=None, cas=None, tag="ABC"):
            ac = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60 * 86400))
            return {
                "source": source,
                "handles": [handle],
                "cas": list(cas) if cas is not None else [],
                "mint": sg_mint,
                "cashtags": [tag],
                "ts": now - 0.5 * 3600,
                "author_created_at": ac,
            }

        # 10 个老号：仅 cashtag=$ABC、无 CA → kol_inbox 应过（min_authors3 / min_aged5）
        sigs = [cashtag_sig(f"k{i}") for i in range(10)]
        ok, why, info = evolve72h.xheat_author_gate(
            mint, sigs, cfg, source="kol_inbox", symbol="ABC")
        self.assertTrue(ok, why)
        self.assertEqual(info["authors"], 10)

        # 同 kol_inbox 信号、候选源=dex_boost：作者仍计 10；顶层 8 且成熟 10 → 现可通过
        ok_dex, why_dex, info_dex = evolve72h.xheat_author_gate(
            mint, sigs, cfg, source="dex_boost", symbol="ABC")
        self.assertTrue(ok_dex, why_dex)
        self.assertEqual(info_dex["authors"], 10)

        # 信号自身 source=dex_boost：不得靠 symbol/cashtag 蒙混 → 作者 0
        dex_sigs = [cashtag_sig(f"d{i}", source="dex_boost") for i in range(10)]
        authors_dex = evolve72h.ca_mention_authors(dex_sigs, mint, symbol="ABC")
        self.assertEqual(authors_dex, [])
        ok_dex2, why_dex2, info_dex2 = evolve72h.xheat_author_gate(
            mint, dex_sigs, cfg, source="dex_boost", symbol="ABC")
        self.assertFalse(ok_dex2)
        self.assertEqual(info_dex2["authors"], 0)
        self.assertIn("<8", why_dex2)

        # cashtag 匹配但 sg.mint 是另一个 mint → 不计
        bad = [cashtag_sig(f"b{i}", sg_mint=other) for i in range(10)]
        authors = evolve72h.ca_mention_authors(bad, mint, symbol="ABC")
        self.assertEqual(authors, [])
        ok_bad, why_bad, info_bad = evolve72h.xheat_author_gate(
            mint, bad, cfg, source="kol_inbox", symbol="ABC")
        self.assertFalse(ok_bad)
        self.assertEqual(info_bad["authors"], 0)

        # cas 里已有其它 mint（与目标不同）→ 不因 cashtag 计入
        wrong_cas = [cashtag_sig(f"c{i}", cas=[other]) for i in range(10)]
        authors2 = evolve72h.ca_mention_authors(wrong_cas, mint, symbol="ABC")
        self.assertEqual(authors2, [])

        # 无 symbol 时仍不按 cashtag 计（保持旧行为）
        authors3 = evolve72h.ca_mention_authors(sigs, mint, symbol=None)
        self.assertEqual(authors3, [])

    def test_kol_origin_posts_count_beyond_2h_within_inbox_age(self):
        """2026-11-11：KOL 起源帖 >2h 且 ≤inbox_max_age_hours 仍计作者；非 KOL 来源仍 2h；门槛不变。"""
        import yaml
        cfg = yaml.safe_load((Path(__file__).resolve().parent.parent / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(cfg["x_heat"]["inbox_max_age_hours"], 18)
        g = cfg["x_heat"]["author_gate"]
        self.assertEqual((g["min_authors"], g["min_aged_authors"], g["window_h"]), (8, 10, 2))
        self.assertEqual(g["per_source"]["kol_inbox"]["min_authors"], 3)
        self.assertEqual(g["per_source"]["kol_inbox"]["min_aged_authors"], 5)
        mint = "SoMintKolWin11111111111111111111111111111"
        now = time.time()

        def sig(handle, *, source="kol_inbox", age_h=5.0, author_age_days=60, tag=None, cas=None):
            ac = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - author_age_days * 86400))
            row = {
                "source": source,
                "handles": [handle],
                "cas": list(cas) if cas is not None else [mint],
                "mint": mint if cas is None else (cas[0] if cas else None),
                "ts": now - age_h * 3600,
                "author_created_at": ac,
            }
            if tag:
                row["cashtags"] = [tag]
                if cas is not None:
                    row["mint"] = None if not cas else cas[0]
            return row

        # 10 个 5h 前的 KOL 起源帖（有 CA）→ 超过 2h 但仍计，kol_inbox 门槛 3/5 应过
        kol_old = [sig(f"k{i}", source="kol_inbox", age_h=5.0) for i in range(10)]
        ok, why, info = evolve72h.xheat_author_gate(
            mint, kol_old, cfg, source="kol_inbox", now=now)
        self.assertTrue(ok, why)
        self.assertEqual(info["authors"], 10)
        self.assertEqual(info["aged"], 10)
        self.assertEqual(info["window_h"], 2.0)
        self.assertEqual(info["kol_window_h"], 18.0)

        # inbox 灌入（非 curated KOL handle，但同属 KOL 起源帖）5h 前也计
        inbox_old = [sig(f"i{i}", source="inbox", age_h=5.0) for i in range(10)]
        authors_inbox = evolve72h.ca_mention_authors(
            inbox_old, mint, window_h=2, now=now, kol_window_h=18)
        self.assertEqual(len(authors_inbox), 10)

        # 19h 前的 KOL 起源帖超过 inbox 留存 → 不计
        too_old = [sig(f"z{i}", source="kol_inbox", age_h=19.0) for i in range(10)]
        authors_too = evolve72h.ca_mention_authors(
            too_old, mint, window_h=2, now=now, kol_window_h=18)
        self.assertEqual(authors_too, [])
        ok19, why19, info19 = evolve72h.xheat_author_gate(
            mint, too_old, cfg, source="kol_inbox", now=now)
        self.assertFalse(ok19)
        self.assertEqual(info19["authors"], 0)
        self.assertIn("<3", why19)

        # 刚好 18h 边界：age == 18h 应计（> cap 才丢）
        edge = [sig(f"e{i}", source="kol_inbox", age_h=18.0) for i in range(10)]
        authors_edge = evolve72h.ca_mention_authors(
            edge, mint, window_h=2, now=now, kol_window_h=18)
        self.assertEqual(len(authors_edge), 10)

        # 非 KOL 来源 5h 前即使带 CA 也不计（2h 窗口不变）
        for src in ("keyword", "dex_boost", "dex_profile"):
            other = [sig(f"{src}{i}", source=src, age_h=5.0) for i in range(15)]
            authors_o = evolve72h.ca_mention_authors(
                other, mint, window_h=2, now=now, kol_window_h=18)
            self.assertEqual(authors_o, [], src)
            ok_o, why_o, info_o = evolve72h.xheat_author_gate(
                mint, other, cfg, source=src, now=now)
            self.assertFalse(ok_o, src)
            self.assertEqual(info_o["authors"], 0, src)
            self.assertIn("<8", why_o)

        # 非 KOL 来源 1h 内仍计；7 个不够 keyword 的 8 门槛（10 个老号现已够 8，且成熟仍要 10）
        recent_kw = [sig(f"w{i}", source="keyword", age_h=1.0) for i in range(7)]
        ok_kw, why_kw, info_kw = evolve72h.xheat_author_gate(
            mint, recent_kw, cfg, source="keyword", now=now)
        self.assertFalse(ok_kw)
        self.assertEqual(info_kw["authors"], 7)
        self.assertIn("<8", why_kw)

        # 11-07：$TICKER 仅在 inbox/kol_inbox 且无其它 CA 时计入；5h 前同样成立
        tag_sigs = [sig(f"t{i}", source="kol_inbox", age_h=5.0, tag="ABC", cas=[]) for i in range(10)]
        # 清掉默认 mint
        for s in tag_sigs:
            s["mint"] = None
            s["cas"] = []
        authors_tag = evolve72h.ca_mention_authors(
            tag_sigs, mint, window_h=2, now=now, symbol="ABC", kol_window_h=18)
        self.assertEqual(len(authors_tag), 10)
        ok_tag, why_tag, info_tag = evolve72h.xheat_author_gate(
            mint, tag_sigs, cfg, source="kol_inbox", symbol="ABC", now=now)
        self.assertTrue(ok_tag, why_tag)
        self.assertEqual(info_tag["authors"], 10)

        other = "SoMintOther2222222222222222222222222222222"
        bad = []
        for i in range(10):
            s = sig(f"b{i}", source="kol_inbox", age_h=5.0, tag="ABC", cas=[other])
            s["mint"] = other
            bad.append(s)
        authors_bad = evolve72h.ca_mention_authors(
            bad, mint, window_h=2, now=now, symbol="ABC", kol_window_h=18)
        self.assertEqual(authors_bad, [])

        # 未传 kol_window_h 时保持旧行为：5h 前的 KOL 帖不计
        authors_legacy = evolve72h.ca_mention_authors(
            kol_old, mint, window_h=2, now=now)
        self.assertEqual(authors_legacy, [])


class TestRpcSelfCheckPure(unittest.TestCase):

    def test_block_when_owner_live(self):
        class H:
            def post_json(self, rpc, payload):
                if payload["method"] == "eth_call":
                    # non-zero owner
                    return {"result": "0x" + "0" * 24 + "deadbeef" + "cafebabe"}
                return {"result": "0x"}
            def get(self, url):
                return None
        ok, why, _ = evolve72h.rh_rpc_self_check(H(), "0x" + "11" * 20, {"rh": {"rpc_self_check": {"enabled": True}}})
        self.assertFalse(ok)
        self.assertIn("owner", why)


class TestRugcheckFallback(unittest.TestCase):
    def test_missing_is_fail(self):
        ok, why = evolve72h.rugcheck_fallback_ok(None, {"rugcheck_fallback": {"enabled": True}})
        self.assertFalse(ok)
        self.assertIn("缺失", why)

    def test_pass_clean(self):
        rc = {
            "mintAuthority": None, "freezeAuthority": None,
            "lp_locked_pct": 95, "raw": {"graphInsidersDetected": 0},
        }
        ok, why = evolve72h.rugcheck_fallback_ok(rc, {"rugcheck_fallback": {"enabled": True}})
        self.assertTrue(ok, why)


if __name__ == "__main__":
    unittest.main()
