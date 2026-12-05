"""TG 运维面板：无 CA 的【扫完】等状态刷新同一条固定消息（editMessageText）；带 CA 预警正常另发。

Telegram HTML；可选置顶 pinChatMessage（无权限则忽略）。
零 Grok；与 reliab outbox 兼容。
兼容旧名 fold / break_chain（面板模式下 break 不再清 message_id）。
"""
from __future__ import annotations

import html
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import reliab

log = logging.getLogger("tg_fold")

BASE_DIR = Path(__file__).resolve().parent
STATE_DIR = BASE_DIR / "state"
DEFAULT_STATE = STATE_DIR / "tg_ops_panel.json"
LEGACY_FOLD_STATE = STATE_DIR / "tg_status_fold.json"
BJ_TZ = timezone(timedelta(hours=8))

# Solana base58 mint ~32-44；EVM 0x+40 hex
_CA_RE = re.compile(r"(?<![A-Za-z0-9])(?:[1-9A-HJ-NP-Za-km-z]{32,44}|0x[a-fA-F0-9]{40})(?![A-Za-z0-9])")
_STATUS_KINDS = frozenset({"summary", "health", "ops", "ping", "status", "usage"})
_STATUS_PREFIX = re.compile(r"^(【扫完】|【健康|【用量|【测试】|【启动|⚠️ .+心跳)")


def looks_like_ca(text: str) -> bool:
    return bool(_CA_RE.search(text or ""))


def is_status_message(*, kind: Optional[str] = None, mint: Optional[str] = None, text: str = "") -> bool:
    """无 mint/CA 的运维日志 → True；带 CA 的预警 → False。"""
    if mint:
        return False
    if kind == "alert":
        return False
    if kind in _STATUS_KINDS:
        return True
    t = (text or "").lstrip()
    if looks_like_ca(t):
        return False
    if _STATUS_PREFIX.match(t):
        return True
    return False


def escape_plain(text: str) -> str:
    return html.escape(text or "", quote=False)


def _bj_now_str() -> str:
    return datetime.now(BJ_TZ).strftime("%m-%d %H:%M:%S")


def _fmt_uptime(sec: float) -> str:
    sec = max(0, int(sec))
    h, m = sec // 3600, (sec % 3600) // 60
    if h >= 24:
        return f"{h // 24} 天 {h % 24} 小时 {m} 分"
    return f"{h} 小时 {m} 分" if h else f"{m} 分"


def render_header(hdr: Optional[dict], *, now: Optional[float] = None) -> List[str]:
    """紧凑统计头（可见部分，4~5 行）：只刷新数字，不含各轨明细。"""
    hdr = hdr or {}
    now = time.time() if now is None else now
    lines = [f"📋 运维面板 · 更新 {datetime.fromtimestamp(now, BJ_TZ).strftime('%H:%M:%S')}（北京时间）"]
    l2 = f"累计扫描 {int(hdr.get('total_rounds') or 0)} 轮"
    if hdr.get("proc_start"):
        l2 += f" · 稳定运行 {_fmt_uptime(now - float(hdr['proc_start']))}"
    if hdr.get("restarts") is not None:
        l2 += f" · 重启 {hdr['restarts']} 次"
    lines.append(l2)
    l3 = f"今日推送 {int(hdr.get('push_today') or 0)} 条（北京日）"
    if hdr.get("last_round"):
        end = datetime.fromtimestamp(float(hdr.get("round_end_ts") or now), BJ_TZ).strftime("%H:%M")
        mark = "✅" if hdr.get("ok", True) else "⚠️"
        l3 += f" · 最近一轮 #{hdr['last_round']} {end} {mark}"
        if hdr.get("elapsed_s") is not None:
            l3 += f" 耗时 {int(hdr['elapsed_s'])}s"
    lines.append(l3)
    ww = hdr.get("ww")
    if isinstance(ww, dict) and ww:
        if ww.get("error"):
            lines.append(f"聪明钱 异常：{str(ww['error'])[:40]}")
        else:
            line = f"聪明钱 名单 {ww.get('wallets', 0)} · 命中 {ww.get('hits', 0)} · 429 {ww.get('rpc_429', 0)}"
            if ww.get("pending_candidates"):
                line += f" · 候选待确认 {ww['pending_candidates']}"
            lines.append(line)
    return lines


