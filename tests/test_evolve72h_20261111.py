"""2026-11-11 72h 补跑落地：爆火名 peers 2→3 试行 + 热榜 journal 附加字段。零网络。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "")

import yaml  # noqa: E402
import scanner as S  # noqa: E402
import evolve72h  # noqa: E402


VIRAL_OK = {
    "symbol": "ZZTESTCOIN",
    "name": "ZZTESTCOIN",
    "mc": 400000,
    "liq": 50000,
    "vol_1h": 120000,
    "age_h": 2.0,
    "pair_url": "https://dexscreener.com/solana/mint",
    "platform": "pump",
    "dexId": "pumpfun",
}


def _cfg(tmp_nm: Path) -> dict:
    return {
        "telegram": {"chat_id": 1},
        "viral": {
            "enabled": True,
            "mc_min": 350000,
            "mc_max": 80000000,
            "age_hours_max": 168,
            "vol_1h_min": 100000,
            "liq_min": 40000,
            "min_same_symbol_peers": 3,
            "single_peer_mc_min": 2000000,
            "peer_window_hours": 6,
            "max_pushes_per_round": 2,
        },
        "hardgate": {
            "enabled": True,
            "liq_mc": {"enabled": True, "min_ratio": 0.1},
            "vol_liq": {"enabled": True, "max_ratio": 15, "mode": "veto"},
            "concentration": {"enabled": False},
            "insiders": {"enabled": False},
            "uniform": {"enabled": False},
        },
        "near_miss": {"enabled": True, "state_file": str(tmp_nm)},
        "generic_symbols": ["BTC", "ETH", "SOL"],
        "name_collision": {"enabled": False},
    }


def _sightings(n_peers: int, now: float, **row_over) -> dict:
    base = dict(VIRAL_OK)
    base.update(row_over)
    bucket = {}
    for i in range(n_peers):
        mint = f"Mint{i:02d}{'x' * 30}pump"
        info = {k: base[k] for k in base}
        info["ts"] = now - 60
        info["symbol"] = base["symbol"]
        bucket[mint] = info
    return {base["symbol"].lower(): bucket}


class TestViralPeersTrial(unittest.TestCase):
    def test_config_trial_is_3(self):
        cfg = yaml.safe_load((BASE / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(cfg["viral"]["min_same_symbol_peers"], 3)

    def test_peers2_blocked_logs_near_miss_once(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            nm = Path(td) / "near_miss.jsonl"
            cfg = _cfg(nm)
            sightings = _sightings(2, now)
            with mock.patch.object(S, "now_ts", return_value=now), \
                 mock.patch.object(S, "save_viral_sightings"), \
                 mock.patch.object(S, "save_seen"), \
                 mock.patch.object(S, "save_symbol_cooldown"), \
                 mock.patch.object(evolve72h, "NEAR_MISS_LOG", nm), \
                 mock.patch.object(S, "send_telegram", return_value=True):
                n = S.evaluate_and_push_viral(
                    cfg, http=None, seen={}, token="x", sightings=sightings,
                    dry_run=False, stats={}, sym_cd={"by_symbol": {}, "recent_mints": {}},
                )
                self.assertEqual(n, 0)
                lines = nm.read_text(encoding="utf-8").splitlines() if nm.exists() else []
                rows = [json.loads(x) for x in lines]
                peers2 = [r for r in rows if r.get("gate") == "min_same_symbol_peers"]
                mints = {r["mint"] for r in peers2}
                self.assertEqual(len(peers2), 2, peers2)
                self.assertEqual(len(mints), 2)
                self.assertTrue(all(r["track"] == "爆火名" and r["value"] == 2 and r["threshold"] == 3 for r in peers2))
                self.assertTrue(all("peers=2" in r["detail"] for r in peers2))
                # 同窗再跑，同一 mint 不重复记
                n2 = S.evaluate_and_push_viral(
                    cfg, http=None, seen={}, token="x", sightings=sightings,
                    dry_run=False, stats={}, sym_cd={"by_symbol": {}, "recent_mints": {}},
                )
                self.assertEqual(n2, 0)
                lines2 = nm.read_text(encoding="utf-8").splitlines()
                rows2 = [json.loads(x) for x in lines2]
                self.assertEqual(len([r for r in rows2 if r.get("gate") == "min_same_symbol_peers"]), 2)

    def test_peers3_still_pushes_dry_run(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            nm = Path(td) / "near_miss.jsonl"
            cfg = _cfg(nm)
            sightings = _sightings(3, now)
            with mock.patch.object(S, "now_ts", return_value=now), \
                 mock.patch.object(S, "save_viral_sightings"), \
                 mock.patch.object(S, "save_seen"), \
                 mock.patch.object(S, "save_symbol_cooldown"), \
                 mock.patch.object(S, "rugcheck_report", return_value=None), \
                 mock.patch("tighten.for_track", return_value=[]), \
                 mock.patch.object(evolve72h, "NEAR_MISS_LOG", nm):
                n = S.evaluate_and_push_viral(
                    cfg, http=None, seen={}, token="x", sightings=sightings,
                    dry_run=True, stats={}, sym_cd={"by_symbol": {}, "recent_mints": {}},
                )
            self.assertEqual(n, 1)
            self.assertFalse(nm.exists())

    def test_peers2_high_mc_still_allowed(self):
        """single_peer_mc_min 通道保留：peers=2 但 MC≥$2M 仍可推，不记 near_miss。"""
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            nm = Path(td) / "near_miss.jsonl"
            cfg = _cfg(nm)
            sightings = _sightings(2, now, mc=2_500_000, liq=300000, vol_1h=400000)
            with mock.patch.object(S, "now_ts", return_value=now), \
                 mock.patch.object(S, "save_viral_sightings"), \
                 mock.patch.object(S, "save_seen"), \
                 mock.patch.object(S, "save_symbol_cooldown"), \
                 mock.patch.object(S, "rugcheck_report", return_value=None), \
                 mock.patch("tighten.for_track", return_value=[]), \
                 mock.patch.object(evolve72h, "NEAR_MISS_LOG", nm):
                n = S.evaluate_and_push_viral(
                    cfg, http=None, seen={}, token="x", sightings=sightings,
                    dry_run=True, stats={}, sym_cd={"by_symbol": {}, "recent_mints": {}},
                )
            self.assertEqual(n, 1)
            self.assertFalse(nm.exists())


class TestHotlistJournalFields(unittest.TestCase):
    def test_liq_mc_and_vol_ratio(self):
        extra = S.hotlist_journal_fields({
            "mc": 400000, "liq": 80000, "vol_1h": 20000, "vol_24h": 240000,
        })
        self.assertEqual(extra["liq_mc"], 0.2)
        self.assertEqual(extra["vol1h_vs_24h_avg"], 2.0)
        self.assertNotIn("ath_drawdown_pct", extra)

    def test_skip_when_missing(self):
        self.assertEqual(S.hotlist_journal_fields({}), {})
        self.assertEqual(S.hotlist_journal_fields({"mc": 0, "liq": 10, "vol_1h": 1, "vol_24h": 0}), {})

    def test_ath_only_if_present(self):
        extra = S.hotlist_journal_fields({"mc": 100, "liq": 20, "ath_drawdown_pct": 55})
        self.assertEqual(extra["ath_drawdown_pct"], 55)
        self.assertEqual(extra["liq_mc"], 0.2)


if __name__ == "__main__":
    unittest.main()
