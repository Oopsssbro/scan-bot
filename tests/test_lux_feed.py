"""lux_feed: Muse/Lux read-only target journal. Offline only; no network."""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import alert_journal  # noqa: E402
import lux_feed  # noqa: E402

SOL_CA = "So11111111111111111111111111111111111111112"
EVM_CA = "0x385F4F8AE47651CE5F58F5265395A669F8281E18"
EVM_CA_LOWER = EVM_CA.lower()


def _lines(path: Path) -> list:
    if not path.exists():
        return []
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if raw.strip():
            out.append(json.loads(raw))
    return out


def _status(dirpath: Path) -> dict:
    return json.loads((dirpath / "status.json").read_text(encoding="utf-8"))


class TestLuxFeed(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.feed = self.tmp / "lux"
        self.journal = self.tmp / "journal"

    def test_append_json_format_and_required_fields(self):
        ok = lux_feed.record_target(
            contract_address=SOL_CA,
            chain="solana",
            symbol="$PEPE",
            name="Pepe",
            market_cap_usd=123456.0,
            liquidity_usd=50000,
            pair_address="Pair111",
            reason="放量",
            track="热榜",
            discovered_at="2026-11-30T17:00:00Z",
            feed_dir=self.feed,
        )
        self.assertTrue(ok)
        rows = _lines(self.feed / "targets.jsonl")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(
            list(row.keys()),
            [
                "contract_address",
                "chain",
                "discovered_at",
                "symbol",
                "name",
                "market_cap_usd",
                "liquidity_usd",
                "pair_address",
                "reason",
            ],
        )
        self.assertEqual(row["contract_address"], SOL_CA)
        self.assertEqual(row["chain"], "solana")
        self.assertEqual(row["discovered_at"], "2026-11-30T17:00:00Z")
        self.assertTrue(row["discovered_at"].endswith("Z"))
        self.assertEqual(row["symbol"], "PEPE")
        self.assertEqual(row["name"], "Pepe")
        self.assertEqual(row["market_cap_usd"], 123456)
        self.assertEqual(row["liquidity_usd"], 50000)
        self.assertEqual(row["pair_address"], "Pair111")
        self.assertEqual(row["reason"], "热榜：放量")
        st = _status(self.feed)
        self.assertEqual(st["total_targets"], 1)
        self.assertEqual(st["last_target"]["contract_address"], SOL_CA)
        self.assertEqual(st["last_target"]["discovered_at"], "2026-11-30T17:00:00Z")
        self.assertEqual(st["last_scan_at"], "2026-11-30T17:00:00Z")

    def test_dedup_same_ca_chain(self):
        kw = dict(mint=SOL_CA, chain="solana", symbol="AAA", track="激进", feed_dir=self.feed)
        self.assertTrue(lux_feed.record_target(**kw, reason="首次"))
        self.assertFalse(lux_feed.record_target(**kw, reason="再次"))
        rows = _lines(self.feed / "targets.jsonl")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "激进：首次")
        self.assertEqual(_status(self.feed)["total_targets"], 1)

    def test_evm_ca_normalized_and_deduped(self):
        self.assertTrue(
            lux_feed.record_target(
                contract_address=EVM_CA, chain="ethereum", track="X热", feed_dir=self.feed
            )
        )
        self.assertFalse(
            lux_feed.record_target(
                contract_address=EVM_CA_LOWER, chain="Ethereum", track="X热", feed_dir=self.feed
            )
        )
        rows = _lines(self.feed / "targets.jsonl")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["contract_address"], EVM_CA_LOWER)
        self.assertEqual(rows[0]["chain"], "ethereum")

    def test_same_ca_different_chain_is_not_deduped(self):
        self.assertTrue(lux_feed.record_target(mint=EVM_CA, chain="ethereum", feed_dir=self.feed))
        self.assertTrue(lux_feed.record_target(mint=EVM_CA, chain="robinhood", feed_dir=self.feed, track="RH"))
        self.assertEqual(len(_lines(self.feed / "targets.jsonl")), 2)

    def test_missing_fields_are_null(self):
        ok = lux_feed.record_target(mint=SOL_CA, chain="solana", feed_dir=self.feed, track="稳健")
        self.assertTrue(ok)
        row = _lines(self.feed / "targets.jsonl")[0]
        for k in ("symbol", "name", "market_cap_usd", "liquidity_usd", "pair_address"):
            self.assertIn(k, row)
            self.assertIsNone(row[k])
        self.assertEqual(row["reason"], "稳健")
        self.assertIsNotNone(row["discovered_at"])
        self.assertTrue(row["discovered_at"].endswith("Z"))

    def test_no_mint_writes_nothing(self):
        self.assertFalse(lux_feed.record_target(symbol="NOCA", track="X热", reason="无CA", feed_dir=self.feed))
        self.assertFalse((self.feed / "targets.jsonl").exists())

    def test_infer_chain_rh_and_evm_and_solana(self):
        self.assertEqual(lux_feed.infer_chain("RH", EVM_CA, {}), "robinhood")
        self.assertEqual(lux_feed.infer_chain("热榜", EVM_CA, {}), "ethereum")
        self.assertEqual(lux_feed.infer_chain("热榜", SOL_CA, {}), "solana")
        self.assertEqual(lux_feed.infer_chain("热榜", SOL_CA, {"chain": "base"}), "base")

    def test_exceptions_are_swallowed(self):
        # Path exists as a file, so mkdir / writes must fail.
        blocker = self.tmp / "not_a_dir"
        blocker.write_text("x", encoding="utf-8")
        try:
            ok = lux_feed.record_target(mint=SOL_CA, chain="solana", feed_dir=blocker)
            self.assertFalse(ok)
            ok2 = lux_feed.touch_scan(feed_dir=blocker)
            self.assertFalse(ok2)
        except Exception as e:  # pragma: no cover
            self.fail(f"lux_feed raised: {e!r}")

    def test_touch_scan_does_not_change_total_targets(self):
        lux_feed.record_target(
            mint=SOL_CA,
            chain="solana",
            discovered_at="2026-11-30T17:00:00Z",
            feed_dir=self.feed,
        )
        st1 = _status(self.feed)
        self.assertEqual(st1["total_targets"], 1)
        last = dict(st1["last_target"])
        ok = lux_feed.touch_scan(feed_dir=self.feed, at="2026-11-30T18:30:00Z")
        self.assertTrue(ok)
        st2 = _status(self.feed)
        self.assertEqual(st2["total_targets"], 1)
        self.assertEqual(st2["last_target"], last)
        self.assertEqual(st2["last_scan_at"], "2026-11-30T18:30:00Z")
        self.assertEqual(len(_lines(self.feed / "targets.jsonl")), 1)

    def test_touch_scan_creates_status_without_targets(self):
        ok = lux_feed.touch_scan(feed_dir=self.feed, at="2026-11-30T19:00:00Z")
        self.assertTrue(ok)
        st = _status(self.feed)
        self.assertEqual(st["last_scan_at"], "2026-11-30T19:00:00Z")
        self.assertEqual(st["total_targets"], 0)
        self.assertIsNone(st["last_target"])
        self.assertFalse((self.feed / "targets.jsonl").exists())

    def test_append_alert_hook_writes_feed_and_keeps_journal(self):
        with mock.patch.object(alert_journal, "JOURNAL_DIR", self.journal):
            with mock.patch.dict(os.environ, {"LUX_FEED_DIR": str(self.feed), "LUX_FEED_ENABLED": "1"}):
                alert_journal.append_alert(
                    track="热榜",
                    symbol="$DOG",
                    mint=SOL_CA,
                    mc=88_000,
                    liq=12_000,
                    reason="市值突破阈值",
                    tg_ok=True,
                    extra={"name": "Dog", "pair_address": "PairXYZ", "chain": "solana"},
                )
        # Original journal still written (both alerts.jsonl and day file).
        day_files = list(self.journal.glob("*.jsonl"))
        self.assertTrue((self.journal / "alerts.jsonl").exists())
        self.assertGreaterEqual(len(day_files), 2)
        jrows = _lines(self.journal / "alerts.jsonl")
        self.assertEqual(len(jrows), 1)
        self.assertEqual(jrows[0]["mint"], SOL_CA)
        self.assertEqual(jrows[0]["track"], "热榜")
        self.assertEqual(jrows[0]["symbol"], "DOG")
        self.assertTrue(jrows[0]["tg_ok"])
        # Lux feed also written once.
        rows = _lines(self.feed / "targets.jsonl")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["contract_address"], SOL_CA)
        self.assertEqual(rows[0]["chain"], "solana")
        self.assertEqual(rows[0]["symbol"], "DOG")
        self.assertEqual(rows[0]["name"], "Dog")
        self.assertEqual(rows[0]["market_cap_usd"], 88000)
        self.assertEqual(rows[0]["liquidity_usd"], 12000)
        self.assertEqual(rows[0]["pair_address"], "PairXYZ")
        self.assertEqual(rows[0]["reason"], "热榜：市值突破阈值")

    def test_append_alert_without_mint_still_writes_journal_not_targets(self):
        with mock.patch.object(alert_journal, "JOURNAL_DIR", self.journal):
            with mock.patch.dict(os.environ, {"LUX_FEED_DIR": str(self.feed)}):
                alert_journal.append_alert(track="X热", symbol="NOCA", reason="无CA", tg_ok=True)
        self.assertEqual(len(_lines(self.journal / "alerts.jsonl")), 1)
        self.assertFalse((self.feed / "targets.jsonl").exists())

    def test_append_alert_tg_ok_false_still_records(self):
        with mock.patch.object(alert_journal, "JOURNAL_DIR", self.journal):
            with mock.patch.dict(os.environ, {"LUX_FEED_DIR": str(self.feed)}):
                alert_journal.append_alert(
                    track="稳健", mint=SOL_CA, reason="发现", tg_ok=False, extra={"chain": "solana"}
                )
        self.assertEqual(_lines(self.journal / "alerts.jsonl")[0]["tg_ok"], False)
        self.assertEqual(len(_lines(self.feed / "targets.jsonl")), 1)

    def test_append_alert_survives_lux_feed_failure(self):
        with mock.patch.object(alert_journal, "JOURNAL_DIR", self.journal):
            with mock.patch.dict(os.environ, {"LUX_FEED_DIR": str(self.tmp / "not_a_dir")}):
                (self.tmp / "not_a_dir").write_text("blocked", encoding="utf-8")
                alert_journal.append_alert(track="激进", mint=SOL_CA, reason="ok", tg_ok=True)
        self.assertEqual(len(_lines(self.journal / "alerts.jsonl")), 1)

    def test_disabled_writes_nothing(self):
        self.assertFalse(
            lux_feed.record_target(mint=SOL_CA, chain="solana", feed_dir=self.feed, enabled=False)
        )
        self.assertFalse(lux_feed.touch_scan(feed_dir=self.feed, enabled=False))
        self.assertFalse(self.feed.exists() and any(self.feed.iterdir()))


if __name__ == "__main__":
    unittest.main()
