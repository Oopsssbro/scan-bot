#!/usr/bin/env python3
"""X / social heat sidecar for scan-bot.

Independent track 【X热】: Dex boosts/profiles + keyword Dex search + agent-fed
KOL inbox (from Grok Bot X MCP). Does NOT call Grok AI. Does NOT override
hardgate vetoes. Optional Susie webhook only when a Solana CA is matched.
"""
from __future__ import annotations

import argparse
import fcntl
import html
import json
import logging
import os
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
import yaml

import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parent))
import hardgate  # noqa: E402
import alert_journal  # noqa: E402
import tg_fold  # noqa: E402
import callmeter  # noqa: E402
import reliab  # noqa: E402
import tighten  # noqa: E402  外呼计量/缓存/熔断/每轮预算（零 Grok）
import liqsum  # noqa: E402  全池流动性合计（2026-11-04）
import same_name  # noqa: E402  同名他链 CA 标注（2026-11-03）

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.yaml"
STATE_PATH = BASE_DIR / "x_heat_state.json"
INBOX_DIR = BASE_DIR / "x_heat_inbox"
HEARTBEAT_PATH = BASE_DIR / "x_heat_heartbeat"
LOG_PATH = BASE_DIR / "x_heat.log"
PID_PATH = BASE_DIR / "x_heat.pid"
LOCK_PATH = BASE_DIR / "x_heat.lock"
_LOCK_FH = None  # keep flock alive for process lifetime
RUGCHECK = "https://api.rugcheck.xyz/v1/tokens/{}/report"
SUSIE_OUTBOX_PATH = BASE_DIR / "x_heat_susie_outbox.jsonl"
SUSIE_TIMEOUT = (10.0, 90.0)  # (connect, read)

BJ_TZ = timezone(timedelta(hours=8))
TG_API = "https://api.telegram.org/BOT_TOKEN/"
DEX_BOOSTS = "https://api.dexscreener.com/token-boosts/top/v1"
DEX_PROFILES = "https://api.dexscreener.com/token-profiles/latest/v1"
DEX_TOKEN = "https://api.dexscreener.com/latest/dex/tokens/{}"
DEX_SEARCH = "https://api.dexscreener.com/latest/dex/search?q={}"
CG_TRENDING = "https://api.coingecko.com/api/v3/search/trending"

# Solana mint-ish base58 (32–44 chars); prefer pump suffix but accept others
CA_RE = re.compile(r"\b([1-9A-HJ-NP-Za-km-z]{32,44})\b")
CASHTAG_RE = re.compile(r"\$([A-Za-z][A-Za-z0-9]{1,14})\b")
IGNORE_MINTS = {
    "So11111111111111111111111111111111111111112",
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
}

_handlers = [logging.FileHandler(LOG_PATH, encoding="utf-8")]
if hasattr(__import__("sys").stderr, "isatty") and __import__("sys").stderr.isatty():
    _handlers.append(logging.StreamHandler())
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=_handlers,
    force=True,
)
log = logging.getLogger("x_heat")


def now_ts() -> float:
    return time.time()


def bj_now() -> str:
    return datetime.now(BJ_TZ).strftime("%F %T")


def load_cfg() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {"seen": {}, "round": 0}
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log.warning("state load failed: %s", e)
        return {"seen": {}, "round": 0}


def save_state(st: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    tmp.replace(STATE_PATH)


def inbox_file_stats(inbox_dir: Optional[Path] = None, now: Optional[float] = None) -> dict:
    """最新 inbox 文件 mtime 与文件数（不计点文件）。age_min=None 表示目录为空。"""
    d = Path(inbox_dir) if inbox_dir is not None else INBOX_DIR
    now_v = float(now if now is not None else now_ts())
    files = [p for p in d.glob("*") if p.is_file() and not p.name.startswith(".")]
    if not files:
        return {"n_files": 0, "latest_mtime": None, "age_min": None}
    latest = max(p.stat().st_mtime for p in files)
    return {"n_files": len(files), "latest_mtime": latest, "age_min": max(0.0, (now_v - latest) / 60.0)}


def cleanup_stale_inbox(cfg: Optional[dict] = None, inbox_dir: Optional[Path] = None,
                        now: Optional[float] = None) -> int:
    """删除超过 inbox_max_age_hours 的旧 inbox 文件（已被评估逻辑忽略）。返回删除数。"""
    d = Path(inbox_dir) if inbox_dir is not None else INBOX_DIR
    if not d.is_dir():
        return 0
    max_age_h = float((cfg or {}).get("inbox_max_age_hours") or 18)
    if max_age_h <= 0:
        return 0
    cutoff = float(now if now is not None else now_ts()) - max_age_h * 3600
    n = 0
    for path in d.glob("*"):
        if not path.is_file() or path.name.startswith("."):
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                n += 1
                log.info("inbox cleanup deleted stale %s", path.name)
        except Exception as e:
            log.warning("inbox cleanup failed %s: %s", path.name, e)
    return n


def maybe_alert_stale_inbox(http: "Http", cfg_root: dict, st: dict, stats: dict,
                            now: Optional[float] = None) -> bool:
    """inbox 约 60 分钟无新文件时发一条 TG 运维提醒；一次中断只发一次，有新文件后复位。"""
    cfg = (cfg_root or {}).get("x_heat") or {}
    stale_min = float(cfg.get("inbox_stale_minutes") or 60)
    info = stats.get("inbox_files") or inbox_file_stats(now=now)
    age = info.get("age_min")
    n_files = int(info.get("n_files") or 0)
    # 空目录或过旧都算中断
    interrupted = (n_files == 0) or (age is not None and age >= stale_min)
    if not interrupted:
        st["inbox_stale_alerted"] = False
        return False
    if st.get("inbox_stale_alerted"):
        return False
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or ""
    chat_id = int(((cfg_root or {}).get("telegram") or {}).get("chat_id") or 0)
    if not token or not chat_id:
        log.warning("inbox stale: no telegram token/chat_id, skip notify (files=%s age_min=%s)", n_files, age)
        st["inbox_stale_alerted"] = True
        st["inbox_stale_alert_ts"] = now_ts()
        return False
    age_txt = "无文件" if age is None else f"{age:.0f} 分钟"
    text = (
        f"⚠️ 【运维】X热 inbox 已 {age_txt} 无新文件（现有 {n_files} 个）。"
        f"灌数中断，北京时间 {bj_now()}。有新文件后会自动复位，本中断只提醒一次。"
    )
    try:
        ok = send_telegram(http, token, chat_id, text)
    except Exception as e:
        log.warning("inbox stale notify failed: %s", e)
        ok = False
    st["inbox_stale_alerted"] = True
    st["inbox_stale_alert_ts"] = now_ts()
    log.info("inbox stale notify sent=%s files=%d age_min=%s", ok, n_files, age)
    return bool(ok)


def touch_heartbeat(round_n: int = 0, note: str = "", inbox_info: Optional[dict] = None) -> None:
    info = inbox_info if inbox_info is not None else inbox_file_stats()
    payload = {
        "ts": now_ts(),
        "round": round_n,
        "pid": os.getpid(),
        "bj": bj_now(),
        "note": note,
        "inbox_n": info.get("n_files"),
        "inbox_age_min": (None if info.get("age_min") is None else round(float(info["age_min"]), 1)),
    }
    tmp = HEARTBEAT_PATH.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    tmp.replace(HEARTBEAT_PATH)



def acquire_instance_lock(lock_path: Path = LOCK_PATH):
    global _LOCK_FH
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        other = ""
        try:
            other = (PID_PATH.read_text(encoding="utf-8") or "").strip()
        except Exception:
            pass
        # 2026-11-04 72h：勿 SystemExit(9)。Restart=always 会在锁被占用时崩循环（VPS x_heat 实测）。
        log.error("another x_heat holds %s (pid_file=%s); exit — waiting", lock_path.name, other or "?")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        log.info("acquired %s after wait (prev pid_file=%s)", lock_path.name, other or "?")
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    _LOCK_FH = fh  # MUST keep reference or GC releases flock
    return fh


def _norm_sym(sym) -> str:
    try:
        import evolve72h
        return evolve72h.norm_sym(sym)
    except Exception:
        import re as _re
        return _re.sub(r"[^A-Z0-9]", "", str(sym or "").strip().lstrip("$").upper())


def is_generic_symbol(sym, cfg_root: dict) -> bool:
    s = _norm_sym(sym)
    if not s:
        return False
    return s in {_norm_sym(x) for x in (cfg_root.get("generic_symbols") or [])}


def load_symbol_cooldown(cfg_root: dict) -> dict:
    sc = cfg_root.get("symbol_cooldown") or {}
    path = BASE_DIR / str(sc.get("state_file") or "symbol_cooldown.json")
    if not path.exists():
        return {"by_symbol": {}, "recent_mints": {}}
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f) or {}
        st.setdefault("by_symbol", {})
        st.setdefault("recent_mints", {})
        return st
    except Exception as e:
        log.warning("symbol_cooldown load failed: %s", e)
        return {"by_symbol": {}, "recent_mints": {}}