def build_panel_html(entries: List[str], *, max_chars: int = 3500, header: Optional[dict] = None,
                     now: Optional[float] = None) -> str:
    """固定面板 HTML：可见部分 = 紧凑统计头；全部轮次全文（最新在前）放进 expandable。"""
    items = [e.strip("\n") for e in entries if (e or "").strip()]
    head = "\n".join(escape_plain(x) for x in render_header(header, now=now))
    if not items:
        return head + "\n" + escape_plain("（暂无日志）")
    rev = list(reversed(items))
    body = []
    for i, block in enumerate(rev):
        if i:
            body.append("——")
        body.append(escape_plain(block))
    html_msg = f"{head}\n<blockquote expandable>\n📜 最近 {len(items)} 轮（最新在前）\n" + "\n".join(body) + "\n</blockquote>"
    if len(html_msg) > max_chars:
        if len(items) > 1:
            return build_panel_html(items[1:], max_chars=max_chars, header=header, now=now)
        budget = max(200, max_chars - len(head) - 120)
        return f"{head}\n<blockquote expandable>\n" + escape_plain(items[0][:budget] + "\n…") + "\n</blockquote>"
    return html_msg


# 兼容旧测试 / 调用
def build_folded_html(entries: List[str], *, newest_first: bool = True) -> str:
    """旧折叠 HTML（测试兼容）；运行时面板用 build_panel_html。"""
    items = [e.strip("\n") for e in entries if (e or "").strip()]
    if newest_first:
        items = list(reversed(items))
    n = len(items)
    head = items[0].split("\n", 1)[0] if items else ""
    if len(head) > 80:
        head = head[:77] + "..."
    preview = f"📋 运维日志 · 共{n}轮 · 最新: {head}" if head else f"📋 运维日志 · 共{n}轮"
    body_parts = [escape_plain(preview)]
    for i, block in enumerate(items):
        if i:
            body_parts.append("——")
        body_parts.append(escape_plain(block))
    inner = "\n".join(body_parts)
    return f"<blockquote expandable>\n{inner}\n</blockquote>"


def _trim_entries(entries: List[str], *, max_lines: int, max_chars: int,
                  header: Optional[dict] = None) -> List[str]:
    kept = list(entries[-(max(1, max_lines)):])
    while len(kept) > 1:
        if len(build_panel_html(kept, max_chars=10**9, header=header)) <= max_chars:
            break
        kept = kept[1:]
    if kept and len(build_panel_html(kept, max_chars=10**9, header=header)) > max_chars:
        budget = max(200, max_chars - 180)
        kept[-1] = kept[-1][:budget] + "\n…"
    return kept


def load_state(path: Path) -> dict:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning("tg_panel load state failed: %s", e)
    return {}


def save_state(path: Path, st: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=None), encoding="utf-8")
        tmp.replace(path)
    except Exception as e:
        log.warning("tg_panel save state failed: %s", e)


def _migrate_legacy_state(path: Path) -> dict:
    """若新面板 state 空，且 path 就是默认面板路径，才从旧 fold coalesce 接管 message_id。
    测试用临时 path 不自动迁生产 state，避免串数据。
    面板 state 已初始化（有 chat_id/entries/header/updated_ts）但 mid 被清空时，
    不再从 legacy 复活旧 mid（用户删聊天记录后需发新气泡）。"""
    st = load_state(path)
    if st.get("message_id"):
        return st
    # 已有面板 state（含主动清空 mid）→ 不复活 legacy
    if st.get("chat_id") or st.get("entries") or st.get("header") or st.get("updated_ts"):
        return st
    try:
        is_default = path.resolve() == DEFAULT_STATE.resolve()
    except Exception:
        is_default = False
    if not is_default:
        return st
    if LEGACY_FOLD_STATE.exists():
        legacy = load_state(LEGACY_FOLD_STATE)
        if legacy.get("message_id"):
            st = {
                "chat_id": legacy.get("chat_id"),
                "message_id": legacy.get("message_id"),
                "entries": list(legacy.get("entries") or [])[-12:],
                "pinned": bool(legacy.get("pinned")),
                "migrated_from": "tg_status_fold.json",
                "updated_ts": time.time(),
            }
            save_state(path, st)
            log.info("tg_panel migrated mid=%s from legacy fold state", st.get("message_id"))
            return st
    return st


