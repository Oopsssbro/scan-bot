#!/usr/bin/env python3
"""One-shot smoke: refresh fixed ops panel twice; never print token."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import yaml  # noqa: E402
import scanner  # noqa: E402
import tg_fold  # noqa: E402


def main() -> int:
    cfg = yaml.safe_load((BASE / "config.yaml").read_text(encoding="utf-8"))
    chat_id = int((cfg.get("telegram") or {}).get("chat_id"))
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or ""
    if not token or "PASTE" in token or ":" not in token:
        print("SMOKE_FAIL no_token")
        return 2
    http = scanner.Http(timeout=15, sleep_s=0.05)
    ok = tg_fold.send_panel_status(
        http, token, chat_id,
        "【测试】运维面板 smoke · 固定消息刷新",
        max_lines=12, try_pin=True, timeout=25,
        queue_meta={"proc": "smoke", "kind": "ops"},
    )
    path = BASE / "state" / "tg_ops_panel.json"
    st = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    print("SMOKE_OK", ok, "mid", st.get("message_id"), "pinned", st.get("pinned"),
          "entries", len(st.get("entries") or []))
    ok2 = tg_fold.send_panel_status(
        http, token, chat_id,
        "【测试】运维面板 smoke · 第二次 edit",
        max_lines=12, try_pin=True, timeout=25,
        queue_meta={"proc": "smoke", "kind": "ops"},
    )
    st2 = json.loads(path.read_text(encoding="utf-8"))
    print("SMOKE2_OK", ok2, "mid", st2.get("message_id"),
          "same_mid", st2.get("message_id") == st.get("message_id"),
          "entries", len(st2.get("entries") or []))
    return 0 if ok and ok2 and st2.get("message_id") == st.get("message_id") else 1


if __name__ == "__main__":
    raise SystemExit(main())
