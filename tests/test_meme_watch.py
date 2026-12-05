"""MEME盯盘触发逻辑测试（零网络）。"""
import sys
import time
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "scripts"))

import meme_watch as mw  # noqa: E402
import precheck  # noqa: E402


CFG = {
    "ca": mw.MEME_CA,
    "supply": 1_000_000_000,
    "hard_sl_mc": 5_500_000,
    "amc_liq_min": 700_000,
    "trailing_drawdown": 0.25,
    "seed_peak_mc": 8_100_000,
    "seed_peak_price": 0.0081,
    "whale_primary": "0x0c175c6a0065ee05f871a68783d2de432a1e6cbe",
    "whale_addresses": [
        "0x0c175c6a0065ee05f871a68783d2de432a1e6cbe",
        "0xc740974f5a920e82c9bc3028d70824ce1f0061a9",
    ],
    "whale_net_sell_tokens": 1_000_000,
    "whale_24h_sell_pct_supply": 0.02,
    "tp_mc_levels": [12_000_000, 18_000_000, 20_000_000, 25_000_000],
    "cooldown_minutes": 30,
    "alert_transfer_pausable_capability": False,
    "earnings_window": {
        "enabled": True,
        "start_bj": "2026-10-28 04:30",
        "end_bj": "2026-10-28 06:30",
        "drop_pct_30m": 0.20,
    },
}


def snap(**kw):
    base = {
        "price": 0.0076, "mc": 7_600_000, "amc_liq": 1_100_000,
        "whales": {
            "0x0c175c6a0065ee05f871a68783d2de432a1e6cbe": 31_000_000,
            "0xc740974f5a920e82c9bc3028d70824ce1f0061a9": 16_000_000,
        },
        "goplus": {"transfer_pausable": "1", "flags": []},
        "total_supply": 1_000_000_000,
    }
    base.update(kw)
    return base


class TestTriggers(unittest.TestCase):
    def ids(self, fires):
        return {f["id"] for f in fires}

    def test_quiet_baseline(self):
        st = {"peak_mc": 8_100_000, "peak_price": 0.0081, "seeded_goplus": True,
              "last_goplus": {"transfer_pausable": "1", "flags": []},
              "whale_balances": snap()["whales"]}
        self.assertEqual(self.ids(mw.evaluate_triggers(snap(), st, CFG)), set())

    def test_hard_sl(self):
        fires = mw.evaluate_triggers(snap(mc=5_400_000, price=0.0054), {"peak_mc": 8.1e6}, CFG)
        self.assertIn("hard_sl", self.ids(fires))

    def test_amc_liq(self):
        fires = mw.evaluate_triggers(snap(amc_liq=600_000), {"peak_mc": 8.1e6}, CFG)
        self.assertIn("amc_liq", self.ids(fires))

    def test_trailing_sl(self):
        # 8.1M * 0.75 = 6.075M
        fires = mw.evaluate_triggers(snap(mc=6_000_000), {"peak_mc": 8_100_000, "peak_price": 0.0081}, CFG)
        self.assertIn("trailing_sl", self.ids(fires))

    def test_tp_levels_once(self):
        st = {"peak_mc": 8.1e6, "tp_hit": {}}
        fires = mw.evaluate_triggers(snap(mc=12_500_000), st, CFG)
        self.assertIn("tp_12000000", self.ids(fires))
        st["tp_hit"] = {"12000000": True}
        fires2 = mw.evaluate_triggers(snap(mc=12_500_000), st, CFG)
        self.assertNotIn("tp_12000000", self.ids(fires2))

    def test_whale_primary_sell(self):
        st = {"peak_mc": 8.1e6, "seeded_goplus": True,
              "whale_balances": {"0x0c175c6a0065ee05f871a68783d2de432a1e6cbe": 32_000_000,
                                 "0xc740974f5a920e82c9bc3028d70824ce1f0061a9": 16_000_000}}
        s = snap(whales={"0x0c175c6a0065ee05f871a68783d2de432a1e6cbe": 30_500_000,  # sold 1.5M
                         "0xc740974f5a920e82c9bc3028d70824ce1f0061a9": 16_000_000})
        self.assertIn("whale_primary_sell", self.ids(mw.evaluate_triggers(s, st, CFG)))

    def test_whale_24h_combined(self):
        now = time.time()
        st = {
            "peak_mc": 8.1e6,
            "whale_history": [{
                "ts": now - 3600,
                "balances": {
                    "0x0c175c6a0065ee05f871a68783d2de432a1e6cbe": 40_000_000,
                    "0xc740974f5a920e82c9bc3028d70824ce1f0061a9": 20_000_000,
                },
            }],
            "whale_balances": {
                "0x0c175c6a0065ee05f871a68783d2de432a1e6cbe": 40_000_000,
                "0xc740974f5a920e82c9bc3028d70824ce1f0061a9": 20_000_000,
            },
        }
        # sold 25M total = 2.5% > 2%
        s = snap(whales={
            "0x0c175c6a0065ee05f871a68783d2de432a1e6cbe": 25_000_000,
            "0xc740974f5a920e82c9bc3028d70824ce1f0061a9": 10_000_000,
        })
        self.assertIn("whale_24h_sell", self.ids(mw.evaluate_triggers(s, st, CFG, now=now)))

    def test_transfer_pausable_baseline_no_spam(self):
        st = {}  # first run
        fires = mw.evaluate_triggers(snap(goplus={"transfer_pausable": "1", "flags": []}), st, CFG)
        self.assertNotIn("transfer_pausable", self.ids(fires))
        self.assertNotIn("transfer_pausable_flip", self.ids(fires))

    def test_transfer_anomaly_new_flag(self):
        st = {"seeded_goplus": True, "last_goplus": {"transfer_pausable": "1", "flags": []}, "peak_mc": 8.1e6}
        fires = mw.evaluate_triggers(snap(goplus={"transfer_pausable": "1", "flags": ["is_honeypot"]}), st, CFG)
        self.assertTrue(any(i.startswith("anomaly:") for i in self.ids(fires)))

    def test_earnings_30m_drop(self):
        # Beijing 2026-10-28 05:00
        now = datetime_bj_ts("2026-10-28 05:00")
        st = {
            "peak_mc": 8.1e6,
            "price_history": [{"ts": now - 30 * 60, "price": 0.010, "mc": 10_000_000}],
        }
        fires = mw.evaluate_triggers(snap(price=0.0075, mc=7_500_000), st, CFG, now=now)
        self.assertIn("earnings_drop", self.ids(fires))

    def test_cooldown_and_escalation(self):
        now = time.time()
        fires = [{"id": "hard_sl", "severity": 2, "detail": "x"}]
        st = {"last_alert": {"hard_sl": {"ts": now - 60, "severity": 2}}}
        self.assertEqual(mw.apply_cooldown(fires, st, CFG, now=now), [])
        # severity escalate
        fires2 = [{"id": "hard_sl", "severity": 3, "detail": "worse"}]
        self.assertEqual(len(mw.apply_cooldown(fires2, st, CFG, now=now)), 1)