def _clear_legacy_mid() -> None:
    """新面板气泡已接管后，清掉 legacy fold 的 mid，避免下次清空面板 mid 时被迁回。"""
    try:
        if not LEGACY_FOLD_STATE.exists():
            return
        legacy = load_state(LEGACY_FOLD_STATE)
        if not legacy.get("message_id"):
            return
        legacy["message_id"] = None
        legacy["pinned"] = False
        save_state(LEGACY_FOLD_STATE, legacy)
    except Exception as e:
        log.warning("tg_panel clear legacy mid failed: %s", e)


def break_chain(path: Optional[Path] = None) -> None:
    """面板模式：预警不再清 message_id（固定气泡持续 edit）。保留 API 兼容。"""
    return


def pin_panel_once(
    http: Any,
    token: str,
    chat_id: YOUR_TELEGRAM_CHAT_ID
    message_id: int,
    *,
    state_path: Path,
    timeout: float = 15.0,
    pin_ex: Optional[Callable[..., bool]] = None,
) -> None:
    """尝试置顶一次；失败只记状态，不抛、不阻扫链。"""
    pin_ex = pin_ex or reliab.pin_telegram
    st = load_state(state_path)
    if st.get("pinned") and int(st.get("message_id") or 0) == int(message_id):
        return
    try:
        ok = pin_ex(http, token, int(chat_id), int(message_id), timeout=timeout)
    except Exception as e:
        log.info("tg_panel pin skipped: %s", e)
        ok = False
    st = load_state(state_path)
    st["pin_attempted"] = True
    st["pinned"] = bool(ok)
    st["pin_ts"] = time.time()
    save_state(state_path, st)
    if ok:
        log.info("tg_panel pinned mid=%s", message_id)
    else:
        log.info("tg_panel pin failed/unavailable mid=%s — keep editing by message_id", message_id)


def update_header(st: dict, panel_info: Optional[dict], *, now: float) -> dict:
    """合并本轮统计进 state['header']；round_done → 累计轮数 +1、按北京日累计推送。"""
    hdr = dict(st.get("header") or {})
    day = datetime.fromtimestamp(now, BJ_TZ).strftime("%Y-%m-%d")
    if hdr.get("push_day") != day:
        hdr["push_day"] = day
        hdr["push_today"] = 0
    if panel_info:
        info = dict(panel_info)
        if info.pop("round_done", False):
            hdr["total_rounds"] = int(hdr.get("total_rounds") or 0) + 1
            hdr["last_round"] = hdr["total_rounds"]
            hdr["push_today"] = int(hdr.get("push_today") or 0) + int(info.get("pushed") or 0)
        info.pop("pushed", None)
        if info.get("ww") is None:   # 聪明钱已关（2026-11-04 Kyxos 叫停）→ 清掉旧统计，面板不显示
            hdr.pop("ww", None)
        hdr.update({k: v for k, v in info.items() if v is not None or k == "restarts"})
    st["header"] = hdr
    return hdr