def save_symbol_cooldown(cfg_root: dict, st: dict) -> None:
    sc = cfg_root.get("symbol_cooldown") or {}
    path = BASE_DIR / str(sc.get("state_file") or "symbol_cooldown.json")
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def is_clone_cluster(st: dict, cfg_root: dict, sym, extra_mint: str = "") -> bool:
    sc = cfg_root.get("symbol_cooldown") or {}
    if not sc.get("clone_xheat_block", True):
        return False
    s = _norm_sym(sym)
    if not s:
        return False
    cut = now_ts() - float(sc.get("clone_window_hours") or 24) * 3600
    mints = {(e or {}).get("mint") for e in (st.get("by_symbol") or {}).get(s, [])
             if float((e or {}).get("ts") or 0) >= cut and (e or {}).get("mint")}
    if extra_mint:
        mints.add(extra_mint)
    # also count distinct recent_mints isn't enough — need sightings from by_symbol
    # If only 1 recorded push but many boost mints share name: use recent by_symbol length
    return len(mints) >= int(sc.get("clone_min_mints") or 2)


def rugcheck_for_hardgate(http: "Http", mint: str) -> Optional[dict]:
    data = http.get(RUGCHECK.format(mint))
    if not isinstance(data, dict):
        return None
    return data


def xheat_hardgate_ok(http: "Http", item: dict, cfg_root: dict, cfg: dict) -> Tuple[bool, str]:
    """Susie 硬否前移到 X热初筛（零 Grok）。返回 (ok, detail)。"""
    if not cfg.get("run_hardgate", True):
        return True, ""
    mint = item.get("mint")
    if not mint:
        return True, "no-ca"
    pair = item.get("pair") or {}
    raw = rugcheck_for_hardgate(http, mint)
    if raw is None:
        return False, "RugCheck miss"  # 缺数据≠通过
    def _auth_live(v) -> bool:
        if v is None:
            return False
        s = str(v).strip().lower()
        return s not in ("", "null", "none")
    if _auth_live(raw.get("mintAuthority")):
        return False, "mintAuthority 未弃权"
    if _auth_live(raw.get("freezeAuthority")):
        return False, "freezeAuthority 未弃权"
    if raw.get("rugged"):
        return False, "rugged"
    if raw.get("totalHolders") is not None:
        item["holders"] = raw.get("totalHolders")  # 重复预警标注用，复用已拉的 RugCheck
    row = {
        "liq": pair.get("liq"),
        "mc": pair.get("mc"),
        "vol_1h": pair.get("vol_1h"),
        "hg_holders": hardgate.extract_nonpool_holders(raw, (hardgate.merged_cfg(cfg_root).get("exclude_owners"))),
        "hg_insiders": raw.get("graphInsidersDetected"),
    }
    item["hg_holders"] = row["hg_holders"]
    item["hg_insiders"] = row["hg_insiders"]
    rules = list(cfg.get("hardgate_rules") or ["uniform", "insiders", "concentration", "liq_mc", "vol_liq"])
    # X热：关联地址 0 容忍（用全局 hardgate insiders.max=0）
    hgr = hardgate.evaluate(row, cfg_root, rules=rules)
    if not hgr["ok"]:
        return False, hardgate.fmt_fails(hgr)
    return True, hardgate.flag_text(hgr, cfg_root)


def _tg_esc(s: Any) -> str:
    return html.escape("" if s is None else str(s), quote=False)


def _tg_code(s: Any) -> str:
    return f"<code>{_tg_esc(s)}</code>"


def _tg_a(url: Optional[str], label: str) -> str:
    if not url:
        return _tg_esc(label)
    return f'<a href="{html.escape(str(url), quote=True)}">{_tg_esc(label)}</a>'


def fmt_usd(n: Optional[float]) -> str:
    if n is None:
        return "N/A"
    try:
        n = float(n)
    except Exception:
        return "N/A"
    if n >= 1_000_000:
        return f"${n/1_000_000:.2f}M"
    if n >= 1_000:
        return f"${n/1_000:.1f}k"
    return f"${n:.0f}"


_TG_TOKEN_RE = re.compile(r"/bot[0-9]+:[A-Za-z0-9_-]+")


def _redact(url: str) -> str:
    return _TG_TOKEN_RE.sub("/bot***", str(url or ""))


DEX_TOKENS_BATCH = "https://api.dexscreener.com/tokens/v1/solana/{}"


IDLE_RESET_S = 120.0  # 两次外呼间隔超过此值 → 重建连接（2026-10-28 稳定性）


class Http:
    """All outbound HTTP goes through callmeter.METER (计量 + TTL 缓存 + 熔断 + 每轮预算 + deadline)."""

    def __init__(self, timeout: float = 20.0, sleep_s: float = 0.25):
        self._ua = "scan-bot-xheat/1.0 (+local; solana-meme-heat)"
        self._last_req = 0.0
        self.s = None
        self.reset_session()
        self.timeout = timeout
        self.sleep_s = sleep_s

    def reset_session(self) -> None:
        """box 休眠/网络断开后 keep-alive 连接常已失效（实测 TG/GT/Dex 首个请求 ReadTimeout）→ 重建连接池。"""
        old = getattr(self, "s", None)
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": self._ua, "Accept": "application/json"})
        if old is not None:
            try:
                old.close()
            except Exception:
                pass

    def _pre(self) -> None:
        now = time.time()
        if self._last_req and now - self._last_req > IDLE_RESET_S:
            log.info("http: idle %.0fs (box 休眠?) → 重建连接", now - self._last_req)
            self.reset_session()
        self._last_req = now

    def get(self, url: str) -> Optional[Any]:
        def do():
            time.sleep(self.sleep_s)
            self._pre()
            try:
                return self.s.get(url, timeout=self.timeout)
            except Exception as e:
                log.warning("GET fail %s: %s", _redact(url)[:90], e)
                raise

        def parse(r):
            n = len(r.content or b"")
            if r.status_code == 429:
                log.warning("429 %s", _redact(url)[:90])
                if "geckoterminal" not in url:
                    time.sleep(2)
                return 429, False, None, n, "429"
            if r.status_code >= 400:
                log.warning("HTTP %s %s", r.status_code, _redact(url)[:90])
                return r.status_code, False, None, n, f"HTTP {r.status_code}"
            try:
                return r.status_code, True, r.json(), n, ""
            except Exception as e:
                log.warning("GET fail %s: %s", _redact(url)[:90], e)
                return r.status_code, False, None, n, "bad_json"

        return callmeter.METER.call("GET", url, do, cache_key=url, parse=parse)

    def post_json(self, url: str, payload: dict, timeout: Optional[float] = None, extra_headers: Optional[dict] = None) -> Optional[Any]:
        hdrs = {"Content-Type": "application/json"}
        if extra_headers:
            hdrs.update(extra_headers)

        def do():
            time.sleep(self.sleep_s)
            self._pre()
            try:
                return self.s.post(url, json=payload, headers=hdrs,
                                   timeout=self.timeout if timeout is None else timeout)
            except Exception as e:
                log.warning("POST fail %s: %s", _redact(url)[:90], e)
                raise

        def parse(r):
            n = len(r.content or b"")
            if r.status_code >= 400:
                log.warning("POST %s → %s %s", _redact(url)[:90], r.status_code, r.text[:160])
                return r.status_code, False, None, n, f"HTTP {r.status_code}"
            try:
                return r.status_code, True, r.json(), n, ""
            except Exception:
                return r.status_code, True, {"ok": True}, n, ""

        return callmeter.METER.call("POST", url, do, parse=parse, use_cache=False)

    def prefetch_ds_tokens(self, mints: List[str], batch_size: int = 30) -> dict:
        """合并查询：/tokens/v1 每批 ≤30 个 CA，按 mint 预灌缓存；批量里没有的 CA 照旧单查。"""
        st = {"batches": 0, "seeded": 0, "fallback": 0}
        if not mints or callmeter.METER.ttl_for("ds_token") <= 0:
            return st
        uniq = list(dict.fromkeys(m for m in mints if m))
        bs = max(1, int(batch_size))
        for i in range(0, len(uniq), bs):
            chunk = uniq[i:i + bs]
            data = self.get(DEX_TOKENS_BATCH.format(",".join(chunk)))
            st["batches"] += 1
            grouped = callmeter.ds_group_batch(data, chunk)
            for m in chunk:
                if grouped.get(m):
                    callmeter.METER.put(DEX_TOKEN.format(m), {"pairs": grouped[m]}, "ds_token")
                    st["seeded"] += 1
                else:
                    st["fallback"] += 1
        return st


def send_telegram(http: Http, token: str, chat_id: int, text: str, *, key: Optional[str] = None) -> bool:
    """同 scanner：HTML→纯文本降级、4096 切块、429 retry_after、网络错误重建连接、3 次退避、失败落盘补发。
    有 key 的预警单独正常发送；无 CA 状态刷新固定运维面板。"""
    if key:
        return reliab.send_telegram(http, token, chat_id, text, timeout=25,
                                    queue_meta={"proc": "x_heat", "key": key, "kind": "alert"})
    if tg_fold.is_status_message(kind="ping", mint=None, text=text or ""):
        # 与 scanner 共用 state/tg_ops_panel.json，同一条面板
        return tg_fold.send_panel_status(
            http, token, chat_id, text, max_lines=12, timeout=25, try_pin=True,
            queue_meta={"proc": "x_heat", "kind": "ping"},
        )
    return reliab.send_telegram(http, token, chat_id, text, timeout=25,
                                queue_meta={"proc": "x_heat", "key": key})