def datetime_bj_ts(s: str) -> float:
    from datetime import datetime, timezone, timedelta
    bj = timezone(timedelta(hours=8))
    return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=bj).timestamp()


class TestPrecheckAlive(unittest.TestCase):
    def test_stale_heartbeat_but_pid_alive(self):
        import os, tempfile
        d = Path(tempfile.mkdtemp())
        hb = d / "x_heat_heartbeat"
        hb.write_text("x")
        now = time.time()
        os.utime(hb, (now - 10000, now - 10000))
        pidf = d / "x_heat.pid"
        # pretend current process is x_heat
        pidf.write_text(str(os.getpid()))
        cfg = d / "config.yaml"
        cfg.write_text("x_heat:\n  enabled: true\n")
        # monkeypatch BASE for pid path — call with explicit paths; patch helper
        old_base = precheck.BASE
        try:
            precheck.BASE = d
            res = precheck.check_xinbox(now, 3.0, hb, d / "inbox", cfg)
            # inbox empty → RUN (not SKIP for dead)
            self.assertEqual(res["decision"], "RUN")
        finally:
            precheck.BASE = old_base

    def test_stale_and_dead_skips(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        hb = d / "hb"; hb.write_text("x")
        import os
        now = time.time(); os.utime(hb, (now - 10000, now - 10000))
        cfg = d / "c.yaml"; cfg.write_text("x_heat:\n  enabled: true\n")
        old = precheck.BASE
        try:
            precheck.BASE = d
            (d / "x_heat.pid").write_text("1")  # pid 1 may be alive on linux — use impossible
            (d / "x_heat.pid").write_text("99999999")
            res = precheck.check_xinbox(now, 3.0, hb, d / "inbox", cfg, vps_check=lambda: None)
            self.assertEqual(res["decision"], "SKIP")
        finally:
            precheck.BASE = old

    def test_box_dead_falls_back_to_vps(self):
        """2026-11-04：box x_heat 不在跑 → 查 VPS（mock）；VPS active 且心跳 <1h 才 RUN。"""
        import tempfile, os
        d = Path(tempfile.mkdtemp())
        hb = d / "hb"; hb.write_text("x")
        now = time.time(); os.utime(hb, (now - 10000, now - 10000))
        cfg = d / "c.yaml"; cfg.write_text("x_heat:\n  enabled: true\n")
        old = precheck.BASE
        try:
            precheck.BASE = d
            (d / "x_heat.pid").write_text("99999999")
            ok = precheck.check_xinbox(now, 3.0, hb, d / "inbox", cfg,
                                       vps_check=lambda: {"active": "active", "heartbeat_age_s": 120})
            self.assertEqual(ok["decision"], "RUN")
            stale = precheck.check_xinbox(now, 3.0, hb, d / "inbox", cfg,
                                          vps_check=lambda: {"active": "active", "heartbeat_age_s": 7200})
            self.assertEqual(stale["decision"], "SKIP")
            down = precheck.check_xinbox(now, 3.0, hb, d / "inbox", cfg,
                                         vps_check=lambda: {"active": "inactive", "heartbeat_age_s": 60})
            self.assertEqual(down["decision"], "SKIP")
            # VPS 活着但 inbox 新鲜 → 仍按 inbox 新鲜度 SKIP
            (d / "inbox").mkdir(); (d / "inbox" / "a.json").write_text("{}")
            fresh = precheck.check_xinbox(now, 3.0, hb, d / "inbox", cfg,
                                          vps_check=lambda: {"active": "active", "heartbeat_age_s": 60})
            self.assertEqual(fresh["decision"], "SKIP")
            self.assertIn("inbox", fresh["reason"])
        finally:
            precheck.BASE = old

    def test_vps_status_parse(self):
        import subprocess
        from unittest import mock
        fake = subprocess.CompletedProcess([], 0, stdout="active\r\nHBAGE=42\r\n", stderr="")
        with mock.patch("subprocess.run", return_value=fake):
            self.assertEqual(precheck.vps_xheat_status(), {"active": "active", "heartbeat_age_s": 42})
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("x", 1)):
            self.assertIsNone(precheck.vps_xheat_status())