def send_panel_status(
    http: Any,
    token: str,
    chat_id: YOUR_TELEGRAM_CHAT_ID
    text: str,
    *,
    max_lines: int = 12,
    max_chars: int = 3500,
    state_path: Optional[Path] = None,
    timeout: float = 30.0,
    try_pin: bool = True,
    queue_meta: Optional[dict] = None,
    outbox: Optional[Path] = None,
    send_ex: Optional[Callable[..., Tuple[bool, Optional[int]]]] = None,
    edit_ex: Optional[Callable[..., bool]] = None,
    pin_ex: Optional[Callable[..., bool]] = None,
    panel_info: Optional[dict] = None,
    now: Optional[float] = None,
) -> bool:
    """刷新固定运维面板：有 mid → edit；edit 失败或无 mid → send 新面板并保存 mid。
    panel_info（每轮【扫完】带上）：round_done/pushed/ok/elapsed_s/round_end_ts/proc_start/restarts/ww。
    累计轮数 total_rounds、今日推送 push_today 持久化在 state（跨重启）。"""
    send_ex = send_ex or reliab.send_telegram_ex
    edit_ex = edit_ex or reliab.edit_telegram
    path = state_path or DEFAULT_STATE
    now = time.time() if now is None else now
    st = _migrate_legacy_state(path)
    hdr = update_header(st, panel_info, now=now)
    entries: List[str] = list(st.get("entries") or [])
    entries.append(text or "")
    entries = _trim_entries(entries, max_lines=max_lines, max_chars=max_chars, header=hdr)
    panel = build_panel_html(entries, max_chars=max_chars, header=hdr, now=now)
    st["entries"] = entries
    save_state(path, st)  # 计数先落盘，发送失败也不丢累计轮数
    mid = st.get("message_id") if int(st.get("chat_id") or 0) == int(chat_id) else None
    meta = dict(queue_meta or {}, kind=(queue_meta or {}).get("kind") or "summary", panel=True)

    if mid:
        ok = edit_ex(http, token, int(chat_id), int(mid), panel, timeout=timeout)
        if ok:
            st.update({"chat_id": int(chat_id), "message_id": int(mid), "entries": entries,
                       "updated_ts": time.time(), "count": len(entries)})
            save_state(path, st)
            if try_pin and not st.get("pinned"):
                pin_panel_once(http, token, chat_id, int(mid), state_path=path,
                               timeout=min(timeout, 15.0), pin_ex=pin_ex)
            return True
        log.info("tg_panel edit failed mid=%s — send new panel bubble", mid)

    ok, new_mid = send_ex(http, token, int(chat_id), panel, timeout=timeout,
                          queue_meta=meta, outbox=outbox)
    if ok and new_mid:
        st.update({"chat_id": int(chat_id), "message_id": int(new_mid), "entries": entries,
                   "updated_ts": time.time(), "count": len(entries), "pinned": False})
        save_state(path, st)
        _clear_legacy_mid()
        if try_pin:
            pin_panel_once(http, token, chat_id, int(new_mid), state_path=path,
                           timeout=min(timeout, 15.0), pin_ex=pin_ex)
    elif ok:
        # sent but no mid — cannot edit later; clear mid
        st.update({"chat_id": int(chat_id), "message_id": None, "entries": entries,
                   "updated_ts": time.time(), "count": len(entries)})
        save_state(path, st)
    return ok


def send_folded_status(
    http: Any,
    token: str,
    chat_id: YOUR_TELEGRAM_CHAT_ID
    text: str,
    *,
    coalesce: bool = True,
    max_lines: int = 12,
    max_chars: int = 3500,
    state_path: Optional[Path] = None,
    timeout: float = 30.0,
    queue_meta: Optional[dict] = None,
    outbox: Optional[Path] = None,
    send_ex: Optional[Callable[..., Tuple[bool, Optional[int]]]] = None,
    edit_ex: Optional[Callable[..., bool]] = None,
    pin_ex: Optional[Callable[..., bool]] = None,
    try_pin: bool = True,
) -> bool:
    """兼容旧入口：走固定面板。coalesce=False 时只显示本条（仍 edit 同一 mid）。"""
    path = state_path or DEFAULT_STATE
    if not coalesce:
        st = load_state(path)
        st["entries"] = []
        save_state(path, st)
    return send_panel_status(
        http, token, chat_id, text,
        max_lines=max_lines, max_chars=max_chars, state_path=path, timeout=timeout,
        try_pin=try_pin, queue_meta=queue_meta, outbox=outbox,
        send_ex=send_ex, edit_ex=edit_ex, pin_ex=pin_ex,
    )