def flush_tg_outbox(http: Http, token: str, st: dict) -> dict:
    seen = st.setdefault("seen", {})

    def skip_if(e: dict) -> bool:
        k = (e.get("meta") or {}).get("key")
        return bool(k) and float(seen.get(k) or 0) > float(e.get("queued_ts") or 0)

    def on_sent(e: dict) -> None:
        k = (e.get("meta") or {}).get("key")
        if k:
            seen[k] = now_ts()

    return reliab.flush_outbox(http, token, proc="x_heat", skip_if=skip_if, on_sent=on_sent)


def _post_susie_once(http: Http, webhook: str, payload: dict) -> bool:
    key = os.environ.get("SUSIE_WEBHOOK_KEY", "").strip()
    headers = {"Authorization": f"Bearer {key}"} if key else None
    resp = http.post_json(webhook, payload, timeout=SUSIE_TIMEOUT, extra_headers=headers)
    return bool(resp)


def post_susie(http: Http, webhook: str, payload: dict, enqueue_on_fail: bool = True) -> bool:
    """3 次重试（2s/5s 退避）；仍失败写 x_heat_susie_outbox.jsonl，下一轮补发。"""
    if not webhook:
        return False
    for attempt in range(1, 4):
        if _post_susie_once(http, webhook, payload):
            if attempt > 1:
                log.info("Susie webhook ok on attempt %d", attempt)
            return True
        if attempt < 3:
            time.sleep((2.0, 5.0)[attempt - 1])
    if enqueue_on_fail:
        try:
            with open(SUSIE_OUTBOX_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps({"queued_ts": time.time(), "webhook": webhook, "payload": payload},
                                   ensure_ascii=False) + "\n")
            log.warning("Susie payload queued to %s", SUSIE_OUTBOX_PATH.name)
        except Exception as e:
            log.warning("outbox write failed: %s", e)
    return False


def flush_susie_outbox(http: Http) -> int:
    # Susie 暂停：当前 webhook 为空则不补发
    cur = (os.environ.get("SUSIE_WEBHOOK_URL") or "").strip()
    if not cur:
        try:
            cur = str((load_cfg().get("susie_webhook_url") or "")).strip()
        except Exception:
            cur = ""
    if not cur:
        return 0
    if not SUSIE_OUTBOX_PATH.exists():
        return 0
    try:
        lines = [l for l in SUSIE_OUTBOX_PATH.read_text(encoding="utf-8").splitlines() if l.strip()]
    except Exception as e:
        log.warning("outbox read failed: %s", e)
        return 0
    keep, flushed = [], 0
    stop_flush = False
    for line in lines:
        try:
            obj = json.loads(line)
        except Exception:
            continue
        # 超过 24h 的积压直接丢弃（热度已过期）
        if time.time() - float(obj.get("queued_ts") or 0) > 86400:
            continue
        if stop_flush:  # 已有一条失败：本轮不再逐条重试
            keep.append(json.dumps(obj, ensure_ascii=False))
            continue
        if post_susie(http, obj.get("webhook") or "", obj.get("payload") or {}, enqueue_on_fail=False):
            flushed += 1
        else:
            keep.append(json.dumps(obj, ensure_ascii=False))
            stop_flush = True
    if keep:
        SUSIE_OUTBOX_PATH.write_text("\n".join(keep) + "\n", encoding="utf-8")
    else:
        SUSIE_OUTBOX_PATH.unlink(missing_ok=True)
    if flushed or keep:
        log.info("Susie outbox flushed=%d remaining=%d", flushed, len(keep))
    return flushed


def extract_cas(text: str) -> List[str]:
    out = []
    for m in CA_RE.findall(text or ""):
        if m in IGNORE_MINTS:
            continue
        if len(m) < 32:
            continue
        # rough filter: must look like base58 mint (has mixed case or ends pump)
        if m.endswith("pump") or sum(c.isupper() for c in m) >= 3:
            if m not in out:
                out.append(m)
    return out


def extract_cashtags(text: str) -> List[str]:
    tags = []
    for m in CASHTAG_RE.findall(text or ""):
        t = m.upper()
        if t in {"SOL", "BTC", "ETH", "USDC", "USDT", "USD", "BNB"}:
            continue
        if t not in tags:
            tags.append(t)
    return tags


def text_has_ca_or_cashtag(text: str) -> bool:
    """True if post text actually contains a Solana CA or a non-major cashtag."""
    return bool(extract_cas(text) or extract_cashtags(text))


def heat_from_metrics(pm: dict, followers: int = 0) -> float:
    """Discussion + reads + account quality — not just that someone shouted."""
    if not pm:
        return 0.0
    likes = float(pm.get("like_count") or 0)
    replies = float(pm.get("reply_count") or 0)
    reposts = float(pm.get("retweet_count") or 0)
    quotes = float(pm.get("quote_count") or 0)
    impressions = float(pm.get("impression_count") or 0)
    bookmarks = float(pm.get("bookmark_count") or 0)
    # replies/quotes weighted higher (discussion); impressions = reads
    score = (
        likes * 1.0
        + replies * 3.0
        + reposts * 2.0
        + quotes * 2.5
        + bookmarks * 1.5
        + min(impressions, 500_000) / 500.0
    )
    # account quality multiplier (followers)
    if followers >= 200_000:
        score *= 1.35
    elif followers >= 50_000:
        score *= 1.2
    elif followers >= 10_000:
        score *= 1.1
    elif followers > 0 and followers < 2000:
        score *= 0.6  # low-follower shout = lower weight
    return score


def best_sol_pair(http: Http, mint: str) -> Optional[dict]:
    data = http.get(DEX_TOKEN.format(mint))
    if not data:
        return None
    pairs = [p for p in (data.get("pairs") or []) if (p.get("chainId") or "").lower() == "solana"]
    if not pairs:
        return None

    def liq(p):
        try:
            return float((p.get("liquidity") or {}).get("usd") or 0)
        except Exception:
            return 0.0

    # 只使用 baseToken==mint 的池，禁止拿对手币的 MC/成交量。
    base_pairs = [c for c in pairs if (c.get("baseToken") or {}).get("address") == mint]
    if not base_pairs:
        return None
    base_pairs.sort(key=liq, reverse=True)
    p = base_pairs[0]
    base = p.get("baseToken") or {}
    vol = p.get("volume") or {}
    tx = p.get("txns") or {}
    h1 = tx.get("h1") or {}
    row = {
        "mint": base.get("address") or mint,
        "symbol": base.get("symbol") or "?",
        "name": base.get("name") or "",
        "mc": float(p.get("marketCap") or p.get("fdv") or 0) or None,
        "liq": liq(p),
        "vol_1h": float(vol.get("h1") or 0) or None,
        "buys_1h": int(h1.get("buys") or 0),
        "sells_1h": int(h1.get("sells") or 0),
        "pair_url": p.get("url"),
        "dexId": p.get("dexId"),
        "price_usd": p.get("priceUsd"),
    }
    # 2026-11-04：流动性 = 同链 base==mint 全部 pair 合计（liquidity.sum_all_pools；主池仍定价/成交）
    return liqsum.apply(row, pairs, row["mint"], "solana")


def search_symbol(http: Http, symbol: str, max_mc: Optional[float] = None) -> Optional[dict]:
    data = http.get(DEX_SEARCH.format(requests.utils.quote(symbol)))
    if not data:
        return None
    pairs = [
        p
        for p in (data.get("pairs") or [])
        if (p.get("chainId") or "").lower() == "solana"
        and ((p.get("baseToken") or {}).get("symbol") or "").upper() == symbol.upper()
    ]
    if not pairs:
        pairs = [
            p
            for p in (data.get("pairs") or [])
            if (p.get("chainId") or "").lower() == "solana"
            and symbol.upper() in ((p.get("baseToken") or {}).get("symbol") or "").upper()
        ]
    if not pairs:
        return None

    def mc_of(p):
        try:
            return float(p.get("marketCap") or p.get("fdv") or 0)
        except Exception:
            return 0.0

    if max_mc is not None:
        pairs = [p for p in pairs if 0 < mc_of(p) <= max_mc]
        if not pairs:
            return None

    def score(p):
        try:
            # prefer hot but not necessarily the largest bluechip
            return float((p.get("volume") or {}).get("h1") or 0)
        except Exception:
            return 0.0

    pairs.sort(key=score, reverse=True)
    p = pairs[0]
    mint = (p.get("baseToken") or {}).get("address")
    if not mint:
        return None
    return best_sol_pair(http, mint)


def collect_dex_boosts(http: Http, cfg: dict) -> List[dict]:
    if not (cfg.get("sources") or {}).get("dex_boosts", True):
        return []
    data = http.get(DEX_BOOSTS)
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if (item.get("chainId") or "").lower() != "solana":
            continue
        mint = item.get("tokenAddress")
        if not mint or mint in IGNORE_MINTS:
            continue
        out.append(
            {
                "source": "dex_boost",
                "mint": mint,
                "text": item.get("description") or "",
                "url": item.get("url"),
                "heat": 80.0,  # paid social boost = strong heat signal
                "handles": [],
                "cashtags": extract_cashtags(item.get("description") or ""),
            }
        )
    return out