class TestDexPairPick(unittest.TestCase):
    def test_amc_pool_not_used_for_meme_price(self):
        # synthetic: ensure helper prefers MEME-as-base
        class H:
            def get(self, url):
                return {"pairs": [
                    {"chainId": "robinhood", "liquidity": {"usd": 1_100_000}, "priceUsd": "3.0",
                     "marketCap": 2_000_000, "pairAddress": "AMCPOOL", "url": "u1",
                     "baseToken": {"address": "0xamc", "symbol": "AMC", "name": "AMC Entertainment • Robinhood Token"},
                     "quoteToken": {"address": mw.MEME_CA, "symbol": "MEME", "name": "A Meme Coin"},
                     "volume": {"h1": 100}, "txns": {"h1": {"buys": 1, "sells": 1}}},
                    {"chainId": "robinhood", "liquidity": {"usd": 300_000}, "priceUsd": "0.0076",
                     "marketCap": 7_600_000, "pairAddress": "USDGPOOL", "url": "u2",
                     "baseToken": {"address": mw.MEME_CA, "symbol": "MEME", "name": "A Meme Coin"},
                     "quoteToken": {"address": "0xusdg", "symbol": "USDG", "name": "Global Dollar"},
                     "volume": {"h1": 50}, "txns": {"h1": {"buys": 10, "sells": 5}}},
                ]}
        out = mw.fetch_dex_snapshot(H(), mw.MEME_CA)
        self.assertAlmostEqual(out["price"], 0.0076)
        self.assertEqual(out["amc_pair"], "AMCPOOL")
        self.assertAlmostEqual(out["amc_liq"], 1_100_000)


if __name__ == "__main__":
    unittest.main()


class TestWebhookAndOutboxPrecheck(unittest.TestCase):
    def test_post_webhook_empty_url_noop(self):
        class H:
            def post_json(self, *a, **k):
                raise AssertionError("should not post")
        self.assertFalse(mw.post_webhook(H(), {"webhook_url": ""}, {"x": 1}))
        self.assertFalse(mw.post_webhook(H(), {}, {"x": 1}))

    def test_post_webhook_retries_then_ok(self):
        calls = {"n": 0}
        class H:
            def post_json(self, url, payload, timeout=None, headers=None, extra_headers=None):
                calls["n"] += 1
                if calls["n"] == 1:
                    return None
                return {"ok": True}
        self.assertTrue(mw.post_webhook(H(), {"webhook_url": "https://example.com/hook", "webhook_timeout_s": 1}, {"a": 1}))
        self.assertEqual(calls["n"], 2)

    def test_post_webhook_failure_no_raise(self):
        class H:
            def post_json(self, *a, **k):
                return None
        self.assertFalse(mw.post_webhook(H(), {"webhook_url": "https://example.com/hook", "webhook_timeout_s": 1}, {}))

    def test_meme_outbox_precheck(self):
        import tempfile, os
        d = Path(tempfile.mkdtemp())
        out = d / "outbox"; out.mkdir()
        marker = out / ".last_forwarded"
        now = time.time()
        self.assertEqual(precheck.check_meme_outbox(now, out, marker)["decision"], "SKIP")
        alert = out / "meme_watch_alert_123.json"
        alert.write_text("{}")
        self.assertEqual(precheck.check_meme_outbox(now, out, marker)["decision"], "RUN")
        marker.write_text(str(alert.stat().st_mtime + 10))
        self.assertEqual(precheck.check_meme_outbox(now, out, marker)["decision"], "SKIP")
        latest = out / "meme_watch_latest.json"
        latest.write_text("{}")
        os.utime(latest, (now + 100, now + 100))
        self.assertEqual(precheck.check_meme_outbox(now, out, marker)["decision"], "RUN")
