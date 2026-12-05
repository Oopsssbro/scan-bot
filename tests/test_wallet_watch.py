"""wallet_watch: whitelist / buy detection / majors / dedupe / threshold / cursor init — mocked RPC, no network."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import wallet_watch as ww  # noqa: E402

W1 = "8deJ9xeUvXSJwicYptA9mHsU2rN2pDx37KWzkDkEXhU6"
W2 = "8MaVa9kdt3NW4Q5HyNAm1X5LbR8PQRVDc1W8NMVK88D5"
MEME = "DNwtHLeLk6m8hb5LUnMy5gfr7gu667s5fvNxunWYpump"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
EVM_W = "0x1111111111111111111111111111111111111111"
EVM_TOKEN = "0xcccccccccccccccccccccccccccccccccccccccc"
BASE_WETH = "0x4200000000000000000000000000000000000006"


def tb(owner, mint, amt, idx=1):
    return {"accountIndex": idx, "owner": owner, "mint": mint,
            "uiTokenAmount": {"uiAmountString": str(amt), "decimals": 6, "amount": str(int(amt * 1e6))}}


def sol_tx(wallet, *, pre_lamports, post_lamports, pre_tok, post_tok, err=None, block_time=1_700_000_000):
    return {"blockTime": block_time,
            "transaction": {"message": {"accountKeys": [{"pubkey": wallet, "signer": True}, {"pubkey": "Other"}]}},
            "meta": {"err": err, "preBalances": [pre_lamports, 0], "postBalances": [post_lamports, 0],
                     "preTokenBalances": pre_tok, "postTokenBalances": post_tok}}


class FakeRpc:
    """Scripted JSON-RPC: handler(method, params) -> result."""

    def __init__(self, handler):
        self.handler = handler
        self.log = []
        self.n429 = 0

    def call(self, url, method, params):
        self.log.append((method, params))
        return self.handler(method, params)

    def rate(self, window_s=600):
        return len(self.log)


class FakeDex:
    calls = 0

    def token(self, chain, ca):
        return {"symbol": "MEME", "name": "Meme Coin", "price": 0.001, "mc": 120000, "liq": 30000}

    def native_price(self, chain):
        return 200.0 if chain == "solana" else 3000.0

    def peers(self, chain, symbol, ca, limit=3):
        return [{"ca": "PeerMint1111111111111111111111111111111111", "liq": 500}]


def mk_cfg(tmp, **over):
    c = {"enabled": True, "whitelist_path": str(tmp / "wl.json"), "seen_path": str(tmp / "st.json"),
         "stats_path": str(tmp / "stats.json")}
    c.update(over)
    return {"wallet_watch": c, "solana_rpc": "http://fake"}


class TestChainAndWhitelist(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(ww.normalize_chain("SOL"), "solana")
        self.assertEqual(ww.normalize_chain("robinhood"), "rh")
        self.assertEqual(ww.normalize_chain("Base"), "base")
        for bad in ("eth", "ethereum", "", None, "bsc"):
            self.assertIsNone(ww.normalize_chain(bad))

    def test_load_v1_and_reject(self):
        tmp = Path(tempfile.mkdtemp())
        p = tmp / "wl.json"
        p.write_text(json.dumps([
            {"address": W1, "chain": "solana", "label": "Cooker", "winrate": 81.43, "trades": 851, "notes": "30d, OrbitX"},
            {"address": W2, "chain": "solana", "label": "Daumen", "winrate": 64.24, "trades": 2033},
            {"address": EVM_W.upper().replace("0X", "0x"), "chain": "rh", "label": "R"},
            {"address": EVM_W, "chain": "eth"},
            {"address": "0xbad", "chain": "base"},
            {"address": W1, "chain": "solana", "label": "dup"},
        ]), encoding="utf-8")
        rows = ww.load_whitelist(p)
        self.assertEqual([r["label"] for r in rows], ["Cooker", "Daumen", "R"])
        self.assertEqual(rows[2]["address"], EVM_W)  # lowercased
        self.assertEqual(rows[0]["winrate"], 81.43)
        self.assertEqual(ww.load_whitelist(tmp / "missing.json"), [])

    def test_winrate_format(self):
        self.assertEqual(ww.fmt_winrate(81.43), "81%")
        self.assertEqual(ww.fmt_winrate(0.55), "55%")


class TestSolanaParse(unittest.TestCase):
    majors = ww.majors_for({}, "solana")

    def test_buy_with_sol(self):
        tx = sol_tx(W1, pre_lamports=5 * 10**9, post_lamports=3 * 10**9,
                    pre_tok=[], post_tok=[tb(W1, MEME, 1_000_000)])
        b = ww.parse_solana_buys(tx, W1, self.majors)
        self.assertEqual(len(b), 1)
        self.assertEqual(b[0]["ca"], MEME)
        self.assertAlmostEqual(b[0]["sol_spent"], 2.0)
        self.assertEqual(b[0]["spend_sym"], "SOL")

    def test_buy_with_usdc(self):
        tx = sol_tx(W1, pre_lamports=10**9, post_lamports=10**9 - 5000,
                    pre_tok=[tb(W1, USDC, 500, 2)], post_tok=[tb(W1, USDC, 300, 2), tb(W1, MEME, 10)])
        b = ww.parse_solana_buys(tx, W1, self.majors)
        self.assertEqual(len(b), 1)
        self.assertAlmostEqual(b[0]["stable_spent"], 200.0)
        self.assertEqual(b[0]["spend_sym"], "USDC")

    def test_sell_not_buy(self):
        tx = sol_tx(W1, pre_lamports=10**9, post_lamports=3 * 10**9,
                    pre_tok=[tb(W1, MEME, 100)], post_tok=[tb(W1, MEME, 0)])
        self.assertEqual(ww.parse_solana_buys(tx, W1, self.majors), [])

    def test_airdrop_without_spend_ignored(self):
        tx = sol_tx(W1, pre_lamports=10**9, post_lamports=10**9 - 5000,
                    pre_tok=[], post_tok=[tb(W1, MEME, 100)])
        self.assertEqual(ww.parse_solana_buys(tx, W1, self.majors), [])

    def test_majors_excluded(self):
        # buying USDC with SOL is not a meme buy
        tx = sol_tx(W1, pre_lamports=5 * 10**9, post_lamports=4 * 10**9,
                    pre_tok=[], post_tok=[tb(W1, USDC, 200)])
        self.assertEqual(ww.parse_solana_buys(tx, W1, self.majors), [])

    def test_failed_tx_ignored(self):
        tx = sol_tx(W1, pre_lamports=5 * 10**9, post_lamports=3 * 10**9,
                    pre_tok=[], post_tok=[tb(W1, MEME, 1)], err={"InstructionError": [0, "x"]})
        self.assertEqual(ww.parse_solana_buys(tx, W1, self.majors), [])

    def test_other_owner_ignored(self):
        tx = sol_tx(W1, pre_lamports=5 * 10**9, post_lamports=3 * 10**9,
                    pre_tok=[], post_tok=[tb("SomeoneElse", MEME, 1)])
        self.assertEqual(ww.parse_solana_buys(tx, W1, self.majors), [])


class TestSolanaPollCursor(unittest.TestCase):
    def test_first_run_sets_cursor_no_history(self):
        st = ww.load_state(Path("/nonexistent"))
        rpc = FakeRpc(lambda m, p: [{"signature": "SIG_LATEST", "err": None}] if m == "getSignaturesForAddress" else None)
        stats = {}
        out = ww.solana_poll_wallet(rpc, "u", {"address": W1, "label": "C"}, st, {}, set(), stats)
        self.assertEqual(out, [])
        self.assertEqual(st["sol_cursor"][W1], "SIG_LATEST")
        self.assertEqual([m for m, _ in rpc.log], ["getSignaturesForAddress"])
        self.assertEqual(rpc.log[0][1][1]["limit"], 1)

    def test_new_sigs_fetched_with_until(self):
        st = {"sol_cursor": {W1: "OLD"}, "alerts": {}, "buys": {}, "evm_block": {}}
        tx = sol_tx(W1, pre_lamports=5 * 10**9, post_lamports=4 * 10**9, pre_tok=[], post_tok=[tb(W1, MEME, 5)])

        def h(m, p):
            if m == "getSignaturesForAddress":
                self.assertEqual(p[1]["until"], "OLD")
                return [{"signature": "S2", "err": None}, {"signature": "S1", "err": {"x": 1}}]
            if m == "getTransaction":
                self.assertEqual(p[1]["encoding"], "jsonParsed")
                self.assertGreaterEqual(p[1]["maxSupportedTransactionVersion"], 1)
                return tx
        rpc = FakeRpc(h)
        out = ww.solana_poll_wallet(rpc, "u", {"address": W1}, st, {}, ww.majors_for({}, "solana"), {})
        self.assertEqual(st["sol_cursor"][W1], "S2")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["tx"], "S2")
        self.assertEqual(sum(1 for m, _ in rpc.log if m == "getTransaction"), 1)  # failed sig skipped


class TestEvm(unittest.TestCase):
    def transfer_log(self, token, frm, to, raw, tx="0xtx1", block=101):
        return {"address": token, "topics": [ww.TRANSFER_TOPIC, ww.pad_topic(frm), ww.pad_topic(to)],
                "data": hex(raw), "transactionHash": tx, "blockNumber": hex(block)}

    def test_cursor_init_then_buy(self):
        st = ww.load_state(Path("/nonexistent"))
        latest = {"n": 100}

        def h(m, p):
            if m == "eth_blockNumber":
                return hex(latest["n"])
            if m == "eth_getLogs":
                self.assertEqual(p[0]["topics"][2], [ww.pad_topic(EVM_W)])
                return [self.transfer_log(EVM_TOKEN, "0xpool000000000000000000000000000000000000", EVM_W, 5 * 10**18),
                        self.transfer_log(BASE_WETH, "0xpool000000000000000000000000000000000000", EVM_W, 10**18, tx="0xtx2")]
            if m == "eth_getTransactionByHash":
                return {"from": EVM_W, "value": hex(10**17)}
            if m == "eth_getTransactionReceipt":
                return {"status": "0x1", "logs": []}
            if m == "eth_call":
                return hex(18)
        rpc = FakeRpc(h)
        wallets = [{"address": EVM_W, "chain": "base", "label": "B"}]
        majors = ww.majors_for({}, "base")
        self.assertEqual(ww.evm_poll_chain(rpc, "u", "base", wallets, st, {}, majors, {}), [])
        self.assertEqual(st["evm_block"]["base"], 100)
        latest["n"] = 110
        out = ww.evm_poll_chain(rpc, "u", "base", wallets, st, {}, majors, {})
        self.assertEqual(len(out), 1)  # WETH excluded as major
        addr, b = out[0]
        self.assertEqual(b["ca"], EVM_TOKEN)
        self.assertAlmostEqual(b["amount"], 5.0)
        self.assertAlmostEqual(b["eth_spent"], 0.1)
        self.assertEqual(st["evm_block"]["base"], 110)

    def test_airdrop_from_other_ignored(self):
        st = {"evm_block": {"rh": 100}, "alerts": {}, "buys": {}, "sol_cursor": {}}

        def h(m, p):
            if m == "eth_blockNumber":
                return hex(105)
            if m == "eth_getLogs":
                return [self.transfer_log(EVM_TOKEN, "0xspam00000000000000000000000000000000000", EVM_W, 1)]
            if m == "eth_getTransactionByHash":
                return {"from": "0xspam00000000000000000000000000000000000", "value": "0x0"}
            raise AssertionError(m)
        out = ww.evm_poll_chain(FakeRpc(h), "u", "rh", [{"address": EVM_W, "chain": "rh"}], st, {},
                                ww.majors_for({}, "rh"), {})
        self.assertEqual(out, [])

    def test_no_wallets_zero_calls(self):
        rpc = FakeRpc(lambda m, p: (_ for _ in ()).throw(AssertionError("no call expected")))
        self.assertEqual(ww.evm_poll_chain(rpc, "u", "base", [], {}, {}, set(), {}), [])
        self.assertEqual(rpc.log, [])


class TestDedupeAndThreshold(unittest.TestCase):
    def test_required_buyers(self):
        c = ww.cfg_of({})
        self.assertEqual(ww.required_buyers(2, c), 1)
        self.assertEqual(ww.required_buyers(4, c), 1)
        self.assertEqual(ww.required_buyers(5, c), 2)

    def test_dedupe_window(self):
        st = {"alerts": {}}
        ww.mark_alerted(st, "base", EVM_TOKEN.upper().replace("0X", "0x"), now=1000)
        self.assertTrue(ww.already_alerted(st, "base", EVM_TOKEN, now=1500, dedupe_hours=1))
        self.assertFalse(ww.already_alerted(st, "rh", EVM_TOKEN, now=1500, dedupe_hours=1))  # chain distinct
        self.assertFalse(ww.already_alerted(st, "base", EVM_TOKEN, now=1000 + 3601, dedupe_hours=1))

    def _watcher(self, n_wallets):
        tmp = Path(tempfile.mkdtemp())
        wl = [{"address": f"Wallet{i:02d}" + "1" * 34, "chain": "solana", "label": f"W{i}"} for i in range(n_wallets)]
        (tmp / "wl.json").write_text(json.dumps(wl), encoding="utf-8")
        sent = []
        clock = {"t": 1_700_000_000.0}
        w = ww.Watcher(mk_cfg(tmp), rpc=FakeRpc(lambda m, p: None), dex=FakeDex(),
                       send=lambda text, ca: sent.append((text, ca)) or True, clock=lambda: clock["t"])
        return w, sent, clock

    def test_single_wallet_pushes_when_small_list(self):
        w, sent, _ = self._watcher(2)
        buy = {"ca": MEME, "amount": 1e6, "sol_spent": 2.0, "tx": "S", "ts": 1_700_000_000}
        self.assertTrue(w.handle("solana", w.wallets[0], buy))
        self.assertEqual(len(sent), 1)
        text, ca = sent[0]
        self.assertEqual(ca, MEME)
        self.assertIn("【聪明钱】", text)
        self.assertIn(f"<code>{MEME}</code>", text)
        self.assertIn("≈$400", text)          # 2 SOL × $200
        self.assertIn("北京时间", text)
        self.assertIn("同链同名", text)
        self.assertIn("dexscreener.com/solana/", text)
        self.assertNotIn("Susie", text)
        for cta in ("建议", "买入！", "冲", "卖出"):
            self.assertNotIn(cta, text)
        # dedupe: same token again → no push
        self.assertFalse(w.handle("solana", w.wallets[1], buy))
        self.assertEqual(len(sent), 1)
        self.assertEqual(w.stats["dedupe"], 1)

    def test_multi_wallet_rule(self):
        w, sent, clock = self._watcher(6)
        buy = {"ca": MEME, "amount": 10, "sol_spent": 1.0, "tx": "S"}
        self.assertFalse(w.handle("solana", w.wallets[0], buy))
        self.assertFalse(w.handle("solana", w.wallets[0], buy))  # same wallet twice ≠ 2 distinct
        self.assertEqual(sent, [])
        clock["t"] += 3600
        self.assertTrue(w.handle("solana", w.wallets[1], buy))
        self.assertEqual(len(sent), 1)
        self.assertIn("W0", sent[0][0])
        self.assertIn("W1", sent[0][0])

    def test_multi_wallet_window_expires(self):
        w, sent, clock = self._watcher(6)
        buy = {"ca": MEME, "amount": 10, "sol_spent": 1.0, "tx": "S"}
        w.handle("solana", w.wallets[0], buy)
        clock["t"] += 7 * 3600
        self.assertFalse(w.handle("solana", w.wallets[1], buy))
        self.assertEqual(sent, [])

    def test_usd_fallback_token_amount(self):
        self.assertAlmostEqual(ww.buy_usd({"amount": 1000}, None, 0.5), 500.0)
        self.assertIsNone(ww.buy_usd({"amount": 1000}, None, None))


class TestWatcherTick(unittest.TestCase):
    def test_tick_solana_only_no_evm_calls_and_cursor_persist(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "wl.json").write_text(json.dumps([{"address": W1, "chain": "solana", "label": "Cooker"}]))
        rpc = FakeRpc(lambda m, p: [{"signature": "LATEST", "err": None}] if m == "getSignaturesForAddress" else None)
        w = ww.Watcher(mk_cfg(tmp), rpc=rpc, dex=FakeDex(), send=lambda t, c: True)
        self.assertEqual(w.tick(), 0)
        self.assertTrue(all(m == "getSignaturesForAddress" for m, _ in rpc.log))
        w.save()
        st = json.loads((tmp / "st.json").read_text())
        self.assertEqual(st["sol_cursor"][W1], "LATEST")
        stats = json.loads((tmp / "stats.json").read_text())
        self.assertEqual(stats["wallets"], 1)
        self.assertEqual(stats["need_buyers"], 1)
        # restart: cursor reloaded → next poll uses until
        rpc2 = FakeRpc(lambda m, p: [])
        w2 = ww.Watcher(mk_cfg(tmp), rpc=rpc2, dex=FakeDex(), send=lambda t, c: True)
        w2.tick()
        self.assertEqual(rpc2.log[0][1][1].get("until"), "LATEST")


class TestTxVersion(unittest.TestCase):
    def test_auto_raise_version(self):
        calls = []

        class R:
            def call(self, url, m, p):
                calls.append(p[1]["maxSupportedTransactionVersion"])
                if p[1]["maxSupportedTransactionVersion"] < 2:
                    raise ww.RpcError("getTransaction: Transaction version (2) is not supported by the requesting client")
                return {"ok": 1}
        cfg = {"max_tx_version": 1}
        self.assertEqual(ww.get_solana_tx(R(), "u", "sig", cfg, {}), {"ok": 1})
        self.assertEqual(calls, [1, 2])
        self.assertEqual(cfg["max_tx_version"], 2)


class TestRpcBackoff(unittest.TestCase):
    def test_429_then_ok(self):
        class R:
            def __init__(self, code, body=None, headers=None):
                self.status_code, self._b, self.headers = code, body, headers or {}

            def json(self):
                return self._b

        seq = [R(429, headers={"Retry-After": "3"}), R(200, {"result": 7})]
        sleeps = []

        class S:
            def post(self, *a, **k):
                return seq.pop(0)
        t = {"v": 0.0}
        rpc = ww.RpcClient(S(), min_interval=0.4, sleep=lambda s: sleeps.append(s) or t.update(v=t["v"] + s),
                           clock=lambda: t["v"])
        self.assertEqual(rpc.call("http://x", "m", []), 7)
        self.assertEqual(rpc.n429, 1)
        self.assertIn(3.0, sleeps)


class TestTestMessage(unittest.TestCase):
    def test_marked(self):
        m = ww.build_test_message(2, ["solana"])
        self.assertTrue(m.startswith("【聪明钱·测试】"))
        self.assertIn("不是真实代币", m)


if __name__ == "__main__":
    unittest.main()


class TestResonanceMessage(unittest.TestCase):
    def _buyer(self, label, amt=1):
        return {"label": label, "address": "W" + label, "amount": amt, "usd": 100, "ts": 1_700_000_000}

    def test_single_tag(self):
        msg = ww.build_message({"chain": "solana", "ca": MEME, "buyers": [self._buyer("A")], "info": {"symbol": "X"}})
        self.assertTrue(msg.startswith("【聪明钱】"))
        self.assertNotIn("共振", msg.split("\n")[0])
        self.assertNotIn("同窗口买入", msg)

    def test_multi_resonance(self):
        msg = ww.build_message({"chain": "solana", "ca": MEME,
                                "buyers": [self._buyer("A"), self._buyer("B")], "info": {}})
        self.assertTrue(msg.startswith("【聪明钱·共振】"))
        self.assertIn("2 个白名单钱包同窗口买入", msg)
        self.assertIn("A", msg)
        self.assertIn("B", msg)
        self.assertIn(f"<code>{MEME}</code>", msg)


class TestAutoCandidates(unittest.TestCase):
    def test_cluster_dedupe_and_thresholds(self):
        sw = {
            "A1": {"hits": 10, "losses": 0, "score": 10, "winners": ["X", "Y"], "last_hit_ts": 1e9},
            "A2": {"hits": 9, "losses": 0, "score": 9, "winners": ["X", "Y"], "last_hit_ts": 1e9},  # same cluster
            "B1": {"hits": 2, "losses": 0, "score": 2, "winners": ["Z"], "last_hit_ts": 1e9},  # below min
            "C1": {"hits": 5, "losses": 1, "score": 4.5, "winners": ["P"], "last_hit_ts": 1e9},
        }
        cfg = {"auto_min_hits": 3, "auto_min_score": 3.0, "auto_prefer_clusters": True, "auto_max_candidates": 50}
        out = ww.build_auto_candidates(sw, cfg)
        addrs = [x["address"] for x in out]
        self.assertEqual(addrs, ["A1", "C1"])  # A2 dropped as same cluster; B1 below threshold
        self.assertEqual(out[0]["chain"], "solana")

    def test_refresh_writes_auto_not_whitelist_when_promote_off(self):
        tmp = Path(tempfile.mkdtemp())
        # isolate BASE_DIR by monkeypatching resolve paths via cfg absolute paths + chdir trick
        sw = tmp / "smart_wallets.json"
        sw.write_text(json.dumps({
            "AAA1111111111111111111111111111111111111": {"hits": 8, "losses": 0, "score": 8, "winners": ["Q"], "last_hit_ts": 1e9},
        }))
        auto = tmp / "auto.json"
        wl = tmp / "wl.json"
        wl.write_text("[]")
        cfg = {"auto_path": str(auto), "whitelist_path": str(wl), "auto_min_hits": 3, "auto_min_score": 3,
               "auto_prefer_clusters": True, "auto_max_candidates": 10, "auto_promote_enabled": False}
        # patch BASE_DIR smart_wallets location: refresh reads BASE_DIR/smart_wallets.json
        real = ww.BASE_DIR
        try:
            # copy into module BASE_DIR temporarily via symlink/copy
            target = real / "smart_wallets.json"
            bak = target.read_bytes() if target.exists() else None
            target.write_text(sw.read_text())
            r = ww.refresh_auto_from_smart(cfg)
            self.assertTrue(r["ok"])
            self.assertEqual(r["pending"], 1)
            self.assertEqual(r["promoted"], 0)
            self.assertEqual(len(json.loads(auto.read_text())), 1)
            self.assertEqual(json.loads(wl.read_text()), [])
            # promote on
            cfg["auto_promote_enabled"] = True
            r2 = ww.refresh_auto_from_smart(cfg)
            self.assertEqual(r2["promoted"], 1)
            self.assertEqual(len(json.loads(wl.read_text())), 1)
        finally:
            if bak is None:
                target.unlink(missing_ok=True)
            else:
                target.write_bytes(bak)


class TestTgCommands(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(ww.parse_tg_command("/status"), ("status", []))
        self.assertEqual(ww.parse_tg_command("/watch@Bot solana Addr Label"), ("watch", ["solana", "Addr", "Label"]))
        self.assertIsNone(ww.parse_tg_command("hello"))
        self.assertIsNone(ww.parse_tg_command("/other"))

    def test_auth_and_watch_unwatch(self):
        tmp = Path(tempfile.mkdtemp())
        wl = tmp / "wl.json"
        wl.write_text("[]")
        replies = []
        class W:
            def __init__(self):
                self.wallets = []
                self.cfg = ww.cfg_of({"wallet_watch": {"whitelist_path": str(wl)}})
                self.stats = {"started": 1e9, "pushed": 0, "hits": 0}
                self.st = {}
            def stats_snapshot(self):
                return {"started": 1e9, "wallets": len(self.wallets), "rpc_10m": 0, "rpc_429": 0,
                        "hits": 0, "pushed": 0, "need_buyers": 1, "pending_candidates": 3}
        w = W()
        cfg = w.cfg
        def reply(t):
            replies.append(t); return True
        # unknown chat ignored inside poll — test handle directly
        ww.handle_tg_command("watch", ["solana", "SoLanAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1", "Lab"], cfg=cfg, watcher=w, reply=reply)
        self.assertTrue(replies[-1].startswith("✅"))
        self.assertEqual(len(w.wallets), 1)
        ww.handle_tg_command("wallets", [], cfg=cfg, watcher=w, reply=reply)
        self.assertIn("Lab", replies[-1])
        ww.handle_tg_command("unwatch", [w.wallets[0]["address"]], cfg=cfg, watcher=w, reply=reply)
        self.assertTrue(replies[-1].startswith("✅"))
        self.assertEqual(w.wallets, [])
        # reject bad chain
        ww.handle_tg_command("watch", ["eth", "0x"+"a"*40], cfg=cfg, watcher=w, reply=reply)
        self.assertTrue(replies[-1].startswith("❌"))

    def test_poll_rejects_other_chat(self):
        class Sess:
            def get(self, url, params=None, timeout=None):
                class R:
                    status_code = 200
                    def json(self):
                        return {"ok": True, "result": [
                            {"update_id": 5, "message": {"chat": {"id": 999}, "text": "/status"}},
                            {"update_id": 6, "message": {"chat": {"id": 1}, "text": "/status"}},
                        ]}
                return R()
        replies = []
        class W:
            wallets = []
            cfg = {}
            st = {}
            stats = {"started": 1e9}
            def stats_snapshot(self):
                return {"started": 1e9, "wallets": 0, "rpc_10m": 0, "rpc_429": 0, "hits": 0, "pushed": 0, "need_buyers": 1}
        st = {}
        n = ww.poll_tg_commands(Sess(), "TOK", 1, st, cfg={}, watcher=W(), reply=lambda t: replies.append(t) or True)
        self.assertEqual(st["tg_offset"], 7)
        self.assertEqual(n, 1)
        self.assertEqual(len(replies), 1)
        self.assertIn("状态", replies[0])