def collect_dex_profiles(http: Http, cfg: dict) -> List[dict]:
    if not (cfg.get("sources") or {}).get("dex_profiles", True):
        return []
    data = http.get(DEX_PROFILES)
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if (item.get("chainId") or "").lower() != "solana":
            continue
        mint = item.get("tokenAddress")
        if not mint or mint in IGNORE_MINTS:
            continue
        links = item.get("links") or []
        has_x = any(
            ("twitter" in (l.get("type") or "").lower())
            or ("x.com" in (l.get("url") or "").lower())
            or ("twitter.com" in (l.get("url") or "").lower())
            for l in links
            if isinstance(l, dict)
        )
        heat = 55.0 if has_x else 35.0
        out.append(
            {
                "source": "dex_profile",
                "mint": mint,
                "text": item.get("description") or "",
                "url": item.get("url"),
                "heat": heat,
                "handles": [],
                "cashtags": extract_cashtags(item.get("description") or ""),
                "has_x_link": has_x,
            }
        )
    return out


def collect_keyword_search(http: Http, cfg: dict) -> List[dict]:
    if not (cfg.get("sources") or {}).get("dex_keyword_search", True):
        return []
    queries = list(cfg.get("keyword_queries") or [])
    # merge CoinGecko trending names as narrative sparks
    if (cfg.get("sources") or {}).get("coingecko_trending", True):
        cg = http.get(CG_TRENDING)
        if cg and isinstance(cg.get("coins"), list):
            for c in cg["coins"][:6]:
                name = ((c.get("item") or {}).get("name") or "").strip()
                sym = ((c.get("item") or {}).get("symbol") or "").strip()
                if name and len(name) <= 24:
                    queries.append(name)
                if sym and len(sym) <= 12:
                    queries.append(sym)
    # dedupe queries preserving order
    seen_q = set()
    uniq = []
    for q in queries:
        q = (q or "").strip()
        if not q or q.lower() in seen_q:
            continue
        seen_q.add(q.lower())
        uniq.append(q)
    out = []
    max_q = int(cfg.get("max_keyword_queries_per_round") or 6)
    for q in uniq[:max_q]:
        data = http.get(DEX_SEARCH.format(requests.utils.quote(q)))
        if not data:
            continue
        pairs = [
            p
            for p in (data.get("pairs") or [])
            if (p.get("chainId") or "").lower() == "solana"
        ]
        pairs.sort(
            key=lambda p: float((p.get("volume") or {}).get("h1") or 0),
            reverse=True,
        )
        for p in pairs[:2]:
            mint = (p.get("baseToken") or {}).get("address")
            if not mint or mint in IGNORE_MINTS:
                continue
            vol1 = float((p.get("volume") or {}).get("h1") or 0)
            if vol1 < float(cfg.get("keyword_min_vol_1h") or 20000):
                continue
            out.append(
                {
                    "source": "keyword",
                    "mint": mint,
                    "text": f"keyword:{q}",
                    "url": p.get("url"),
                    "heat": min(120.0, 40.0 + vol1 / 5000.0),
                    "handles": [],
                    "cashtags": [(p.get("baseToken") or {}).get("symbol") or ""],
                    "query": q,
                }
            )
    return out


def is_keyword_inbox_file(path: Path, obj: Any) -> bool:
    """True if this inbox JSON is a keyword-search fill (not a KOL/news from: query)."""
    name = (path.name if path is not None else "") or ""
    if name.lower().startswith("keyword"):
        return True
    if isinstance(obj, dict):
        src = str(obj.get("source") or "").lower()
        if "keyword" in src:
            return True
    return False


