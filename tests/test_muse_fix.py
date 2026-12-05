"""2026-12-01 Muse 不动阈值修复：取错币、X热 seen/漏斗、inbox、漏扫日报 verdict、停机脚本。"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT))

import scanner  # noqa: E402
import rh_scan  # noqa: E402
import x_heat  # noqa: E402
import miss_report as mr  # noqa: E402
import liqsum  # noqa: E402


MINT = "A" * 44
QUOTE = "So11111111111111111111111111111111111111112"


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

    def post_json(self, *a, **k):
        return None


def pair(addr, liq, base=MINT, chain="solana", **kw):
    p = {
        "chainId": chain,
        "pairAddress": addr,
        "liquidity": ({"usd": liq} if liq is not None else {}),
        "baseToken": {"address": base, "symbol": "AAA" if base == MINT else "WSOL", "name": "Aaa"},
        "volume": {"h1": 1000},
        "marketCap": 999999 if base != MINT else 200000,
        "priceUsd": "1.23" if base != MINT else "0.002",
    }
    p.update(kw)
    return p


class TestEnrichRejectsQuoteToken(unittest.TestCase):
    def setUp(self):
        liqsum.configure({"liquidity": {"sum_all_pools": True}})

    def tearDown(self):
        liqsum.configure({})

    def test_scanner_enrich_none_when_only_quote_side(self):
        http = FakeHttp({f"tokens/{MINT}": {"pairs": [
            pair("Q1", 999999, base=QUOTE, marketCap=1_000_000, volume={"h1": 999999}),
        ]}})
        self.assertIsNone(scanner.enrich_dexscreener(http, MINT))

    def test_scanner_enrich_ignores_higher_liq_quote_pair(self):
        http = FakeHttp({f"tokens/{MINT}": {"pairs": [
            pair("Q1", 999999, base=QUOTE, marketCap=9_000_000, volume={"h1": 999999}, priceUsd="9.9"),
            pair("B1", 30000, base=MINT, marketCap=200000, volume={"h1": 1111}, priceUsd="0.002"),
        ]}})
        row = scanner.enrich_dexscreener(http, MINT)
        self.assertIsNotNone(row)
        self.assertEqual(row["symbol"], "AAA")
        self.assertEqual(row["mc"], 200000)
        self.assertEqual(row["vol_1h"], 1111.0)
        self.assertEqual(row["pair_address"], "B1")
        self.assertEqual(row["price_usd"], "0.002")

    def test_rh_enrich_none_when_only_quote_side(self):
        ca = "0x" + "a" * 40
        quote = "0x" + "b" * 40
        http = FakeHttp({f"tokens/{ca}": {"pairs": [
            pair("0xQ", 999999, base=quote, chain="robinhood", marketCap=8_000_000),
        ]}})
        self.assertIsNone(rh_scan.enrich_rh(http, ca))

    def test_rh_enrich_ignores_higher_liq_quote_pair(self):
        ca = "0x" + "a" * 40
        quote = "0x" + "b" * 40
        http = FakeHttp({f"tokens/{ca}": {"pairs": [
            pair("0xQ", 999999, base=quote, chain="robinhood", marketCap=8_000_000),
            pair("0xB", 40000, base=ca, chain="robinhood", marketCap=150000, priceUsd="0.01"),
        ]}})
        row = rh_scan.enrich_rh(http, ca)
        self.assertIsNotNone(row)
        self.assertEqual(row["mc"], 150000)
        self.assertEqual(row["liq_main"], 40000.0)

    def test_xheat_best_pair_none_when_only_quote_side(self):
        http = FakeHttp({MINT: {"pairs": [pair("Q1", 888888, base=QUOTE, marketCap=7e6)]}})
        self.assertIsNone(x_heat.best_sol_pair(http, MINT))

    def test_xheat_best_pair_prefers_base_mint(self):
        http = FakeHttp({MINT: {"pairs": [
            pair("Q1", 888888, base=QUOTE, marketCap=7e6),
            pair("B1", 20000, base=MINT, marketCap=111000),
        ]}})
        row = x_heat.best_sol_pair(http, MINT)
        self.assertIsNotNone(row)
        self.assertEqual(row["mc"], 111000)
        self.assertEqual(row["pair_url"] if False else row["mint"], MINT)


class TestRhSelfCheckUnverifiedStats(unittest.TestCase):
    def test_lp_unverified_after_rpc_stat_and_still_veto(self):
        # 自检通过但 gp 无 lp_holders → 未核实否决，不放行
        chk = rh_scan.lp_lock_check(FakeHttp(), {"ok": False, "rpc_self_check": True}, {"rh": {"lp_lock_gate": {"enabled": True, "min_locked_ratio": 0.9}}})
        self.assertIn("无lp_holders", chk.get("notes") or [])
        self.assertFalse(chk.get("verified"))
        self.assertTrue(rh_scan.lp_is_unverified_veto(chk, {"rh": {"lp_lock_gate": {"enabled": True, "min_locked_ratio": 0.9}}}))
        dec, label = rh_scan.lp_lock_decision(chk, {"rh": {"lp_lock_gate": {"enabled": True, "min_locked_ratio": 0.9}}})
        self.assertEqual(dec, "veto")
        self.assertIn("未核实", label)


class TestXHeatInboxAndSeenPolicy(unittest.TestCase):
    def test_inbox_file_stats_and_cleanup(self):
        with tempfile.TemporaryDirectory() as d:
            inbox = Path(d)
            now = time.time()
            old = inbox / "old.json"
            new = inbox / "new.json"
            old.write_text("{}")
            new.write_text("{}")
            os.utime(old, (now - 20 * 3600, now - 20 * 3600))
            os.utime(new, (now - 10 * 60, now - 10 * 60))
            st = x_heat.inbox_file_stats(inbox, now=now)
            self.assertEqual(st["n_files"], 2)
            self.assertAlmostEqual(st["age_min"], 10.0, delta=0.2)
            deleted = x_heat.cleanup_stale_inbox({"inbox_max_age_hours": 18}, inbox, now=now)
            self.assertEqual(deleted, 1)
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())
            st2 = x_heat.inbox_file_stats(inbox, now=now)
            self.assertEqual(st2["n_files"], 1)

    def test_inbox_empty_stats(self):
        with tempfile.TemporaryDirectory() as d:
            st = x_heat.inbox_file_stats(Path(d), now=time.time())
            self.assertEqual(st["n_files"], 0)
            self.assertIsNone(st["age_min"])

    def test_stale_inbox_alert_deduped(self):
        with tempfile.TemporaryDirectory() as d:
            inbox = Path(d)
            now = time.time()
            f = inbox / "old.json"
            f.write_text("{}")
            os.utime(f, (now - 90 * 60, now - 90 * 60))
            sent = []

            def fake_send(http, token, chat_id, text, **kw):
                sent.append(text)
                return True

            st = {}
            stats = {"inbox_files": x_heat.inbox_file_stats(inbox, now=now)}
            cfg_root = {"telegram": {"chat_id": 1}, "x_heat": {"inbox_stale_minutes": 60}}
            with mock.patch.object(x_heat, "INBOX_DIR", inbox), \
                 mock.patch.object(x_heat, "send_telegram", fake_send), \
                 mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "x"}):
                self.assertTrue(x_heat.maybe_alert_stale_inbox(FakeHttp(), cfg_root, st, stats, now=now))
                self.assertEqual(len(sent), 1)
                # 同一次中断不再刷
                self.assertFalse(x_heat.maybe_alert_stale_inbox(FakeHttp(), cfg_root, st, stats, now=now))
                self.assertEqual(len(sent), 1)
                # 新文件到达后复位，再次过期才会再提醒
                fresh = inbox / "fresh.json"
                fresh.write_text("{}")
                os.utime(fresh, (now - 5 * 60, now - 5 * 60))
                stats2 = {"inbox_files": x_heat.inbox_file_stats(inbox, now=now)}
                self.assertFalse(x_heat.maybe_alert_stale_inbox(FakeHttp(), cfg_root, st, stats2, now=now))
                self.assertFalse(st.get("inbox_stale_alerted"))

    def test_heartbeat_includes_inbox_fields(self):
        with tempfile.TemporaryDirectory() as d:
            hb = Path(d) / "x_heat_heartbeat"
            inbox = Path(d)
            (inbox / "a.json").write_text("{}")
            with mock.patch.object(x_heat, "HEARTBEAT_PATH", hb), \
                 mock.patch.object(x_heat, "INBOX_DIR", inbox):
                x_heat.touch_heartbeat(3, "round-start")
            payload = json.loads(hb.read_text())
            self.assertEqual(payload["inbox_n"], 1)
            self.assertIsNotNone(payload["inbox_age_min"])


class TestMissReportVerdict(unittest.TestCase):
    def _pool(self, mint, pct=600, mc=800000, name="FOO / SOL"):
        return {"attributes": {"name": name, "price_change_percentage": {"h24": str(pct)},
                               "market_cap_usd": str(mc), "reserve_in_usd": "80000",
                               "pool_created_at": "2026-11-03T21:18:08Z", "volume_usd": {"h24": "1000000"}},
                "relationships": {"base_token": {"data": {"id": "solana_" + mint}}}}

    def test_hours_is_72(self):
        src = Path(mr.__file__).read_text(encoding="utf-8")
        self.assertIn("rows_for(cands, hours=72)", src)
        self.assertNotIn("rows_for(cands, hours=24)", src)

    def test_never_seen_is_true_miss(self):
        pools = mr.parse_pools({"data": [self._pool("Z")]}, "t")
        out = mr.pick_misses(pools, lambda m: False, {})
        self.assertEqual(out[0]["trace"]["verdict"], "真漏")
        self.assertIn("从未", out[0]["trace"]["reason"])

    def test_hardgate_is_correct_block_not_no_track(self):
        now = time.time()
        # 48h 前的硬门槛记录（24h 窗口会丢，72h 窗口能看到）——pick_misses 直接吃传入的 rows
        rows = {"H": [
            {"ts": now - 48 * 3600, "mint": "H", "o": "gate:liq_mc", "src": ["gt_trend_1h"]},
            {"ts": now - 47 * 3600, "mint": "H", "o": "no_track"},
        ]}
        pools = mr.parse_pools({"data": [self._pool("H")]}, "t")
        out = mr.pick_misses(pools, lambda m: False, rows)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["trace"]["verdict"], "正确拦截")
        self.assertNotIn("从未进入", out[0]["trace"]["reason"])
        self.assertNotIn("no_track", out[0]["trace"]["reason"])
        self.assertIn("硬门槛", out[0]["trace"]["reason"])
        md = mr.build_markdown("20261201", out)
        self.assertIn("[正确拦截]", md)

    def test_cut_by_cap_is_true_miss(self):
        rows = {"A": [{"ts": time.time(), "mint": "A", "o": "cut_by_cap", "src": ["gt_trend_1h"]}]}
        pools = mr.parse_pools({"data": [self._pool("A")]}, "t")
        out = mr.pick_misses(pools, lambda m: False, rows)
        self.assertEqual(out[0]["trace"]["verdict"], "真漏")
        md = mr.build_markdown("20261201", out)
        self.assertIn("[真漏]", md)


class TestStopStartScripts(unittest.TestCase):
    def test_stop_sh_uses_dir_and_systemd(self):
        text = (ROOT / "stop.sh").read_text()
        self.assertNotIn('pkill -f "/workspace/scan-bot/scanner.py"', text)
        self.assertIn("$DIR/scanner.py", text)
        self.assertIn("systemctl", text)
        self.assertIn(".maintenance", text)
        self.assertIn("scan-bot-health.timer", text)
        self.assertIn("scan-bot-scanner.service", text)
        self.assertIn("scan-bot-xheat.service", text)

    def test_start_sh_systemd_no_watchdog(self):
        text = (ROOT / "start.sh").read_text()
        # systemd 分支在 token 检查之前，且不启动 watchdog
        sys_idx = text.find("if use_systemd")
        token_idx = text.find("TELEGRAM_BOT_TOKEN")
        self.assertGreaterEqual(sys_idx, 0)
        self.assertLess(sys_idx, token_idx)
        cut = text.find("TELEGRAM_BOT_TOKEN not set")
        systemd_block = text[:cut] if cut >= 0 else text
        self.assertIn("systemctl", systemd_block)
        self.assertNotIn("watchdog.sh", systemd_block)

    def test_health_honors_maintenance_flag(self):
        text = (ROOT / "scan-bot-health").read_text()
        self.assertIn(".maintenance", text)
        self.assertIn("skip heartbeat restart", text)
        # 磁盘检查在 exit 0 之前
        self.assertLess(text.find("disk_check_scanbot"), text.rfind("exit 0"))


if __name__ == "__main__":
    unittest.main()
