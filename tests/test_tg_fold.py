"""TG 固定运维面板 / 无CA状态刷新（零网络）。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import reliab  # noqa: E402
import tg_fold  # noqa: E402


class TestDetect(unittest.TestCase):
    def test_status_summary(self):
        self.assertTrue(tg_fold.is_status_message(kind="summary", text="【扫完】第1轮"))
        self.assertTrue(tg_fold.is_status_message(kind="msg", text="【扫完】第1轮 12:00"))

    def test_alert_with_mint(self):
        self.assertFalse(tg_fold.is_status_message(kind="alert", mint="Abc", text="【热榜】"))
        self.assertFalse(tg_fold.is_status_message(kind="summary", mint="Abc", text="【扫完】"))

    def test_ca_in_text(self):
        ca = "DNwtHLeLk6m8hb5LUnMy5gfr7gu667s5fvNxunWYpump"
        self.assertTrue(tg_fold.looks_like_ca(f"CA {ca}"))
        self.assertFalse(tg_fold.is_status_message(kind="msg", text=f"【热榜】\n{ca}"))
        self.assertTrue(tg_fold.looks_like_ca("0x0f91e699c363742dc0488604d88cfe77bf96deda"))


class TestBuild(unittest.TestCase):
    def test_panel_latest_and_expandable(self):
        html = tg_fold.build_panel_html(["【扫完】第1轮\n采集 10", "【扫完】第2轮\n采集 11"])
        self.assertIn("运维面板", html)
        self.assertIn("【扫完】第2轮", html)
        self.assertIn("<blockquote expandable>", html)
        self.assertIn("【扫完】第1轮", html)
        # 2026-11-03 紧凑面板：全文都在折叠里，最新在前；可见部分只有统计头
        self.assertLess(html.index("blockquote expandable"), html.index("第2轮"))
        self.assertLess(html.index("第2轮"), html.index("第1轮"))

    def test_folded_compat(self):
        html = tg_fold.build_folded_html(["【扫完】第1轮\n采集 10", "【扫完】第2轮\n采集 11"])
        self.assertIn("<blockquote expandable>", html)
        self.assertLess(html.index("第2轮"), html.index("第1轮"))

    def test_escape(self):
        html = tg_fold.build_panel_html(["a <b> & c"])
        self.assertIn("&lt;b&gt;", html)
        self.assertIn("&amp;", html)


class TestCompactHeader(unittest.TestCase):
    NOW = 1_793_770_000.0  # fixed

    def test_visible_part_is_compact(self):
        hdr = {"total_rounds": 120, "proc_start": self.NOW - (3 * 3600 + 25 * 60), "restarts": 0,
               "push_today": 7, "last_round": 120, "round_end_ts": self.NOW - 30, "ok": True, "elapsed_s": 96,
               "ww": {"wallets": 2, "hits": 1, "rpc_429": 0}}
        long_round = "【扫完】第5轮 12:00（北京时间）\n" + "\n".join(f"明细行 {i}" for i in range(30))
        html = tg_fold.build_panel_html([long_round], header=hdr, now=self.NOW)
        visible = html.split("<blockquote expandable>")[0]
        self.assertLessEqual(len(visible.strip().splitlines()), 5)
        self.assertIn("📋 运维面板 · 更新", visible)
        self.assertIn("累计扫描 120 轮", visible)
        self.assertIn("稳定运行 3 小时 25 分", visible)
        self.assertIn("重启 0 次", visible)
        self.assertIn("今日推送 7 条", visible)
        self.assertIn("最近一轮 #120", visible)
        self.assertIn("✅ 耗时 96s", visible)
        self.assertIn("聪明钱 名单 2 · 命中 1 · 429 0", visible)
        self.assertNotIn("明细行", visible)
        self.assertNotIn("激进", visible)
        self.assertIn("明细行 29", html.split("<blockquote expandable>")[1])

    def test_warn_mark_and_no_restarts(self):
        hdr = {"total_rounds": 3, "last_round": 3, "ok": False, "elapsed_s": 400}
        html = tg_fold.build_panel_html(["【扫完】x"], header=hdr, now=self.NOW)
        self.assertIn("⚠️", html.split("<blockquote")[0])
        self.assertNotIn("重启", html)

    def test_4096_limit(self):
        hdr = {"total_rounds": 1}
        entries = [("【扫完】第%d轮\n" % i) + "x" * 900 for i in range(12)]
        html = tg_fold.build_panel_html(entries, header=hdr, max_chars=3500, now=self.NOW)
        self.assertLessEqual(len(html), 3500)
        self.assertIn("第11轮", html)
        one = tg_fold.build_panel_html(["y" * 9000], header=hdr, max_chars=3500, now=self.NOW)
        self.assertLessEqual(len(one), 3500)
        self.assertTrue(one.rstrip().endswith("</blockquote>"))


class TestHeaderPersist(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "panel.json"
        self.edits = []

    def send_ex(self, http, token, chat_id, text, **kw):
        return True, 1298

    def edit_ex(self, http, token, chat_id, mid, text, **kw):
        self.edits.append((mid, text))
        return True

    def run_round(self, pushed, now, ok_edit=True):
        return tg_fold.send_panel_status(
            None, "T", 1, "【扫完】r", state_path=self.state, send_ex=self.send_ex,
            edit_ex=self.edit_ex if ok_edit else (lambda *a, **k: False), pin_ex=lambda *a, **k: True,
            panel_info={"round_done": True, "pushed": pushed, "ok": True, "elapsed_s": 50,
                        "round_end_ts": now, "proc_start": now - 600, "restarts": 0}, now=now)

    def test_rounds_accumulate_across_restart_and_day_reset(self):
        base = 1_793_770_000.0  # BJ 2026-11-04 ~
        self.run_round(2, base)
        self.run_round(3, base + 200)
        st = json.loads(self.state.read_text())
        self.assertEqual(st["header"]["total_rounds"], 2)
        self.assertEqual(st["header"]["push_today"], 5)
        self.assertEqual(st["message_id"], 1298)
        # "restart": fresh call reading same state file keeps counting
        self.run_round(1, base + 400)
        st = json.loads(self.state.read_text())
        self.assertEqual(st["header"]["total_rounds"], 3)
        # next BJ day → push_today resets, rounds keep
        self.run_round(4, base + 86400)
        st = json.loads(self.state.read_text())
        self.assertEqual(st["header"]["total_rounds"], 4)
        self.assertEqual(st["header"]["push_today"], 4)
        self.assertIn("累计扫描 4 轮", self.edits[-1][1])
        self.assertTrue(all(mid == 1298 for mid, _ in self.edits))

    def test_non_round_status_keeps_counts(self):
        self.run_round(1, 1_793_770_000.0)
        tg_fold.send_panel_status(None, "T", 1, "【健康】ok", state_path=self.state, send_ex=self.send_ex,
                                  edit_ex=self.edit_ex, pin_ex=lambda *a, **k: True, now=1_793_770_100.0)
        st = json.loads(self.state.read_text())
        self.assertEqual(st["header"]["total_rounds"], 1)
        self.assertIn("累计扫描 1 轮", self.edits[-1][1])


class TestNoSmartMoney(unittest.TestCase):
    def test_stale_ww_cleared_and_hidden(self):
        """2026-11-04 聪明钱叫停：旧 header 里的 ww 在下一轮刷新时清掉，面板不再出现「聪明钱」。"""
        st = {"header": {"total_rounds": 3, "ww": {"wallets": 2, "hits": 0, "rpc_429": 0}}}
        hdr = tg_fold.update_header(st, {"round_done": True, "pushed": 0, "ok": True, "ww": None}, now=1793811277.0)
        self.assertNotIn("ww", hdr)
        self.assertNotIn("聪明钱", "\n".join(tg_fold.render_header(hdr, now=1793811277.0)))

    def test_round_summary_no_smart_track(self):
        import scanner
        txt = scanner.build_round_summary(1, {"tracks": {}}, 0)
        self.assertNotIn("聪明钱", txt)


class TestPanel(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "panel.json"
        self.sent = []
        self.edits = []
        self.pins = []

    def send_ex(self, http, token, chat_id, text, **kw):
        self.sent.append(text)
        return True, 100 + len(self.sent)

    def edit_ex(self, http, token, chat_id, message_id, text, **kw):
        self.edits.append((message_id, text))
        return True

    def pin_ex(self, http, token, chat_id, message_id, **kw):
        self.pins.append(message_id)
        return True

    def test_fixed_panel_edit(self):
        ok1 = tg_fold.send_panel_status(
            None, "T", 1, "【扫完】A", state_path=self.state, try_pin=True,
            send_ex=self.send_ex, edit_ex=self.edit_ex, pin_ex=self.pin_ex)
        ok2 = tg_fold.send_panel_status(
            None, "T", 1, "【扫完】B", state_path=self.state, try_pin=True,
            send_ex=self.send_ex, edit_ex=self.edit_ex, pin_ex=self.pin_ex)
        self.assertTrue(ok1 and ok2)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.edits), 1)
        self.assertEqual(self.edits[0][0], 101)
        self.assertIn("【扫完】B", self.edits[0][1])
        self.assertIn("运维面板", self.edits[0][1])
        st = json.loads(self.state.read_text())
        self.assertEqual(st["message_id"], 101)
        self.assertEqual(len(st["entries"]), 2)
        self.assertEqual(self.pins, [101])  # pin once
        self.assertTrue(st.get("pinned"))

    def test_alert_break_keeps_mid(self):
        """预警不再清 mid：break_chain 是 no-op，后续仍 edit 同一面板。"""
        tg_fold.send_panel_status(
            None, "T", 1, "【扫完】A", state_path=self.state, try_pin=False,
            send_ex=self.send_ex, edit_ex=self.edit_ex)
        tg_fold.break_chain(self.state)
        tg_fold.send_panel_status(
            None, "T", 1, "【扫完】C", state_path=self.state, try_pin=False,
            send_ex=self.send_ex, edit_ex=self.edit_ex)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.edits), 1)
        self.assertIn("【扫完】C", self.edits[0][1])
        st = json.loads(self.state.read_text())
        self.assertEqual(st["message_id"], 101)

    def test_edit_fail_fallback_send(self):
        def edit_fail(*a, **k):
            return False
        tg_fold.send_panel_status(
            None, "T", 1, "【扫完】A", state_path=self.state, try_pin=False,
            send_ex=self.send_ex, edit_ex=self.edit_ex)
        tg_fold.send_panel_status(
            None, "T", 1, "【扫完】B", state_path=self.state, try_pin=False,
            send_ex=self.send_ex, edit_ex=edit_fail)
        self.assertEqual(len(self.sent), 2)
        st = json.loads(self.state.read_text())
        self.assertEqual(st["message_id"], 102)

    def test_pin_fail_ok(self):
        def pin_fail(*a, **k):
            return False
        ok = tg_fold.send_panel_status(
            None, "T", 1, "【扫完】A", state_path=self.state, try_pin=True,
            send_ex=self.send_ex, edit_ex=self.edit_ex, pin_ex=pin_fail)
        self.assertTrue(ok)
        st = json.loads(self.state.read_text())
        self.assertEqual(st["message_id"], 101)
        self.assertFalse(st.get("pinned"))

    def test_legacy_alias(self):
        ok = tg_fold.send_folded_status(
            None, "T", 1, "【扫完】A", state_path=self.state, try_pin=False,
            send_ex=self.send_ex, edit_ex=self.edit_ex)
        self.assertTrue(ok)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("运维面板", self.sent[0])

    def test_migrate_legacy_fold_state(self):
        legacy = self.tmp / "tg_status_fold.json"
        legacy.write_text(json.dumps({
            "chat_id": 1, "message_id": 777, "entries": ["old1", "old2"]
        }), encoding="utf-8")
        new_path = self.tmp / "tg_ops_panel.json"
        with mock.patch.object(tg_fold, "LEGACY_FOLD_STATE", legacy), \
             mock.patch.object(tg_fold, "DEFAULT_STATE", new_path):
            st = tg_fold._migrate_legacy_state(new_path)
        self.assertEqual(st["message_id"], 777)
        self.assertEqual(st["entries"][-1], "old2")

    def test_migrate_skips_non_default_path(self):
        legacy = self.tmp / "tg_status_fold.json"
        legacy.write_text(json.dumps({
            "chat_id": 1, "message_id": 777, "entries": ["old1"]
        }), encoding="utf-8")
        other = self.tmp / "other_panel.json"
        with mock.patch.object(tg_fold, "LEGACY_FOLD_STATE", legacy):
            st = tg_fold._migrate_legacy_state(other)
        self.assertFalse(st.get("message_id"))

    def test_migrate_skips_initialized_panel_without_mid(self):
        """面板 state 已有 chat_id/entries 但 mid 被清空时，不从 legacy 复活旧 mid。"""
        legacy = self.tmp / "tg_status_fold.json"
        legacy.write_text(json.dumps({
            "chat_id": 1, "message_id": 777, "entries": ["old1"]
        }), encoding="utf-8")
        new_path = self.tmp / "tg_ops_panel.json"
        new_path.write_text(json.dumps({
            "chat_id": 1, "message_id": None, "entries": ["keep"],
            "header": {"total_rounds": 9}, "updated_ts": 1.0,
        }), encoding="utf-8")
        with mock.patch.object(tg_fold, "LEGACY_FOLD_STATE", legacy), \
             mock.patch.object(tg_fold, "DEFAULT_STATE", new_path):
            st = tg_fold._migrate_legacy_state(new_path)
        self.assertFalse(st.get("message_id"))
        self.assertEqual(st.get("entries"), ["keep"])
        self.assertEqual((st.get("header") or {}).get("total_rounds"), 9)

    def test_new_send_clears_legacy_mid(self):
        legacy = self.tmp / "tg_status_fold.json"
        legacy.write_text(json.dumps({
            "chat_id": 1, "message_id": 777, "entries": ["old"]
        }), encoding="utf-8")
        with mock.patch.object(tg_fold, "LEGACY_FOLD_STATE", legacy):
            ok = tg_fold.send_panel_status(
                None, "T", 1, "【扫完】A", state_path=self.state, try_pin=False,
                send_ex=self.send_ex, edit_ex=self.edit_ex)
        self.assertTrue(ok)
        leg = json.loads(legacy.read_text())
        self.assertFalse(leg.get("message_id"))


class TestReliabEx(unittest.TestCase):
    def test_send_ex_returns_mid(self):
        def post(http, url, payload, timeout):
            self.assertIn("sendMessage", url)
            self.assertEqual(payload.get("parse_mode"), "HTML")
            return 200, {"ok": True, "result": {"message_id": 42}}, ""
        ok, mid = reliab.send_telegram_ex(None, "T", 1, "<b>hi</b>", post=post, queue_on_fail=False)
        self.assertTrue(ok)
        self.assertEqual(mid, 42)

    def test_edit_not_modified(self):
        def post(http, url, payload, timeout):
            self.assertIn("editMessageText", url)
            return 400, {"ok": False, "description": "Bad Request: message is not modified"}, ""
        ok = reliab.edit_telegram(None, "T", 1, 9, "same", post=post)
        self.assertTrue(ok)

    def test_pin_api(self):
        def post(http, url, payload, timeout):
            self.assertIn("pinChatMessage", url)
            self.assertEqual(payload.get("message_id"), 9)
            return 200, {"ok": True, "result": True}, ""
        ok = reliab.pin_telegram(None, "T", 1, 9, post=post)
        self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main()
