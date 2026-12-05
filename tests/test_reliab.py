"""2026-10-28 稳定性 + 收紧门槛测试（零网络）。"""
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
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "")

import callmeter  # noqa: E402
import reliab  # noqa: E402
import tighten  # noqa: E402


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeResp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body if body is not None else {"ok": True}
        self.content = json.dumps(self._body).encode()
        self.text = self.content.decode()
        self.headers = headers or {}

    def json(self):
        return self._body


def parse_ok(r):
    if r.status_code >= 400:
        return r.status_code, False, None, len(r.content), f"HTTP {r.status_code}"
    return r.status_code, True, r.json(), len(r.content), ""


GT = "https://api.geckoterminal.com/api/v2/networks/solana/pools/X/trades"


class TestRateLimiter(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.clk = Clock()

    def lim(self, **kw):
        return reliab.SharedRateLimiter("gt", kw.pop("per_min", 10), kw.pop("burst", 2), state_dir=self.tmp,
                                        clock=self.clk, sleep=self.clk.sleep, **kw)

    def test_bucket_rate(self):
        lim = self.lim()
        t0 = self.clk.t
        for _ in range(12):
            ok, why, _ = lim.acquire(max_wait_s=60)
            self.assertTrue(ok)
        # 2 burst + 10 more at 6s each ≈ 60s
        self.assertAlmostEqual(self.clk.t - t0, 60, delta=1.0)

    def test_shared_between_instances(self):
        a, b = self.lim(burst=1), self.lim(burst=1)  # 同一文件 = 两个进程
        self.assertTrue(a.acquire(0)[0])
        ok, why, _ = b.acquire(0)
        self.assertFalse(ok)
        self.assertEqual(why, "rate_wait")

    def test_429_retry_after_and_exponential(self):
        lim = self.lim()
        self.assertEqual(lim.on_result(429, 40), 40)        # Retry-After 优先
        ok, why, _ = lim.acquire(max_wait_s=20)
        self.assertFalse(ok)
        self.assertEqual(why, "cooldown")                   # 不立刻重试
        self.clk.t += 41
        self.assertTrue(lim.acquire(max_wait_s=20)[0])
        self.assertEqual(lim.on_result(429, None), 30)      # 第 2 次连续 429：15×2
        self.clk.t += 31
        self.assertTrue(lim.acquire(max_wait_s=20)[0])
        lim.on_result(200)
        self.assertEqual(lim.on_result(429, None), 15)      # 成功后计数清零

    def test_wait_respects_deadline(self):
        lim = self.lim(burst=1)
        lim.acquire(0)
        ok, why, waited = lim.acquire(max_wait_s=20, deadline=self.clk.t + 2)
        self.assertFalse(ok)
        self.assertEqual(waited, 0)

    def test_meter_integration(self):
        clk = self.clk
        m = callmeter.Meter({"quota": {"rate_limits": {"geckoterminal": {
            "per_min": 10, "burst": 1, "max_wait_s": 5, "state_dir": str(self.tmp)}}}},
            proc="t", clock=clk, log_dir=self.tmp)
        m.limiters["geckoterminal"].sleep = clk.sleep
        calls = []

        def do429():
            calls.append(1)
            return FakeResp(429, {"x": 1}, {"Retry-After": "60"})
        self.assertIsNone(m.call("GET", GT, do429, parse=parse_ok))
        self.assertEqual(len(calls), 1)
        # 冷却 60s > max_wait 5s → 直接跳过，不打请求
        self.assertIsNone(m.call("GET", GT + "?2", do429, parse=parse_ok))
        self.assertEqual(len(calls), 1)
        self.assertEqual(m.r_skips.get("geckoterminal:cooldown"), 1)
        # 非 GT 服务不受影响
        v = m.call("GET", "https://api.dexscreener.com/latest/dex/tokens/A", lambda: FakeResp(200, {"a": 1}),
                   parse=parse_ok)
        self.assertEqual(v, {"a": 1})


class FakeHttp:
    def __init__(self):
        self.resets = 0

    def reset_session(self):
        self.resets += 1


class TestTelegram(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.outbox = self.tmp / "tg_outbox.jsonl"
        self.sleeps = []

    def run_send(self, script, text="<b>hi</b>", **kw):
        sent = []

        def post(http, url, payload, timeout):
            sent.append(payload)
            r = script.pop(0)
            return r
        ok = reliab.send_telegram(FakeHttp(), "T", 1, text, sleep=self.sleeps.append, post=post,
                                  outbox=self.outbox, queue_meta={"proc": "scanner", "mint": "M"}, **kw)
        return ok, sent

    def test_429_uses_retry_after(self):
        ok, sent = self.run_send([(429, {"ok": False, "parameters": {"retry_after": 7}}, ""),
                                  (200, {"ok": True}, "")])
        self.assertTrue(ok)
        self.assertEqual(self.sleeps, [7.0])

    def test_parse_error_falls_back_to_plain(self):
        ok, sent = self.run_send([(400, {"ok": False, "description": "Bad Request: can't parse entities"}, ""),
                                  (200, {"ok": True}, "")], text="<b>a</b> &amp; <x")
        self.assertTrue(ok)
        self.assertNotIn("parse_mode", sent[1])
        self.assertEqual(sent[1]["text"], "a & <x")

    def test_network_fail_3x_then_queue(self):
        http = FakeHttp()
        script = [(None, None, "ReadTimeout")] * 3

        def post(h, url, payload, timeout):
            return script.pop(0)
        ok = reliab.send_telegram(http, "T", 1, "x", sleep=self.sleeps.append, post=post, outbox=self.outbox,
                                  queue_meta={"proc": "scanner", "mint": "M"})
        self.assertFalse(ok)
        self.assertEqual(http.resets, 3)              # 每次网络错误都重建连接
        self.assertEqual(self.sleeps, [2.0, 5.0])      # 3 次尝试、2 次退避
        rows = [json.loads(l) for l in self.outbox.read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["meta"]["mint"], "M")

    def test_split_4096(self):
        text = "\n".join(["<b>line</b> " + "x" * 90] * 100)  # ~10k chars
        parts = reliab.split_message(text)
        self.assertGreater(len(parts), 2)
        self.assertTrue(all(len(p) <= 4096 for p in parts))
        self.assertEqual("\n".join(parts), text)
        ok, sent = self.run_send([(200, {"ok": True}, "")] * len(parts), text=text)
        self.assertTrue(ok)
        self.assertEqual(len(sent), len(parts))

    def test_non_retryable_4xx(self):
        ok, sent = self.run_send([(400, {"ok": False, "description": "chat not found"}, "")])
        self.assertFalse(ok)
        self.assertEqual(len(sent), 1)
        self.assertFalse(self.outbox.exists())  # 不可重试的 4xx 不入队

    def test_flush_outbox(self):
        for i, (proc, mint) in enumerate([("scanner", "A"), ("scanner", "B"), ("x_heat", None)]):
            reliab.enqueue(1, f"msg{i}", {"proc": proc, "mint": mint}, path=self.outbox)
        sent, marked = [], []

        def send(http, token, chat_id, text, **kw):
            self.assertFalse(kw.get("queue_on_fail", True))  # 补发失败不二次入队
            sent.append(text)
            return "msg1" not in text
        res = reliab.flush_outbox(None, "T", proc="scanner", path=self.outbox, send=send,
                                  on_sent=lambda e: marked.append(e["meta"]["mint"]))
        self.assertEqual(res["sent"], 1)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(marked, ["A"])
        self.assertTrue(all(t.startswith("（补发") for t in sent))
        left = [json.loads(l) for l in self.outbox.read_text().splitlines()]
        self.assertEqual(sorted((r["meta"]["proc"], r["text"]) for r in left),
                         [("scanner", "msg1"), ("x_heat", "msg2")])
        # 已推过的 CA 不再补发
        res2 = reliab.flush_outbox(None, "T", proc="scanner", path=self.outbox, send=send,
                                   skip_if=lambda e: True)
        self.assertEqual(res2["skipped"], 1)


CFG_NC = {"name_collision": {"enabled": True, "majors": ["TON", "BTC"], "major_names": ["Toncoin"],
                             "brand_substr": ["raydium", "binance"], "brand_words": ["pump"]}}


class TestNameCollision(unittest.TestCase):
    def test_cases(self):
        nc = reliab.name_collision
        self.assertTrue(nc("TON", "whatever", CFG_NC))
        self.assertTrue(nc("$ton", "x", CFG_NC))
        self.assertTrue(nc("XYZ", "Toncoin", CFG_NC))
        self.assertTrue(nc("RAYPAD", "RAYDIUM LAUNCHPAD", CFG_NC))
        self.assertTrue(nc("BNBDOG", "Binance Dog", CFG_NC))
        self.assertTrue(nc("PIT", "Pump It", CFG_NC))
        self.assertFalse(nc("PUMPKIN", "Pumpkin", CFG_NC))
        self.assertFalse(nc("TONY", "Tony the cat", CFG_NC))
        self.assertFalse(nc("TON", "x", {"name_collision": {"enabled": False, "majors": ["TON"]}}))

    def test_shared_list_from_config(self):
        import yaml
        cfg = yaml.safe_load((BASE / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(cfg["x_heat"]["no_ca_cashtag_ignore"], cfg["name_collision"]["majors"])
        self.assertTrue(reliab.name_collision("TON", "TON", cfg))
        self.assertEqual(cfg["susie_webhook_url"], "")
        sports = ["NBA", "NFL", "UFC", "FIFA", "MLB", "NHL"]
        majors = cfg["name_collision"]["majors"]
        for t in sports:
            self.assertIn(t, majors)
            self.assertTrue(reliab.name_collision(t, t, cfg), t)
            self.assertTrue(reliab.name_collision(t.lower(), f"${t}", cfg), t)
        # 与 AMD/TSLA 同口径：完全匹配才拦，前后缀不拦
        self.assertTrue(reliab.name_collision("AMD", "AMD", cfg))
        self.assertTrue(reliab.name_collision("TSLA", "Tesla", cfg) or reliab.name_collision("TSLA", "TSLA", cfg))
        self.assertFalse(reliab.name_collision("NBAPEPE", "NBAPEPE", cfg))
        self.assertFalse(reliab.name_collision("FNBA", "FNBA", cfg))


def holders(pcts):
    return [{"pct": p} for p in pcts]


CFG_T = {"tighten": {
    "enabled": True,
    "chips": {"tracks": ["激进", "稳健", "双轨", "二段", "热榜", "爆火名", "X热"], "single_max_pct": 5, "top10_max_pct": 25,
              "reject_missing": True},
    "bundle": {"tracks": ["激进", "稳健", "双轨", "二段", "热榜", "爆火名", "X热"], "rank_from": 6, "rank_to": 20,
               "max_min_ratio": 1.8, "min_holders": 10},
    "hotlist": {"mc_min": 150000, "liq_min": 30000, "liq_mc_min": 0.10, "vol_liq_max": 15, "vol_liq_block": True},
    "viral": {"age_min_minutes": 30, "holders_min": 800},
}}
GOOD_H = holders([4, 3, 2.5, 2, 1.8, 1.6, 1.4, 1.2, 1.0, 0.9, 0.8, 0.7, 0.6, 0.5, 0.45, 0.4, 0.35, 0.3, 0.25, 0.2])


class TestTighten(unittest.TestCase):
    def test_chips(self):
        r = {"hg_holders": holders([5.5, 1, 1])}
        self.assertEqual(tighten.chips(r, CFG_T, "爆火名")[0][0], "chips")
        r = {"hg_holders": holders([4.9] * 6)}  # top10 29.4%
        self.assertTrue(tighten.chips(r, CFG_T, "热榜"))
        self.assertEqual(tighten.chips({"hg_holders": GOOD_H}, CFG_T, "爆火名"), [])
        self.assertTrue(tighten.chips({"hg_holders": holders([9])}, CFG_T, "稳健"))  # 2026-11-01 稳健也拦
        self.assertTrue(tighten.chips({"hg_holders": None}, CFG_T, "爆火名"))  # 缺数据不推

    def test_bundle_raypad(self):
        # RAYPAD 型：第 6–20 名 1.03–1.73%（max/min 1.68）→ 捆绑
        seg = [1.73 - i * 0.05 for i in range(15)]
        r = {"hg_holders": holders([3, 2.5, 2.2, 2, 1.9] + seg)}
        f = tighten.bundle(r, CFG_T, "热榜")
        self.assertEqual(f[0][0], "bundle")
        self.assertEqual(tighten.bundle({"hg_holders": GOOD_H}, CFG_T, "热榜"), [])
        self.assertEqual(tighten.bundle({"hg_holders": holders([2] * 12)}, CFG_T, "热榜"), [])  # 样本 7 <10 不判

    def test_hotlist(self):
        ok = {"mc": 200000, "liq": 40000, "vol_1h": 100000}
        self.assertEqual(tighten.hotlist(ok, CFG_T), [])
        rules = {r for r, _ in tighten.hotlist({"mc": 100000, "liq": 8000, "vol_1h": 200000}, CFG_T)}
        self.assertEqual(rules, {"hot_mc", "hot_liq", "hot_liq_mc", "hot_vol_liq"})

    def test_viral(self):
        self.assertEqual(tighten.viral({"age_h": 1, "holders": 900}, CFG_T), [])
        rules = {r for r, _ in tighten.viral({"age_h": 0.2, "holders": None}, CFG_T)}
        self.assertEqual(rules, {"viral_age", "viral_holders"})

    def test_disabled_is_noop(self):
        off = {"tighten": dict(CFG_T["tighten"], enabled=False)}
        bad = {"mc": 1, "liq": 1, "vol_1h": 999, "age_h": 0, "holders": 1, "hg_holders": holders([50])}
        for tr in ("激进", "热榜", "爆火名"):
            self.assertEqual(tighten.for_track(bad, off, tr), [])
        one_off = {"tighten": dict(CFG_T["tighten"], chips={"enabled": False})}
        self.assertEqual(tighten.chips(bad, one_off, "爆火名"), [])

    def test_steady_and_second_get_chips(self):
        # 2026-11-01：稳健/二段也跑筹码预挡
        bad = {"hg_holders": holders([50] + [1] * 19)}
        self.assertTrue(tighten.for_track(bad, CFG_T, "稳健"))
        self.assertTrue(tighten.for_track(bad, CFG_T, "二段"))
        good = {"hg_holders": GOOD_H, "mc": 200000, "liq": 40000, "vol_1h": 50000}
        # 稳健/二段不跑 hotlist/viral 子规则
        self.assertEqual([r for r, _ in tighten.for_track(good, CFG_T, "稳健")], [])

    def test_count(self):
        st = {}
        tighten.count(st, [("chips", "a"), ("bundle", "b")])
        tighten.count(st, [("chips", "a")])
        self.assertEqual(st["tighten"], {"chips": 2, "bundle": 1})


class TestXheatNoCa(unittest.TestCase):
    def setUp(self):
        import x_heat
        self.x = x_heat
        self.cfg = {"tighten": {"enabled": True, "xheat_no_ca": {"mode": "accounts", "window_h": 2,
                                                                  "min_accounts": 3, "require_non_kol": True}}}

    def sig(self, h, src="inbox", age_h=0.5, tag="ABC"):
        return {"source": src, "handles": [h], "cashtags": [tag], "ts": time.time() - age_h * 3600}

    def test_accounts(self):
        sigs = [self.sig("a"), self.sig("b", "kol_inbox"), self.sig("c")]
        self.assertTrue(self.x.no_ca_ok(sigs[0], sigs, self.cfg)[0])
        self.assertFalse(self.x.no_ca_ok(sigs[0], sigs[:2], self.cfg)[0])           # 只有 2 个
        old = [self.sig("a"), self.sig("b"), self.sig("c", age_h=3)]
        self.assertFalse(self.x.no_ca_ok(old[0], old, self.cfg)[0])                 # 第 3 个超出 2h
        kol = [self.sig(h, "kol_inbox") for h in "xyz"]
        ok, why = self.x.no_ca_ok(kol[0], kol, self.cfg)
        self.assertFalse(ok)
        self.assertIn("KOL", why)
        dup = [self.sig("a"), self.sig("a"), self.sig("a")]
        self.assertFalse(self.x.no_ca_ok(dup[0], dup, self.cfg)[0])                 # 同一账号不重复计

    def test_block_mode(self):
        c = {"tighten": {"enabled": True, "xheat_no_ca": {"mode": "block"}}}
        self.assertFalse(self.x.no_ca_ok({"cashtags": ["A"]}, [], c)[0])


class TestCarryAndSuspend(unittest.TestCase):
    def test_carry_roundtrip(self):
        import scanner
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(scanner, "CARRY_PATH", Path(d) / "c.json"):
                scanner.save_carry(["A", "B", "A"])
                self.assertEqual(scanner.load_carry(), ["A", "B"])
                self.assertEqual(scanner.load_carry(max_age_s=-1), [])

    def test_summary_lines(self):
        import scanner
        st = {"collected": 1, "evaluated": 1, "tracks": {}, "suspend_gap_s": 3600, "round_timed_out": True,
              "carried_out": 7, "name_collision_skip": 2, "name_collision_syms": ["TON", "TON"],
              "tighten": {"chips": 3, "viral_holders": 1}, "tg_outbox": {"sent": 1, "left": 0}}
        txt = scanner.build_round_summary(5, st, 0)
        self.assertIn("休眠约 60 分钟", txt)
        self.assertIn("7 个候选顺延", txt)
        self.assertIn("撞名跳过 2 个（$TON）", txt)
        self.assertIn("筹码预挡3", txt)
        self.assertIn("TG 补发 1 条", txt)


class TestSessionReset(unittest.TestCase):
    def test_idle_reset(self):
        import scanner
        h = scanner.Http(5, 0)
        s0 = h.s
        h._last_req = time.time() - 1000
        h._pre()
        self.assertIsNot(h.s, s0)
        s1 = h.s
        h._pre()
        self.assertIs(h.s, s1)


if __name__ == "__main__":
    unittest.main()