def has_keyword_inbox_input(cfg: Optional[dict] = None, inbox_dir: Optional[Path] = None) -> bool:
    """True if a keyword inbox file has at least one in-window post (input exists).

    Used to distinguish Dex-only keyword (no inbox input → skip, not veto)
    from a real author_gate fail after keyword fills were written.
    File existence with in-window posts counts even if those posts lack authors.
    """
    d = Path(inbox_dir) if inbox_dir is not None else INBOX_DIR
    if not d.exists():
        return False
    max_age_h = float((cfg or {}).get("inbox_max_age_hours") or 18)
    cutoff = now_ts() - max_age_h * 3600
    for path in sorted(d.glob("*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                obj = json.load(f)
        except Exception:
            continue
        if not is_keyword_inbox_file(path, obj):
            continue
        posts = obj if isinstance(obj, list) else (obj.get("posts") or [obj])
        for post in posts:
            if not isinstance(post, dict):
                continue
            created = post.get("created_at")
            ts = post.get("ts") or post.get("ingested_ts")
            if created:
                try:
                    dt = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
                    ts = dt.timestamp()
                except Exception:
                    pass
            if ts is None or float(ts) >= cutoff:
                return True
    return False


def keyword_signal_from_post(post: dict, *, query: str = "") -> dict:
    """Build a source=keyword signal with the post author's handle filled in.

    majors / name-collision still only count toward author_gate when the post
    has a known CA (ca_mention_authors does not symbol-match keyword sources).
    Empty handle → handles=[] so author count stays 0.
    """
    handle = (post.get("username") or post.get("handle") or "").lstrip("@")
    text = post.get("text") or post.get("full_text") or ""
    created = post.get("created_at")
    ts = post.get("ts") or post.get("ingested_ts")
    if created:
        try:
            dt = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
            ts = dt.timestamp()
        except Exception:
            pass
    cas = extract_cas(text)
    if post.get("mint"):
        cas = [post["mint"]] + cas
    if post.get("cas"):
        for c in post["cas"]:
            if c and str(c) not in cas:
                cas.append(c)
    tags = extract_cashtags(text)
    if post.get("cashtags"):
        for t in post["cashtags"]:
            if t and str(t).upper() not in tags:
                tags.append(str(t).upper())
    return {
        "source": "keyword",
        "mint": cas[0] if cas else None,
        "extra_mints": cas[1:],
        "cas": cas,
        "text": (text or "")[:500],
        "url": post.get("url"),
        "heat": float(post.get("heat") or 0),
        "handles": [handle] if handle else [],
        "cashtags": tags,
        "query": query or post.get("query") or "",
        "post_id": post.get("id"),
        "ts": float(ts) if ts else None,
        "author_created_at": (
            post.get("author_created_at") or post.get("account_created_at")
            or post.get("user_created_at") or (post.get("user") or {}).get("created_at")
        ),
    }


def collect_keyword_posts(cfg: dict, inbox_dir: Optional[Path] = None) -> List[dict]:
    """Read keyword-retrieved X posts from inbox and write authors into handles.

    Files: name starts with keyword*, or file-level source contains 'keyword'.
    Posts without a handle still emit handles=[] (author_gate stays 0, no false pass).
    """
    d = Path(inbox_dir) if inbox_dir is not None else INBOX_DIR
    if not d.exists():
        return []
    max_age_h = float(cfg.get("inbox_max_age_hours") or 18)
    cutoff = now_ts() - max_age_h * 3600
    out: List[dict] = []
    for path in sorted(d.glob("*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                obj = json.load(f)
        except Exception as e:
            log.warning("keyword inbox bad %s: %s", path.name, e)
            continue
        if not is_keyword_inbox_file(path, obj):
            continue
        posts = obj if isinstance(obj, list) else (obj.get("posts") or [obj])
        q_default = (obj.get("query") if isinstance(obj, dict) else "") or ""
        for post in posts:
            if not isinstance(post, dict):
                continue
            if post.get("source") and str(post.get("source")).lower() not in (
                "keyword", "x_mcp_keyword", "keyword_search", ""
            ):
                # file is keyword-tagged; still accept posts unless they claim another source
                if "keyword" not in str(post.get("source") or "").lower():
                    pass
            text = post.get("text") or post.get("full_text") or ""
            if not text_has_ca_or_cashtag(text):
                # chatter without CA/cashtag is not keyword-fill input
                continue
            sg = keyword_signal_from_post(post, query=post.get("query") or q_default)
            if sg.get("ts") is not None and float(sg["ts"]) < cutoff:
                continue
            out.append(sg)
    return out


def attach_keyword_handles(kw_items: List[dict], post_signals: List[dict]) -> None:
    """Write authors of CA-matching keyword posts into Dex keyword items' handles.

    Symbol-only mentions are ignored (majors / name-collision still require a known CA).
    Mutates kw_items in place. Does not invent authors when no CA-matching post exists.
    """
    by_mint: Dict[str, List[str]] = {}
    for sg in post_signals or []:
        handles = [str(h).lstrip("@") for h in (sg.get("handles") or []) if h]
        if not handles:
            continue
        cas = [str(x).lower() for x in (sg.get("cas") or []) if x]
        if sg.get("mint"):
            cas.append(str(sg.get("mint")).lower())
        for mint in set(cas):
            by_mint.setdefault(mint, [])
            for h in handles:
                if h not in by_mint[mint]:
                    by_mint[mint].append(h)
    for item in kw_items or []:
        mint = str(item.get("mint") or "").lower()
        if not mint:
            continue
        extra = by_mint.get(mint) or []
        if not extra:
            continue
        cur = [str(h) for h in (item.get("handles") or []) if h]
        for h in extra:
            if h not in cur:
                cur.append(h)
        item["handles"] = cur


def ai_shill_hits(text: str, phrases: list) -> list:
    """Return which configured AI-shill stock phrases appear in post text."""
    if not text or not phrases:
        return []
    hits = []
    for p in phrases:
        p = (p or "").strip()
        if p and p in text:
            hits.append(p)
    return hits


def collect_inbox(cfg: dict, drop_stats: Optional[dict] = None) -> List[dict]:
    """Read agent-fed KOL posts (JSON) written by Grok Bot X MCP refreshes."""
    if not (cfg.get("sources") or {}).get("agent_inbox", True):
        return []
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    ds = drop_stats if drop_stats is not None else {}
    ds.setdefault("kol_blocklist_drop", 0)
    ds.setdefault("kol_blocklist_mult", 0)
    ds.setdefault("ai_shill_drop", 0)
    ds.setdefault("ai_shill_downweight", 0)
    ds.setdefault("inbox_kept", 0)
    kol_set = {h.lower().lstrip("@") for h in (cfg.get("kol_handles") or [])}
    max_age_h = float(cfg.get("inbox_max_age_hours") or 18)
    cutoff = now_ts() - max_age_h * 3600
    for path in sorted(INBOX_DIR.glob("*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                obj = json.load(f)
        except Exception as e:
            log.warning("inbox bad %s: %s", path.name, e)
            continue
        if is_keyword_inbox_file(path, obj):
            continue
        posts = obj if isinstance(obj, list) else obj.get("posts") or [obj]
        for post in posts:
            if not isinstance(post, dict):
                continue
            # age filter
            created = post.get("created_at")
            ts = post.get("ts") or post.get("ingested_ts")
            if created:
                try:
                    # 2026-10-21T21:36:38.000Z
                    dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
                    ts = dt.timestamp()
                except Exception:
                    pass
            if ts and float(ts) < cutoff:
                continue
            handle = (post.get("username") or post.get("handle") or "").lstrip("@")
            text = post.get("text") or post.get("full_text") or ""
            pm = post.get("public_metrics") or post.get("metrics") or {}
            followers = int(
                post.get("followers")
                or (post.get("user_metrics") or {}).get("followers_count")
                or 0
            )
            # Surf 低信用 KOL 黑名单（并行 ai_shill_filter）
            block_mult = 1.0
            bl_cfg = cfg.get("kol_blocklist")
            if isinstance(bl_cfg, list):
                bl_set = {h.lower().lstrip("@") for h in bl_cfg if h}
                bl_enabled, bl_mode, bl_heat_mult = True, "exclude", 0.05
            else:
                bl_cfg = bl_cfg or {}
                bl_enabled = bool(bl_cfg.get("enabled", True)) if bl_cfg else False
                bl_set = {
                    h.lower().lstrip("@")
                    for h in (bl_cfg.get("handles") or [])
                    if h
                }
                bl_mode = str(bl_cfg.get("mode") or "exclude").lower()
                bl_heat_mult = float(bl_cfg.get("heat_mult") or 0.05)
            if bl_enabled and handle and handle.lower() in bl_set:
                if bl_mode == "mult":
                    block_mult = bl_heat_mult
                    ds["kol_blocklist_mult"] = ds.get("kol_blocklist_mult", 0) + 1
                    log.info(
                        "kol_blocklist mult @%s x%.3f", handle, block_mult
                    )
                else:
                    log.info("kol_blocklist drop @%s", handle)
                    ds["kol_blocklist_drop"] = ds.get("kol_blocklist_drop", 0) + 1
                    continue
            # AI/商单套话过滤（避免喊单软广进 【X热】）
            shill_cfg = cfg.get("ai_shill_filter") or {}
            if shill_cfg.get("enabled", True):
                phrases = list(shill_cfg.get("phrases") or [])
                hits = ai_shill_hits(text, phrases)
                min_hits = int(shill_cfg.get("min_hits") or 2)
                if len(hits) >= min_hits:
                    log.info(
                        "ai_shill drop @%s hits=%d %s",
                        handle,
                        len(hits),
                        ",".join(hits[:5]),
                    )
                    ds["ai_shill_drop"] = ds.get("ai_shill_drop", 0) + 1
                    continue
                heat_penalty = float(shill_cfg.get("downweight") or 0.2)
            else:
                hits = []
                heat_penalty = 1.0
            # prefer curated KOL list; still accept other inbox posts with lower weight
            is_kol = handle.lower() in kol_set if handle else False
            heat = heat_from_metrics(pm, followers)
            if not is_kol:
                heat *= 0.5
            if hits:
                heat *= heat_penalty
            if block_mult != 1.0:
                heat *= block_mult
            cas = extract_cas(text)
            tags = extract_cashtags(text)
            # also honor explicit fields
            if post.get("mint"):
                cas = [post["mint"]] + cas
            if post.get("cashtags"):
                for t in post["cashtags"]:
                    if t and t.upper() not in tags:
                        tags.append(str(t).upper())
            if hits:
                ds["ai_shill_downweight"] = ds.get("ai_shill_downweight", 0) + 1
            ds["inbox_kept"] = ds.get("inbox_kept", 0) + 1
            out.append(
                {
                    "source": "kol_inbox" if is_kol else "inbox",
                    "mint": cas[0] if cas else None,
                    "extra_mints": cas[1:],
                    "text": text[:500],
                    "url": post.get("url")
                    or (
                        f"https://x.com/{handle}/status/{post['id']}"
                        if handle and post.get("id")
                        else None
                    ),
                    "heat": heat,
                    "handles": [handle] if handle else [],
                    "cashtags": tags,
                    "metrics": pm,
                    "followers": followers,
                    "post_id": post.get("id"),
                    "ts": float(ts) if ts else None,
                    "author_created_at": (
                        post.get("author_created_at") or post.get("account_created_at")
                        or post.get("user_created_at") or (post.get("user") or {}).get("created_at")
                    ),
                    "cas": cas,
                }
            )
    return out


def _no_ca_major(sig: dict, cfg: dict) -> bool:
    """无 CA 叙事帖：cashtag 全是已上所/大市值老币（如 AKT、ZEC）时不当 meme 提醒。"""
    ign = {str(x).upper().lstrip("$") for x in (cfg.get("no_ca_cashtag_ignore") or [])}
    tags = [str(t).upper().lstrip("$") for t in (sig.get("cashtags") or []) if t]
    return bool(ign) and bool(tags) and all(t in ign for t in tags)


def no_ca_mentions(signals: List[dict], tag: str, window_h: float, now: Optional[float] = None) -> Tuple[int, int]:
    """inbox 帖里 window_h 小时内提到 $tag 的 (独立账号数, 其中非 KOL 账号数)。"""
    now = now_ts() if now is None else now
    t = str(tag).upper().lstrip("$")
    hs: Dict[str, bool] = {}
    for sg in signals:
        if sg.get("source") not in ("kol_inbox", "inbox"):
            continue
        ts = sg.get("ts")
        if ts is None or now - float(ts) > window_h * 3600:
            continue
        if t not in {str(x).upper().lstrip("$") for x in (sg.get("cashtags") or [])}:
            continue
        for h in sg.get("handles") or []:
            if h:
                hs[h.lower()] = hs.get(h.lower(), False) or sg.get("source") == "kol_inbox"
    return len(hs), sum(1 for v in hs.values() if not v)


def no_ca_ok(sig: dict, signals: List[dict], cfg_root: dict) -> Tuple[bool, str]:
    """2026-10-28 tighten.xheat_no_ca：无 CA 叙事帖需 window_h 内 ≥min_accounts 个独立账号提同一 ticker，
    且不能只有 KOL 来源。mode=block → 无 CA 一律不推（只记日志）。"""
    c = tighten._c(cfg_root, "xheat_no_ca")
    if not c:
        return True, ""
    if str(c.get("mode") or "accounts") == "block":
        return False, "无CA帖不推(只记日志)"
    best = (0, 0, "")
    for tag in sig.get("cashtags") or []:
        n, non_kol = no_ca_mentions(signals, tag, float(c.get("window_h", 2)))
        if (n, non_kol) > best[:2]:
            best = (n, non_kol, tag)
    n, non_kol, tag = best
    if n < int(c.get("min_accounts", 3)):
        return False, f"${tag} {c.get('window_h', 2)}h内独立账号{n}<{c.get('min_accounts', 3)}"
    if c.get("require_non_kol", True) and non_kol < 1:
        return False, f"${tag} 只有 KOL 来源"
    return True, f"${tag} {n}个独立账号"


def enrich_onchain(http: Http, signals: List[dict], cfg: dict) -> List[dict]:
    """Attach Dex pair stats; try cashtag→mint when mint missing."""
    match_cfg = cfg.get("match") or {}
    min_liq = float(match_cfg.get("min_liq_usd") or 10000)
    min_vol = float(match_cfg.get("min_vol_1h") or 0)
    enriched = []
    cache: Dict[str, Optional[dict]] = {}
    q = cfg.get("_quota") or {}
    if q.get("enabled", True) and q.get("ds_batch_enrich", True):
        try:
            pre = http.prefetch_ds_tokens([s_.get("mint") for s_ in signals if s_.get("mint")],
                                          int(q.get("ds_batch_size") or 30))
            log.info("quota: ds batch prefetch %s", pre)
        except Exception as e:
            log.warning("quota: ds batch prefetch failed (fallback to single): %s", e)

    def pair_for(mint: str) -> Optional[dict]:
        if mint in cache:
            return cache[mint]
        cache[mint] = best_sol_pair(http, mint)
        return cache[mint]

    for sig in signals:
        mint = sig.get("mint")
        pair = None
        if mint:
            pair = pair_for(mint)
        max_mc = match_cfg.get("max_mc_usd")
        max_mc_f = float(max_mc) if max_mc is not None else None
        if not pair:
            for tag in sig.get("cashtags") or []:
                if not tag:
                    continue
                pair = search_symbol(http, tag, max_mc=max_mc_f)
                if pair:
                    mint = pair["mint"]
                    break
        if pair and max_mc_f is not None and pair.get("mc") and float(pair["mc"]) > max_mc_f:
            # mega-cap (e.g. official PUMP) — skip for meme heat track
            continue
        if not pair or not mint:
            # narrative-only: need high heat AND a cashtag (avoid idle KOL chatter)
            if (
                sig.get("source") in ("kol_inbox", "inbox")
                and float(sig.get("heat") or 0) >= float(cfg.get("min_heat_no_ca") or 200)
                and (sig.get("cashtags") or [])
                and not _no_ca_major(sig, cfg)
            ):
                ok_nc, why_nc = no_ca_ok(sig, signals, cfg.get("_root") or {})
                if not ok_nc:
                    log.info("tighten xheat_no_ca skip %s: %s", ",".join(sig.get("cashtags") or [])[:40], why_nc)
                    st_ = cfg.get("_stats")
                    if isinstance(st_, dict):
                        tighten.count(st_, [("xheat_no_ca", why_nc)])
                    continue
                enriched.append({**sig, "pair": None, "mint": None})
            continue
        if pair["liq"] is not None and pair["liq"] < min_liq:
            continue
        if pair.get("vol_1h") is not None and pair["vol_1h"] < min_vol:
            continue
        # bump heat with on-chain activity (reads of market attention)
        heat = float(sig.get("heat") or 0)
        vol = float(pair.get("vol_1h") or 0)
        heat += min(vol / 8000.0, 40.0)
        enriched.append({**sig, "mint": mint, "pair": pair, "heat": heat})
    return enriched


def dedupe_key(item: dict) -> str:
    mint = item.get("mint") or ""
    pid = item.get("post_id") or ""
    src = item.get("source") or ""
    if mint:
        return f"mint:{mint}"
    if pid:
        return f"post:{pid}"
    tags = ",".join(item.get("cashtags") or [])
    return f"{src}:{tags}:{hash(item.get('text') or '') % 10_000_000}"


def build_alert(item: dict) -> str:
    pair = item.get("pair") or {}
    sym = pair.get("symbol") or (
        (item.get("cashtags") or ["?"])[0] if item.get("cashtags") else "?"
    )
    handles = item.get("handles") or []
    handle_s = " ".join(f"@{h}" for h in handles[:3]) if handles else "—"
    src = item.get("source") or ""
    paid = src in ("dex_boost", "dex_profile")
    src_map = {
        "dex_boost": "Dex Boost（付费）",
        "dex_profile": "Dex 新资料（付费曝光）",
        "keyword": f"叙事关键词 {item.get('query') or ''}".strip(),
        "kol_inbox": "前排KOL",
        "inbox": "X帖",
    }
    src_label = src_map.get(src, src or "?")
    pm = item.get("metrics") or {}
    metrics_s = ""
    if pm:
        metrics_s = (
            f"互动: ❤{pm.get('like_count', 0)} 💬{pm.get('reply_count', 0)} "
            f"🔁{pm.get('retweet_count', 0)} 👁{pm.get('impression_count', 0)}"
        )
    tag = "【付费曝光】" if paid else "【X热】"
    lines = [
        f"{tag}${_tg_esc(sym)} | heat {float(item.get('heat') or 0):.0f} | {_tg_esc(handle_s)}",
        "",
    ]
    if item.get("mint"):
        lines.append(f"CA: {_tg_code(item['mint'])}")
    else:
        lines.append("CA: （帖内无合约，仅热度叙事）")
    lines.append(f"来源: {_tg_esc(src_label)}")
    if metrics_s:
        lines.append(metrics_s)
    if pair:
        lines.append(
            f"链上: MC {fmt_usd(pair.get('mc'))} / Liq {fmt_usd(pair.get('liq'))}{liqsum.pools_suffix(pair)} / "
            f"1hVol {fmt_usd(pair.get('vol_1h'))} / "
            f"买卖 {pair.get('buys_1h', 0)}/{pair.get('sells_1h', 0)}"
        )
    hg_note = item.get("hardgate_note") or ""
    if hg_note:
        lines.append(f"硬门槛: {_tg_esc(hg_note)}")
    excerpt = (item.get("text") or "").replace("\n", " ").strip()
    if excerpt:
        lines.append(f"摘要: {_tg_esc(excerpt[:180])}")
    link_bits = []
    if pair.get("pair_url"):
        link_bits.append(_tg_a(pair["pair_url"], "Dex"))
    if item.get("url"):
        link_bits.append(_tg_a(item["url"], "原帖/页"))
    if link_bits:
        lines.append("链接: " + " | ".join(link_bits))
    if paid:
        lines.append("⚠️ 付费曝光 · 非真人热度 · 已过硬门槛初筛 · 不替代严筛")
    else:
        lines.append("⚠️ 热度提醒 · 已过硬门槛初筛 · 不替代严筛")
    lines.append("交接: Susie核验讨论度/阅读量/帖子质量")
    return "\n".join(lines)


def _source_priority(src: str) -> int:
    """Lower = better. Prefer KOL inbox over paid dex boost/profile."""
    order = {"kol_inbox": 0, "inbox": 1, "keyword": 2, "dex_profile": 3, "dex_boost": 4}
    return order.get(src or "", 9)


def _min_heat_for(item: dict, cfg: dict) -> float:
    src = item.get("source") or ""
    if src == "kol_inbox":
        return float(cfg.get("min_heat_kol") or cfg.get("min_heat_score") or 40)
    if src == "dex_boost":
        return float(cfg.get("min_heat_dex_boost") or 200)
    if src == "dex_profile":
        return float(cfg.get("min_heat_dex_profile") or 150)
    return float(cfg.get("min_heat_score") or 55)


def run_round(http: Http, cfg_root: dict, *, dry: bool = False, force_push: bool = False) -> dict:
    cfg = cfg_root.get("x_heat") or {}
    liqsum.configure(cfg_root)
    if not cfg.get("enabled", True):
        log.info("x_heat disabled")
        return {"pushed": 0, "candidates": 0}

    st = load_state()
    st["round"] = int(st.get("round") or 0) + 1
    round_n = st["round"]
    callmeter.METER.round_n = round_n
    cleaned = 0
    try:
        cleaned = cleanup_stale_inbox(cfg)
    except Exception as e:
        log.warning("inbox cleanup error: %s", e)
    inbox_info = inbox_file_stats()
    touch_heartbeat(round_n, "round-start", inbox_info=inbox_info)
    try:
        maybe_alert_stale_inbox(http, cfg_root, st, {"inbox_files": inbox_info})
        save_state(st)
    except Exception as e:
        log.warning("inbox stale check error: %s", e)

    if not dry:
        try:
            flush_susie_outbox(http)
        except Exception as e:
            log.warning("outbox flush error: %s", e)
        try:
            flush_tg_outbox(http, os.environ.get("TELEGRAM_BOT_TOKEN") or "", st)
        except Exception as e:
            log.warning("tg outbox flush error: %s", e)

    drop_stats: dict = {}
    signals: List[dict] = []
    n_boost = n_prof = n_kw = 0
    if (cfg.get("sources") or {}).get("dex_boosts", True):
        b = collect_dex_boosts(http, cfg)
        n_boost = len(b)
        signals += b
    if (cfg.get("sources") or {}).get("dex_profiles", True):
        pr = collect_dex_profiles(http, cfg)
        n_prof = len(pr)
        signals += pr
    if (cfg.get("sources") or {}).get("dex_keyword_search", True):
        kw = collect_keyword_search(http, cfg)
        n_kw = len(kw)
        signals += kw
    else:
        kw = []
    inbox = collect_inbox(cfg, drop_stats=drop_stats)
    signals += inbox
    kw_posts = collect_keyword_posts(cfg)
    if kw_posts:
        attach_keyword_handles(kw, kw_posts)
        signals += kw_posts
        log.info("x_heat keyword posts=%d (handles filled from post authors)", len(kw_posts))
    log.info(
        "round %d raw signals=%d boost=%d profile=%d kw=%d inbox=%d | "
        "blocklist_drop=%s shill_drop=%s shill_dw=%s inbox_kept=%s | "
        "inbox_files=%s latest_age_min=%s cleaned=%s",
        round_n, len(signals), n_boost, n_prof, n_kw, len(inbox),
        drop_stats.get("kol_blocklist_drop", 0),
        drop_stats.get("ai_shill_drop", 0),
        drop_stats.get("ai_shill_downweight", 0),
        drop_stats.get("inbox_kept", 0),
        inbox_info.get("n_files"),
        (None if inbox_info.get("age_min") is None else round(float(inbox_info["age_min"]), 1)),
        cleaned,
    )

    t_stats: dict = {}
    enriched = enrich_onchain(http, signals, {**cfg, "_quota": cfg_root.get("quota") or {},
                                              "_root": cfg_root, "_stats": t_stats})
    n_enriched = len(enriched)
    kept = []
    heat_below = 0
    for e in enriched:
        if float(e.get("heat") or 0) >= _min_heat_for(e, cfg):
            kept.append(e)
        else:
            heat_below += 1
    enriched = kept
    t_stats["heat_below_min"] = heat_below
    t_stats["enriched_n"] = n_enriched

    filtered = []
    gen_skip = 0
    for e in enriched:
        sym = (e.get("pair") or {}).get("symbol") or ((e.get("cashtags") or [None])[0])
        if is_generic_symbol(sym, cfg_root):
            gen_skip += 1
            continue
        filtered.append(e)
    enriched = filtered

    if cfg.get("prefer_kol_inbox", True):
        enriched.sort(
            key=lambda e: (_source_priority(e.get("source") or ""), -float(e.get("heat") or 0))
        )
    else:
        enriched.sort(key=lambda e: float(e.get("heat") or 0), reverse=True)

    dedupe_h = float(cfg.get("dedupe_hours") or 12)
    seen = st.setdefault("seen", {})
    cutoff = now_ts() - dedupe_h * 3600
    seen = {k: v for k, v in seen.items() if float(v) >= cutoff}
    st["seen"] = seen

    max_alerts = int(cfg.get("max_alerts_per_round") or 2)
    max_paid = int(cfg.get("max_paid_alerts_per_round") or 1)
    push_tg = bool(cfg.get("push_tg", False)) or force_push
    push_susie = bool(cfg.get("push_susie_on_ca", True))
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or ""
    chat_id = int((cfg_root.get("telegram") or {}).get("chat_id") or 0)
    webhook = (
        os.environ.get("SUSIE_WEBHOOK_URL")
        or (cfg_root.get("susie_webhook_url") or "")
    ).strip()

    sym_cd = load_symbol_cooldown(cfg_root)
    pushed = 0
    pushed_x = 0
    pushed_paid = 0
    hg_veto = 0
    clone_skip = 0
    seen_dedupe = 0
    paid_cap_skip = 0
    x_cap_skip = 0
    samples = []
    kw_input = bool(kw_posts) or has_keyword_inbox_input(cfg)

    for item in enriched:
        src = item.get("source") or ""
        paid = src in ("dex_boost", "dex_profile")
        if paid and pushed_paid >= max_paid:
            paid_cap_skip += 1
            log.info("x_heat paid_cap skip src=%s mint=%s", src, (item.get("mint") or "")[:12])
            continue
        if (not paid) and pushed_x >= max_alerts:
            x_cap_skip += 1
            log.info("x_heat x_cap skip src=%s mint=%s", src, (item.get("mint") or "")[:12])
            continue
        if pushed_x >= max_alerts and pushed_paid >= max_paid:
            break

        key = dedupe_key(item)
        if key in seen:
            seen_dedupe += 1
            log.info("x_heat seen_dedupe skip key=%s src=%s mint=%s (12h)", key[:24], src, (item.get("mint") or "")[:12])
            continue

        pair = item.get("pair") or {}
        sym = pair.get("symbol") or ((item.get("cashtags") or [None])[0])
        mint = item.get("mint")

        if mint:
            nc_why = reliab.name_collision(sym, pair.get("name"), cfg_root)
            if nc_why:
                t_stats["name_collision_skip"] = t_stats.get("name_collision_skip", 0) + 1
                log.info("name_collision skip [X热] $%s %s: %s", sym, mint[:12], nc_why)
                seen[key] = now_ts()
                continue

        if mint and is_clone_cluster(sym_cd, cfg_root, sym, extra_mint=mint):
            sc = cfg_root.get("symbol_cooldown") or {}
            cut = now_ts() - float(sc.get("clone_window_hours") or 24) * 3600
            prior = {
                (e or {}).get("mint")
                for e in (sym_cd.get("by_symbol") or {}).get(_norm_sym(sym), [])
                if float((e or {}).get("ts") or 0) >= cut and (e or {}).get("mint")
            }
            prior.discard(mint)
            if prior and sc.get("clone_xheat_block", True):
                clone_skip += 1
                log.info("clone_cluster skip $%s mint=%s prior=%s (not seen; re-eval when window expires)",
                         sym, mint[:12], len(prior))
                # 时间窗口型否决：不写 12h seen，窗口过后下一轮可复评
                continue

        if mint:
            # 2026-11-16：CA 作者门槛（顶层 ≥8 独立作者/2h，成熟仍 ≥10；kol_inbox 3/5）
            try:
                import evolve72h as _e72
                ok_ag, why_ag, ag_info = _e72.xheat_author_gate(
                    mint, signals, cfg_root,
                    source=item.get("source"),
                    symbol=sym,
                    has_keyword_inbox_input=kw_input if (item.get("source") or "") == "keyword" else None,
                )
                if not ok_ag and why_ag == "keyword_no_input":
                    t_stats["author_gate_skip_no_input"] = int(t_stats.get("author_gate_skip_no_input") or 0) + 1
                    log.info("x_heat author_gate skip (no keyword inbox input) $%s %s: %s %s",
                             sym, mint[:12], why_ag, ag_info)
                    # do not mark seen — a later keyword fill should be allowed to re-evaluate
                    continue
                if not ok_ag:
                    hg_veto += 1  # reuse counter bucket for summary
                    stats_ag = t_stats.setdefault("author_gate_veto", 0)
                    t_stats["author_gate_veto"] = int(stats_ag) + 1
                    log.info("x_heat author_gate VETO $%s %s: %s %s (not seen; next round may re-eval)",
                             sym, mint[:12], why_ag, ag_info)
                    # 作者数不够是时间型否决：不写 12h seen，下一轮可复评。hardgate/撞名仍走 12h 去重。
                    continue
                item["author_gate"] = why_ag
                # optional score split (Susie nice-to-have)
                item["authors_n"] = ag_info.get("authors")
                item["authors_aged"] = ag_info.get("aged")
            except Exception as e:
                log.warning("x_heat author_gate error: %s", e)

            ok_hg, hg_detail = xheat_hardgate_ok(http, item, cfg_root, cfg)
            if not ok_hg:
                hg_veto += 1
                log.info("x_heat hardgate VETO $%s %s: %s", sym, mint[:12], hg_detail)
                seen[key] = now_ts()
                continue
            if hg_detail:
                item["hardgate_note"] = hg_detail
            # chips/bundle via tighten (tracks now include X热)
            try:
                import tighten as _tz
                row_x = {
                    "mc": pair.get("mc"), "liq": pair.get("liq"), "vol_1h": pair.get("vol_1h"),
                    "hg_holders": item.get("hg_holders"), "holders": item.get("holders"),
                }
                # attach holders from last hardgate if present on item
                t_f = _tz.for_track(row_x, cfg_root, "X热")
                if t_f:
                    _tz.count(t_stats, t_f)
                    log.info("tighten VETO [X热] $%s %s: %s", sym, mint[:12], _tz.fmt(t_f))
                    seen[key] = now_ts()
                    continue
            except Exception as e:
                log.warning("x_heat tighten error: %s", e)

        msg = build_alert(item)
        if mint:
            msg = alert_journal.annotate(msg, alert_journal.repeat_block(mint, {
                "mc": pair.get("mc"), "liq": pair.get("liq"), "holders": item.get("holders"),
                "vol_1h": pair.get("vol_1h"), "price": pair.get("price_usd"),
                "heat": item.get("heat"), "track": "付费曝光" if paid else "X热"}))
            msg = same_name.annotate_message(msg, http, symbol=sym, mint=mint, chain="solana", cfg=cfg_root)
        samples.append(msg)
        log.info(
            "candidate heat=%.0f src=%s mint=%s sym=%s paid=%s",
            float(item.get("heat") or 0),
            src,
            (mint or "")[:12],
            sym,
            paid,
        )
        if dry:
            log.info("DRY-RUN alert:\n%s", msg)
            seen[key] = now_ts()
            pushed += 1
            if paid:
                pushed_paid += 1
            else:
                pushed_x += 1
            continue
        if not push_tg:
            log.info("push_tg=false — log only")
            seen[key] = now_ts()
            pushed += 1
            if paid:
                pushed_paid += 1
            else:
                pushed_x += 1
            continue
        if not token or not chat_id:
            log.error("missing TELEGRAM_BOT_TOKEN or chat_id")
            break
        if send_telegram(http, token, chat_id, msg, key=key):
            pushed += 1
            if paid:
                pushed_paid += 1
            else:
                pushed_x += 1
            seen[key] = now_ts()
            track_cn = "付费曝光" if paid else "X热"
            log.info("pushed 【%s】 %s", track_cn, (mint or key)[:20])
            try:
                alert_journal.append_alert(
                    track=track_cn,
                    symbol=sym,
                    mint=mint,
                    mc=pair.get("mc"),
                    liq=pair.get("liq"),
                    vol_1h=pair.get("vol_1h"),
                    holders=item.get("holders"),
                    price=pair.get("price_usd"),
                    reason=f"heat={float(item.get('heat') or 0):.0f} src={src}",
                    tg_ok=True,
                    extra={"x_source": src, "heat": item.get("heat")},
                )
            except Exception:
                pass
            if mint and sym:
                try:
                    s = _norm_sym(sym)
                    sym_cd.setdefault("by_symbol", {}).setdefault(s, []).append(
                        {
                            "mint": mint,
                            "ts": now_ts(),
                            "track": track_cn,
                            "score": float(item.get("heat") or 0),
                        }
                    )
                    sym_cd.setdefault("recent_mints", {})[mint] = now_ts()
                    save_symbol_cooldown(cfg_root, sym_cd)
                except Exception as e:
                    log.warning("symbol_cooldown save failed: %s", e)
            if push_susie and webhook and mint and not paid:
                payload = {
                    "track": "X热",
                    "source": "x_heat",
                    "mint": mint,
                    "symbol": sym,
                    "heat_score": item.get("heat"),
                    "x_source": src,
                    "handles": item.get("handles"),
                    "metrics": item.get("metrics"),
                    "text": (item.get("text") or "")[:400],
                    "pair_url": pair.get("pair_url"),
                    "post_url": item.get("url"),
                    "note": "热度轨提醒；硬门槛已在初筛判定；请核验讨论度/阅读量/帖子质量",
                    "bj": bj_now(),
                }
                ok = post_susie(http, webhook, payload)
                log.info("Susie webhook %s for %s", "ok" if ok else "fail", mint[:12])
        else:
            log.warning("TG send failed")

    st["seen"] = seen
    st["last_bj"] = bj_now()
    st["last_candidates"] = len(enriched)
    st["last_pushed"] = pushed
    save_state(st)
    log.info(
        "round %d done pushed=%d (x=%d paid=%d) candidates=%d generic_skip=%d "
        "hg_veto=%d clone_skip=%d blocklist_drop=%s shill_drop=%s",
        round_n,
        pushed,
        pushed_x,
        pushed_paid,
        len(enriched),
        gen_skip,
        hg_veto,
        clone_skip,
        drop_stats.get("kol_blocklist_drop", 0),
        drop_stats.get("ai_shill_drop", 0),
    )
    log.info(
        "x_heat funnel: enriched=%d heat_below=%d heat_keep=%d generic_skip=%d "
        "seen_dedupe=%d paid_cap=%d x_cap=%d author_veto=%s name_collision=%d "
        "clone_skip=%d hg_veto=%d tighten=%s pushed=%d inbox_files=%s age_min=%s",
        t_stats.get("enriched_n", 0),
        heat_below,
        int(t_stats.get('enriched_n', 0)) - int(t_stats.get('heat_below_min', 0)),
        gen_skip,
        seen_dedupe,
        paid_cap_skip,
        x_cap_skip,
        t_stats.get("author_gate_veto", 0),
        t_stats.get("name_collision_skip", 0),
        clone_skip,
        hg_veto,
        (t_stats.get("tighten") or {}),
        pushed,
        inbox_info.get("n_files"),
        (None if inbox_info.get("age_min") is None else round(float(inbox_info["age_min"]), 1)),
    )
    touch_heartbeat(round_n, f"done pushed={pushed}", inbox_info=inbox_info)
    try:
        import lux_feed
        lux_feed.touch_scan()
    except Exception:
        pass
    return {
        "pushed": pushed,
        "pushed_x": pushed_x,
        "pushed_paid": pushed_paid,
        "candidates": len(enriched),
        "raw": len(signals),
        "hg_veto": hg_veto,
        "clone_skip": clone_skip,
        "generic_skip": gen_skip,
        "seen_dedupe": seen_dedupe,
        "heat_below_min": t_stats.get("heat_below_min", 0),
        "paid_cap_skip": paid_cap_skip,
        "x_cap_skip": x_cap_skip,
        "author_gate_veto": t_stats.get("author_gate_veto", 0),
        "tighten": t_stats.get("tighten") or {},
        "name_collision_skip": t_stats.get("name_collision_skip", 0),
        "drop_stats": drop_stats,
        "samples": samples,
        "round": round_n,
    }


def _q_begin(cfg_root: dict) -> None:
    q = cfg_root.get("quota") or {}
    to = float(q.get("x_heat_round_timeout_s") or 0)
    callmeter.METER.begin_round(0, (now_ts() + to) if to > 0 else None)
    try:
        same_name.begin_round()
    except Exception:
        pass


def _q_end(stats: Optional[dict]) -> None:
    try:
        rep = callmeter.METER.end_round({"pushes": (stats or {}).get("pushed"),
                                         "candidates": (stats or {}).get("candidates"),
                                         "tighten": (stats or {}).get("tighten"),
                                         "name_collision_skip": (stats or {}).get("name_collision_skip", 0)})
        notes = callmeter.METER.guard_notes()
        log.info("quota: round %s calls=%d cache_hits=%d skips=%d by_svc=%s%s", rep["round"], rep["calls_total"],
                 rep["hits_total"], rep["skips_total"], rep["calls"], (" | " + " / ".join(notes)) if notes else "")
        callmeter.METER.deadline = None
    except Exception as e:
        log.warning("quota: round report failed: %s", e)


def main() -> int:
    ap = argparse.ArgumentParser(description="X heat sidecar for scan-bot")
    ap.add_argument("--once", action="store_true", help="single round then exit")
    ap.add_argument("--dry-run", action="store_true", help="no TG / no Susie")
    ap.add_argument("--test", action="store_true", help="send one TG connectivity ping")
    ap.add_argument(
        "--force-push",
        action="store_true",
        help="override push_tg=false for this run (still respects max_alerts)",
    )
    args = ap.parse_args()

    cfg_root = load_cfg()
    xcfg = cfg_root.get("x_heat") or {}
    callmeter.configure(cfg_root, "x_heat")
    http = Http(
        timeout=float((cfg_root.get("scan") or {}).get("request_timeout") or 20),
        sleep_s=0.3,
    )

    if args.test:
        token = os.environ.get("TELEGRAM_BOT_TOKEN") or ""
        chat_id = int((cfg_root.get("telegram") or {}).get("chat_id") or 0)
        msg = f"【测试】X热旁路连通 · 北京时间 {bj_now()} · push_tg={xcfg.get('push_tg')}"
        ok = send_telegram(http, token, chat_id, msg) if token and chat_id else False
        print("test", "ok" if ok else "fail")
        return 0 if ok else 1

    # 单实例锁（--test 不占）
    acquire_instance_lock()
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    touch_heartbeat(0, "start")

    interval = int(xcfg.get("interval_seconds") or 300)
    if args.once:
        _q_begin(cfg_root)
        stats = run_round(http, cfg_root, dry=args.dry_run, force_push=args.force_push)
        _q_end(stats)
        print(json.dumps({k: v for k, v in stats.items() if k != "samples"}, ensure_ascii=False))
        if stats.get("samples"):
            print("--- sample ---")
            print(stats["samples"][0])
        return 0

    log.info("x_heat loop start interval=%ss push_tg=%s", interval, xcfg.get("push_tg"))
    while True:
        try:
            cfg_root = load_cfg()  # hot reload
            xcfg = cfg_root.get("x_heat") or {}
            if not xcfg.get("enabled", True):
                log.info("disabled; sleep")
                time.sleep(60)
                continue
            callmeter.configure(cfg_root, "x_heat")  # hot reload quota section
            _q_begin(cfg_root)
            rs = None
            try:
                rs = run_round(http, cfg_root, dry=False, force_push=False)
            finally:
                _q_end(rs)
            interval = int(xcfg.get("interval_seconds") or 300)
        except Exception as e:
            log.exception("round crash: %s", e)
            touch_heartbeat(0, f"crash:{e}")
        if wall_sleep(interval):
            log.warning("box resume detected during sleep — run next round now")



def wall_sleep(seconds: float, chunk: float = 5.0, jump_s: float = 60.0) -> bool:
    """2026-10-30 uptime: 按墙钟分段睡；box 休眠恢复（墙钟跳变 > jump_s）立即返回 True，马上补跑一轮。
    time.sleep 走单调时钟，休眠期间不计时，恢复后还会把剩余几分钟睡完。"""
    end = time.time() + max(0.0, seconds)
    while True:
        left = end - time.time()
        if left <= 0:
            return False
        t1 = time.time()
        time.sleep(min(chunk, left))
        if time.time() - t1 > chunk + jump_s:
            return True

if __name__ == "__main__":
    raise SystemExit(main())
