"""Quota/外呼优化测试（unittest，零网络）。运行：.venv/bin/python -m unittest discover -s tests -v"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "scripts"))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "")

import callmeter  # noqa: E402


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeResp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {"ok": True}
        self.content = json.dumps(self._body).encode()
        self.text = self.content.decode()

    def json(self):
        return self._body


def meter(cfg=None, clock=None, tmp=None):
    root = {"quota": cfg or {}}
    return callmeter.Meter(root, proc="test", clock=clock or Clock(), log_dir=Path(tmp or tempfile.mkdtemp()))


def parse_ok(r):
    if r.status_code >= 400:
        return r.status_code, False, None, len(r.content), f"HTTP {r.status_code}"
    return r.status_code, True, r.json(), len(r.content), ""


class TestTTLCache(unittest.TestCase):
    def test_hit_expiry_invalidate(self):
        clk = Clock()
        c = callmeter.TTLCache(10, clock=clk)
        c.set("a", {"x": 1}, 60)
        self.assertEqual(c.get("a"), {"x": 1})
        v = c.get("a"); v["x"] = 99                     # 返回副本，调用方改动不污染缓存
        self.assertEqual(c.get("a"), {"x": 1})
        clk.t += 61
        self.assertIs(c.get("a"), callmeter.MISS)       # 过期
        c.set("p:1", 1, 60); c.set("p:2", 2, 60); c.set("q", 3, 60)
        self.assertEqual(c.invalidate(prefix="p:"), 2)  # 前缀失效
        self.assertEqual(c.invalidate(key="q"), 1)
        self.assertEqual(len(c), 0)
        c.set("z", 1, 0)                                # ttl<=0 不缓存
        self.assertIs(c.get("z"), callmeter.MISS)

    def test_max_entries_bounded(self):
        clk = Clock()
        c = callmeter.TTLCache(8, clock=clk)
        for i in range(50):
            c.set(f"k{i}", i, 100 + i)
        self.assertLessEqual(len(c), 8)


class TestMeterCall(unittest.TestCase):
    def test_cache_hit_avoids_second_request(self):
        m = meter()
        n = {"c": 0}

        def do():
            n["c"] += 1
            return FakeResp(200, [{"chainId": "solana"}])
        url = "https://api.dexscreener.com/token-boosts/top/v1"
        a = m.call("GET", url, do, parse=parse_ok)
        b = m.call("GET", url, do, parse=parse_ok)
        self.assertEqual(a, b)
        self.assertEqual(n["c"], 1)
        self.assertEqual(m.r_hits.get("dexscreener"), 1)
        m.clock.t += 121                                # ds_lists TTL 120s
        m.call("GET", url, do, parse=parse_ok)
        self.assertEqual(n["c"], 2)

    def test_rugcheck_not_cached_across_rounds(self):
        m = meter()
        n = {"c": 0}

        def do():
            n["c"] += 1
            return FakeResp(200, {"mintAuthority": None})
        url = "https://api.rugcheck.xyz/v1/tokens/MINT/report"
        m.call("GET", url, do, parse=parse_ok)
        m.clock.t += 300                                # 下一轮（300s）→ 必须重新拉
        m.call("GET", url, do, parse=parse_ok)
        self.assertEqual(n["c"], 2)

    def test_failures_not_cached(self):
        m = meter()
        n = {"c": 0}

        def do():
            n["c"] += 1
            return FakeResp(500, {})
        url = "https://api.dexscreener.com/latest/dex/tokens/X"
        self.assertIsNone(m.call("GET", url, do, parse=parse_ok))
        self.assertIsNone(m.call("GET", url, do, parse=parse_ok))
        self.assertEqual(n["c"], 2)

    def test_round_cap_skips_nonessential_but_not_telegram(self):
        m = meter({"round_caps": {"geckoterminal": 2, "telegram": 0}})
        m.begin_round(1)
        n = {"c": 0}

        def do():
            n["c"] += 1
            return FakeResp(200, {"data": []})
        for i in range(5):
            m.call("GET", f"https://api.geckoterminal.com/api/v2/networks/solana/new_pools?page={i}", do, parse=parse_ok)
        self.assertEqual(n["c"], 2)
        self.assertEqual(m.r_skips.get("geckoterminal:round_cap"), 3)
        for _ in range(3):
            m.call("POST", "https://api.telegram.org/BOT_TOKEN/", do, parse=parse_ok, use_cache=False)
        self.assertEqual(n["c"], 5)                     # TG essential 不受预算限制
        self.assertTrue(any("额度护栏" in s for s in meter_notes(m)))  # 【扫完】会说明跳过了什么
        m.begin_round(2)                                # 新一轮重置
        self.assertEqual(meter_notes(m), [])
        m.call("GET", "https://api.geckoterminal.com/api/v2/networks/solana/new_pools?page=9", do, parse=parse_ok)
        self.assertEqual(n["c"], 6)

    def test_daily_cap(self):
        m = meter({"daily_caps": {"coingecko": 1}, "cache": {"ttl_s": {"cg_trending": 0}}})
        n = {"c": 0}

        def do():
            n["c"] += 1
            return FakeResp(200, {"coins": []})
        for _ in range(3):
            m.begin_round(1)
            m.call("GET", "https://api.coingecko.com/api/v3/search/trending", do, parse=parse_ok)
        self.assertEqual(n["c"], 1)

    def test_deadline_stops_nonessential(self):
        clk = Clock()
        m = meter(clock=clk)
        m.begin_round(1, deadline=clk.t + 10)
        n = {"c": 0}

        def do():
            n["c"] += 1
            return FakeResp(200, {"data": []})
        clk.t += 11
        self.assertIsNone(m.call("GET", "https://api.geckoterminal.com/api/v2/networks/solana/pools/P/trades", do,
                                 parse=parse_ok))
        self.assertEqual(n["c"], 0)
        m.call("POST", "https://api.telegram.org/BOT_TOKEN/", do, parse=parse_ok, use_cache=False)
        self.assertEqual(n["c"], 1)
        self.assertIn("geckoterminal:deadline", m.r_skips)

    def test_exception_is_recorded_not_raised(self):
        m = meter()

        def do():
            raise TimeoutError("read timed out")
        self.assertIsNone(m.call("GET", "https://api.rugcheck.xyz/v1/tokens/A/report", do, parse=parse_ok))
        self.assertEqual(m.r_fail.get("rugcheck"), 1)

    def test_usage_log_written_without_secrets(self):
        tmp = tempfile.mkdtemp()
        m = meter(tmp=tmp)
        m.call("POST", "https://api.telegram.org/BOT_TOKEN/", lambda: FakeResp(200, {"ok": True}),
               parse=parse_ok, use_cache=False)
        m.end_round()
        txt = "".join(p.read_text() for p in Path(tmp).glob("*.jsonl"))
        self.assertNotIn("SECRETTOKEN", txt)
        rec = json.loads([l for l in txt.splitlines() if '"service"' in l][0])
        for k in ("service", "endpoint", "task", "latency_ms", "status", "ok", "cache", "skipped", "reason",
                  "model", "tokens_in", "tokens_out", "cost_usd"):
            self.assertIn(k, rec)
        self.assertEqual(rec["task"], "notify")
        self.assertIsNone(rec["tokens_in"])

    def test_disabled_is_passthrough(self):
        m = meter({"enabled": False, "round_caps": {"dexscreener": 0}})
        n = {"c": 0}

        def do():
            n["c"] += 1
            return FakeResp(200, [])
        for _ in range(3):
            m.call("GET", "https://api.dexscreener.com/token-boosts/top/v1", do, parse=parse_ok)
        self.assertEqual(n["c"], 3)


def meter_notes(m):
    return m.guard_notes()


class TestCircuitBreaker(unittest.TestCase):
    def test_opens_after_n_failures_then_half_open(self):
        clk = Clock()
        m = meter({"breaker": {"fail_threshold": 3, "cooldown_s": 300}}, clock=clk)
        n = {"c": 0}

        def bad():
            n["c"] += 1
            return FakeResp(429, {})
        url = "https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?duration=5m"
        for _ in range(10):
            m.call("GET", url, bad, parse=parse_ok)
        self.assertEqual(n["c"], 3)                     # 第 3 次失败后熔断，剩余 7 次不再请求
        self.assertTrue(m.breaker.is_open("geckoterminal"))
        notes = m.guard_notes()
        self.assertTrue(any("熔断" in x for x in notes))
        self.assertFalse(any("熔断" in x for x in m.guard_notes()))  # 每次打开只报告一次
        clk.t += 301                                    # 冷却结束 → 放 1 次探测
        m.call("GET", url, bad, parse=parse_ok)
        self.assertEqual(n["c"], 4)
        self.assertTrue(m.breaker.is_open("geckoterminal"))  # 探测失败立即重新打开
        m.call("GET", url, bad, parse=parse_ok)
        self.assertEqual(n["c"], 4)
        clk.t += 301
        m.call("GET", url, lambda: FakeResp(200, {"data": []}), parse=parse_ok)
        self.assertFalse(m.breaker.is_open("geckoterminal"))
        self.assertEqual(m.breaker.fails["geckoterminal"], 0)

    def test_4xx_not_counted_as_service_failure(self):
        m = meter({"breaker": {"fail_threshold": 2}})
        for i in range(5):
            m.call("GET", f"https://api.rugcheck.xyz/v1/tokens/M{i}/report", lambda: FakeResp(404, {}), parse=parse_ok)
        self.assertFalse(m.breaker.is_open("rugcheck"))

    def test_telegram_exempt(self):
        m = meter({"breaker": {"fail_threshold": 1}})
        n = {"c": 0}

        def bad():
            n["c"] += 1
            return FakeResp(502, {})
        for _ in range(4):
            m.call("POST", "https://api.telegram.org/BOT_TOKEN/", bad, parse=parse_ok, use_cache=False)
        self.assertEqual(n["c"], 4)


class TestDsBatch(unittest.TestCase):
    def test_group_only_base_solana(self):
        pairs = [
            {"chainId": "solana", "baseToken": {"address": "A"}, "quoteToken": {"address": "SOL"}},
            {"chainId": "solana", "baseToken": {"address": "SOL"}, "quoteToken": {"address": "B"}},
            {"chainId": "ethereum", "baseToken": {"address": "C"}},
        ]
        g = callmeter.ds_group_batch(pairs, ["A", "B", "C"])
        self.assertEqual(list(g), ["A"])                 # B 只作 quote → 不预灌，回退单查

    def test_scanner_prefetch_seeds_and_falls_back(self):
        import scanner
        old = callmeter.METER
        callmeter.METER = meter()
        try:
            http = scanner.Http(timeout=1, sleep_s=0)
            calls = []

            def fake_get(url, timeout=None, **kw):
                calls.append(url)
                if "/tokens/v1/" in url:
                    return FakeResp(200, [{"chainId": "solana", "baseToken": {"address": "A" * 44, "symbol": "AAA"},
                                           "liquidity": {"usd": 5}, "marketCap": 100, "pairCreatedAt": 0}])
                return FakeResp(200, {"pairs": []})
            http.s.get = fake_get
            st = http.prefetch_ds_tokens(["A" * 44, "B" * 44])
            self.assertEqual(st, {"batches": 1, "seeded": 1, "fallback": 1})
            row = scanner.enrich_dexscreener(http, "A" * 44)
            self.assertEqual(row["symbol"], "AAA")
            self.assertEqual(len(calls), 1)               # A 命中预灌缓存，没有额外请求
            scanner.enrich_dexscreener(http, "B" * 44)
            self.assertEqual(len(calls), 2)               # B 回退单查
        finally:
            callmeter.METER = old

    def test_rpc_immutable_cache_only_when_safe(self):
        import scanner
        old = callmeter.METER
        callmeter.METER = meter()
        try:
            http = scanner.Http(timeout=1, sleep_s=0)
            n = {"c": 0}
            state = {"mint": None, "owner": scanner.SPL_TOKEN_PROGRAM, "ext": []}

            def fake_post(url, json=None, headers=None, timeout=None):
                n["c"] += 1
                return FakeResp(200, {"result": {"value": {"owner": state["owner"], "data": {"parsed": {"info": {
                    "mintAuthority": state["mint"], "freezeAuthority": None, "extensions": state["ext"]}}}}}})
            http.s.post = fake_post
            rpc = "https://api.mainnet-beta.solana.com"
            scanner.check_rpc_authorities(http, rpc, "M1")
            out = scanner.check_rpc_authorities(http, rpc, "M1")
            self.assertEqual(n["c"], 1)                   # 已放弃 + 经典 SPL → 缓存
            self.assertIsNone(out["mintAuthority"])
            state["mint"] = "SomeAuthority"
            scanner.check_rpc_authorities(http, rpc, "M2")
            scanner.check_rpc_authorities(http, rpc, "M2")
            self.assertEqual(n["c"], 3)                   # 权限未放弃 → 不缓存（每次重查）
            state["mint"] = None; state["owner"] = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
            state["ext"] = [{"extension": "metadataPointer"}, {"extension": "tokenMetadata"}]
            scanner.check_rpc_authorities(http, rpc, "M3")
            scanner.check_rpc_authorities(http, rpc, "M3")
            self.assertEqual(n["c"], 4)                   # Token-2022 仅元数据扩展（pump.fun 标配）→ 可缓存
            state["ext"] = [{"extension": "tokenMetadata"}, {"extension": "permanentDelegate"}]
            scanner.check_rpc_authorities(http, rpc, "M4")
            scanner.check_rpc_authorities(http, rpc, "M4")
            self.assertEqual(n["c"], 6)                   # 危险扩展 → 不缓存
            state["ext"] = [{"extension": "transferFeeConfig", "state": {"newerTransferFee": {"transferFeeBasisPoints": 0}}}]
            scanner.check_rpc_authorities(http, rpc, "M5")
            scanner.check_rpc_authorities(http, rpc, "M5")
            self.assertEqual(n["c"], 8)                   # 转账税配置（可改）→ 不缓存
        finally:
            callmeter.METER = old


class TestPrecheck(unittest.TestCase):
    def _journal(self, rows):
        d = Path(tempfile.mkdtemp())
        p = d / "alerts.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        return p

    def test_daily_and_evolve_thresholds(self):
        import precheck
        now = time.time()
        rows = [{"ts": now - 3600 * h} for h in (1, 2, 3, 30, 50)] + [{"ts_bj": "bad"}, {"x": 1}]
        p = self._journal(rows)
        self.assertEqual(precheck.check_daily(now, 3, p)["decision"], "RUN")
        self.assertEqual(precheck.check_daily(now, 4, p)["decision"], "SKIP")
        self.assertEqual(precheck.check_evolve(now, 5, p)["decision"], "RUN")
        self.assertEqual(precheck.check_evolve(now, 6, p)["decision"], "SKIP")
        self.assertEqual(precheck.check_daily(now, 1, Path("/nonexistent/x.jsonl"))["decision"], "SKIP")

    def test_xinbox(self):
        import precheck
        d = Path(tempfile.mkdtemp())
        cfg = d / "config.yaml"; cfg.write_text("x_heat:\n  enabled: true\n")
        hb = d / "hb"; inbox = d / "inbox"; inbox.mkdir()
        now = time.time()
        old_base = precheck.BASE
        try:
            precheck.BASE = d  # 避免误用真实 x_heat.pid（进程活着会放行陈旧心跳）
            self.assertEqual(precheck.check_xinbox(now, 3, hb, inbox, cfg, vps_check=lambda: None)["decision"], "SKIP")  # 无心跳且无进程
            hb.write_text("x")
            self.assertEqual(precheck.check_xinbox(now, 3, hb, inbox, cfg, vps_check=lambda: None)["decision"], "RUN")   # inbox 空
            f = inbox / "kol_fill.json"; f.write_text("[]")
            self.assertEqual(precheck.check_xinbox(now, 3, hb, inbox, cfg, vps_check=lambda: None)["decision"], "SKIP")  # 刚灌过
            os.utime(f, (now - 4 * 3600, now - 4 * 3600))
            self.assertEqual(precheck.check_xinbox(now, 3, hb, inbox, cfg, vps_check=lambda: None)["decision"], "RUN")
            cfg.write_text("x_heat:\n  enabled: false\n")
            self.assertEqual(precheck.check_xinbox(now, 3, hb, inbox, cfg, vps_check=lambda: None)["decision"], "SKIP")
        finally:
            precheck.BASE = old_base


class TestUsageReport(unittest.TestCase):
    def test_summarize(self):
        import usage_report
        calls = [
            {"proc": "scanner", "service": "geckoterminal", "endpoint": "gt_new", "ok": False, "status": 429,
             "latency_ms": 100, "cache": "off"},
            {"proc": "scanner", "service": "geckoterminal", "endpoint": "gt_new", "ok": True, "status": 200,
             "latency_ms": 100, "cache": "off", "bytes": 2048},
            {"proc": "scanner", "service": "dexscreener", "endpoint": "ds_lists", "ok": True, "cache": "hit"},
            {"proc": "scanner", "service": "dexscreener", "endpoint": "ds_lists", "ok": True, "status": 200,
             "cache": "miss", "latency_ms": 50},
            {"proc": "scanner", "service": "geckoterminal", "endpoint": "gt_trades", "ok": False,
             "skipped": "breaker"},
        ]
        rounds = [{"proc": "scanner", "calls_total": 3, "hits_total": 1, "elapsed_s": 10, "pushes": 1}]
        r = usage_report.summarize(calls, rounds)
        gt = [t for t in r["by_endpoint"] if t["endpoint"] == "gt_new"][0]
        self.assertEqual((gt["real"], gt["fail"], gt["429"]), (2, 1, 1))
        ds = [t for t in r["by_endpoint"] if t["endpoint"] == "ds_lists"][0]
        self.assertEqual(ds["hit_rate"], 0.5)
        tr = [t for t in r["by_endpoint"] if t["endpoint"] == "gt_trades"][0]
        self.assertEqual(tr["skip_detail"], {"breaker": 1})
        self.assertEqual(r["llm"]["calls"], 0)
        self.assertEqual(r["per_round"]["scanner"]["avg_calls"], 3.0)


class TestWatchdogStormCap(unittest.TestCase):
    def test_recent_restarts_helper(self):
        import subprocess
        script = (BASE / "watchdog.sh").read_text()
        start = script.index("recent_restarts() {")
        end = script.index("heartbeat_age() {")
        funcs = script[start:end]
        now = int(time.time())
        bash = funcs + f'\nL=$(recent_restarts "{now-4000} {now-100} {now-50}")\ncount_words "$L"\n'
        out = subprocess.run(["bash", "-c", bash], capture_output=True, text=True, timeout=10).stdout.strip()
        self.assertEqual(out, "2")                       # 只数最近 1 小时
        self.assertIn("MAX_RESTARTS_H", script)
        self.assertIn("STORM cap", script)
        self.assertIn("resume grace", script)


if __name__ == "__main__":
    unittest.main()


class TestEndpointCap(unittest.TestCase):
    def test_endpoint_level_cap(self):
        m = meter({"round_caps": {"ds_lists": 2, "dexscreener": 100}, "cache": {"enabled": False}})
        m.begin_round(1)
        n = {"c": 0}

        def do():
            n["c"] += 1
            return FakeResp(200, [])
        for _ in range(4):
            m.call("GET", "https://api.dexscreener.com/token-boosts/top/v1", do, parse=parse_ok)
        self.assertEqual(n["c"], 2)
        m.call("GET", "https://api.dexscreener.com/latest/dex/tokens/X", do, parse=parse_ok)
        self.assertEqual(n["c"], 3)                      # 其他 DS 端点不受 ds_lists 上限影响

    def test_config_caps_within_free_limits(self):
        import yaml
        caps = yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8"))["quota"]["round_caps"]
        self.assertLessEqual(caps["dexscreener"] * 2, 1500)
        self.assertLessEqual(caps["ds_lists"] * 2, 300)
        self.assertLessEqual(caps["geckoterminal"], 75)  # 2026-11-01: 25/min 令牌桶为主限；round_cap 放宽到 ≤75
        self.assertLessEqual(caps["rugcheck"] * 2, 900)
        self.assertLessEqual(caps["solana_rpc"], 1200)
