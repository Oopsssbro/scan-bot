#!/usr/bin/env python3
"""Solana (+ optional Robinhood/RH) meme scan-bot: hard-rule filter → Telegram (+ optional Susie webhook). No Grok."""

from __future__ import annotations

import fcntl
import html
import json
import logging
import os
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import requests
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hardgate  # noqa: E402  零成本硬门槛一票否决
import alert_journal  # noqa: E402  TG 预警结构化日记
import tg_fold  # noqa: E402  无CA运维面板（固定消息 edit）
import callmeter  # noqa: E402  外呼计量/缓存/熔断/每轮预算（零 Grok）
import reliab  # noqa: E402  限流/TG 重发/撞名（2026-10-28）
import tighten  # noqa: E402  收紧门槛（2026-10-28，可逐条关）
import liqsum  # noqa: E402  全池流动性合计（2026-11-04）
import breakout  # noqa: E402  【突破重检】观察名单（2026-11-04）
import same_name  # noqa: E402  同名他链 CA 标注（2026-11-03）
import candidate_trace  # noqa: E402  候选追踪日志（2026-11-04 missfix）
try:
    import meme_watch  # noqa: E402  【MEME盯盘】RH-chain；零 Grok
except Exception as _mw_e:  # never break main scan
    meme_watch = None  # type: ignore

try:
    import wallet_watch  # noqa: E402  【聪明钱】白名单买入；默认 disabled
except Exception as _ww_e:  # never break main scan
    wallet_watch = None  # type: ignore

try:
    import rh_scan  # noqa: E402  【RH】Robinhood 链扫轨；零 Grok
except Exception as _rh_e:  # never break main scan
    rh_scan = None  # type: ignore
    import logging as _logging
    _logging.getLogger("scan-bot").warning("rh_scan import failed: %s", _rh_e)

try:
    import smart_money
except Exception as _e:  # never break main scan
    smart_money = None

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.yaml"
SEEN_PATH = BASE_DIR / "seen.json"
LOG_PATH = BASE_DIR / "scanner.log"
PID_PATH = BASE_DIR / "scanner.pid"
VIRAL_SIGHTINGS_PATH = BASE_DIR / "viral_sightings.json"
HEARTBEAT_PATH = BASE_DIR / "heartbeat"
SUSIE_OUTBOX_PATH = BASE_DIR / "susie_outbox.jsonl"
FAILED_SUMMARY_PATH = BASE_DIR / "failed_summaries.jsonl"
TG_POST_TIMEOUT = 45.0
SUSIE_POST_TIMEOUT = (10.0, 90.0)  # (connect, read)：webhook 偶发慢响应，读超时放宽到 90s
HOTLIST_STATE_PATH = BASE_DIR / "hotlist_state.json"
LOCK_PATH = BASE_DIR / "scanner.lock"
_LOCK_FH = None  # keep flock alive for process lifetime
SYMBOL_COOLDOWN_PATH = BASE_DIR / "symbol_cooldown.json"
BJ_TZ = timezone(timedelta(hours=8))

DS_TOKENS = "https://api.dexscreener.com/latest/dex/tokens/{}"
DS_PROFILES = "https://api.dexscreener.com/token-profiles/latest/v1"
DS_BOOSTS = "https://api.dexscreener.com/token-boosts/top/v1"
DS_BOOSTS_LATEST = "https://api.dexscreener.com/token-boosts/latest/v1"
GT_POOLS = "https://api.geckoterminal.com/api/v2/networks/solana/pools"
GT_NEW = "https://api.geckoterminal.com/api/v2/networks/solana/new_pools"
GT_TREND = "https://api.geckoterminal.com/api/v2/networks/solana/trending_pools"
RUGCHECK = "https://api.rugcheck.xyz/v1/tokens/{}/report"
SPL_TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
CACHEABLE_TOKEN_PROGRAMS = {SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM}
# 只含元数据扩展（pump.fun Token-2022 标配）= 不影响转账/权限；出现 transferFee/transferHook/permanentDelegate/
# pausable/defaultAccountState 等任何其他扩展 → 不缓存，每轮重查
SAFE_IMMUTABLE_EXTENSIONS = {"metadataPointer", "tokenMetadata"}
TG_API = "https://api.telegram.org/BOT_TOKEN/"

def _tg_esc(s: Any) -> str:
    return html.escape(str(s), quote=False)


def _tg_code(s: Any) -> str:
    return f"<code>{html.escape(str(s), quote=False)}</code>"


def _tg_a(url: Any, label: str) -> str:
    u = str(url or "").strip()
    if not u:
        return _tg_esc(label)
    return f'<a href="{html.escape(u, quote=True)}">{_tg_esc(label)}</a>'


def _setup_logging() -> logging.Logger:
    logger = logging.getLogger("scan-bot")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    # Prefer a single sink to avoid double lines when nohup redirects stdout→scanner.log
    if sys.stdout.isatty():
        fh = logging.FileHandler(LOG_PATH, encoding="utf-8")
        fh.setFormatter(fmt)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(fh)
        logger.addHandler(sh)
    else:
        # daemon / nohup: only stdout (already redirected to scanner.log by start.sh)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(sh)
    logger.propagate = False
    return logger


log = _setup_logging()


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)



def acquire_instance_lock(lock_path: Path = LOCK_PATH):
    """Exclusive flock; hold for process lifetime. Prevents dual-open double-push."""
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
        log.error("another scanner instance holds %s (pid_file=%s); exit — waiting", lock_path.name, other or "?")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        log.info("acquired %s after wait (prev pid_file=%s)", lock_path.name, other or "?")
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    _LOCK_FH = fh  # MUST keep reference or GC releases flock
    return fh


def _norm_sym(sym: Any) -> str:
    """Normalize ticker for cooldown/clone: strip $ / spaces / punctuation (GTA VI ≡ GTAVI)."""
    try:
        import evolve72h
        return evolve72h.norm_sym(sym)
    except Exception:
        import re as _re
        return _re.sub(r"[^A-Z0-9]", "", str(sym or "").strip().lstrip("$").upper())


def is_generic_symbol(sym: Any, cfg: dict) -> bool:
    s = _norm_sym(sym)
    if not s:
        return False
    generics = {_norm_sym(x) for x in (cfg.get("generic_symbols") or [])}
    return s in generics


def load_symbol_cooldown(cfg: dict) -> dict:
    sc = cfg.get("symbol_cooldown") or {}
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


def save_symbol_cooldown(cfg: dict, st: dict) -> None:
    sc = cfg.get("symbol_cooldown") or {}
    path = BASE_DIR / str(sc.get("state_file") or "symbol_cooldown.json")
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def prune_symbol_cooldown(st: dict, cfg: dict) -> None:
    sc = cfg.get("symbol_cooldown") or {}
    win = max(float(sc.get("hours") or 6), float(sc.get("clone_window_hours") or 24)) * 3600
    cut = now_ts() - win
    by = st.setdefault("by_symbol", {})
    for sym in list(by.keys()):
        entries = [e for e in (by.get(sym) or []) if float((e or {}).get("ts") or 0) >= cut]
        if entries:
            by[sym] = entries
        else:
            by.pop(sym, None)
    rm = st.setdefault("recent_mints", {})
    for m in [k for k, v in rm.items() if float(v or 0) < cut]:
        rm.pop(m, None)


def record_symbol_push(st: dict, sym: Any, mint: str, track: str, score: float = 0.0) -> None:
    s = _norm_sym(sym)
    if not s or not mint:
        return
    st.setdefault("by_symbol", {}).setdefault(s, []).append(
        {"mint": mint, "ts": now_ts(), "track": track, "score": float(score or 0)}
    )
    st.setdefault("recent_mints", {})[mint] = now_ts()


def symbol_cooldown_blocks(st: dict, cfg: dict, sym: Any, mint: str, score: float = 0.0) -> Tuple[bool, str]:
    """同 symbol N 小时内已推过其他 mint → 拦；若本 mint 分数更高则放行并记 note。"""
    sc = cfg.get("symbol_cooldown") or {}
    if not sc.get("enabled", True):
        return False, ""
    s = _norm_sym(sym)
    if not s:
        return False, ""
    hours = float(sc.get("hours") or 6)
    cut = now_ts() - hours * 3600
    entries = [e for e in (st.get("by_symbol") or {}).get(s, []) if float((e or {}).get("ts") or 0) >= cut]
    if not entries:
        return False, ""
    # already pushed this exact mint recently → let seen.json handle
    if any((e or {}).get("mint") == mint for e in entries):
        return False, ""
    best_score = max(float((e or {}).get("score") or 0) for e in entries)
    if score > best_score + 1e-6:
        return False, f"同名冷却破纪录(score {score:.1f}>{best_score:.1f})"
    other = (entries[-1] or {}).get("mint") or "?"
    return True, f"同名冷却{_norm_sym(s)} {hours:g}h内已推 {str(other)[:8]}…"


def clone_cluster_count(st: dict, cfg: dict, sym: Any) -> int:
    sc = cfg.get("symbol_cooldown") or {}
    s = _norm_sym(sym)
    if not s:
        return 0
    cut = now_ts() - float(sc.get("clone_window_hours") or 24) * 3600
    mints = {(e or {}).get("mint") for e in (st.get("by_symbol") or {}).get(s, [])
             if float((e or {}).get("ts") or 0) >= cut and (e or {}).get("mint")}
    # also count viral sightings-like recent distinct via by_symbol only
    return len(mints)


def is_clone_cluster(st: dict, cfg: dict, sym: Any, extra_mints: Optional[Set[str]] = None) -> bool:
    sc = cfg.get("symbol_cooldown") or {}
    s = _norm_sym(sym)
    if not s:
        return False
    cut = now_ts() - float(sc.get("clone_window_hours") or 24) * 3600
    mints = {(e or {}).get("mint") for e in (st.get("by_symbol") or {}).get(s, [])
             if float((e or {}).get("ts") or 0) >= cut and (e or {}).get("mint")}
    if extra_mints:
        mints |= set(extra_mints)
    return len(mints) >= int(sc.get("clone_min_mints") or 2)


def load_seen() -> dict:
    if not SEEN_PATH.exists():
        return {}
    try:
        with open(SEEN_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log.warning("seen.json load failed: %s", e)
        return {}


def save_seen(seen: dict) -> None:
    tmp = SEEN_PATH.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(seen, f, ensure_ascii=False, indent=2)
    tmp.replace(SEEN_PATH)


_TG_TOKEN_RE = __import__("re").compile(r"/bot[0-9]+:[A-Za-z0-9_-]+")


def _redact(url: str) -> str:
    """日志里不落 TG bot token。"""
    return _TG_TOKEN_RE.sub("/bot***", str(url or ""))


DS_TOKENS_BATCH = "https://api.dexscreener.com/tokens/v1/solana/{}"


IDLE_RESET_S = 120.0  # 两次外呼间隔超过此值 → 重建连接（2026-10-28 稳定性）


class Http:
    """All outbound HTTP goes through callmeter.METER (计量 + TTL 缓存 + 熔断 + 每轮预算 + deadline)."""

    def __init__(self, timeout: float, sleep_s: float):
        self._ua = "scan-bot/1.0 (+local; solana-meme-filter)"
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

    def get(self, url: str, **kwargs) -> Optional[Any]:
        def do():
            time.sleep(self.sleep_s)
            self._pre()
            try:
                return self.s.get(url, timeout=self.timeout, **kwargs)
            except Exception as e:
                log.warning("GET fail %s: %s", _redact(url)[:100], e)
                raise

        def parse(r):
            n = len(r.content or b"")
            if r.status_code == 429:
                log.warning("429 %s — backoff", _redact(url)[:80])
                if "geckoterminal" not in url:  # GT：由 callmeter 共享冷却（Retry-After/指数退避）处理，不在此空等
                    time.sleep(3)
                return 429, False, None, n, "429"
            if r.status_code >= 400:
                log.warning("HTTP %s %s", r.status_code, _redact(url)[:100])
                return r.status_code, False, None, n, f"HTTP {r.status_code}"
            try:
                return r.status_code, True, r.json(), n, ""
            except Exception as e:
                log.warning("GET fail %s: %s", _redact(url)[:100], e)
                return r.status_code, False, None, n, "bad_json"

        key = url if not kwargs else url + "|" + json.dumps(kwargs, sort_keys=True, default=str)
        return callmeter.METER.call("GET", url, do, cache_key=key, parse=parse)

    def post_json(
        self,
        url: str,
        payload: dict,
        headers: Optional[dict] = None,
        timeout: Optional[float] = None,
    ) -> Optional[Any]:
        h = {"Content-Type": "application/json"}
        if headers:
            h.update(headers)
        to = self.timeout if timeout is None else timeout

        def do():
            time.sleep(self.sleep_s)
            self._pre()
            try:
                return self.s.post(url, json=payload, headers=h, timeout=to)
            except Exception as e:
                log.warning("POST fail %s: %s", _redact(url)[:100], e)
                raise

        def parse(r):
            n = len(r.content or b"")
            if r.status_code >= 400:
                log.warning("POST %s → %s %s", _redact(url)[:100], r.status_code, r.text[:200])
                return r.status_code, False, None, n, f"HTTP {r.status_code}"
            try:
                return r.status_code, True, r.json(), n, ""
            except Exception:
                return r.status_code, True, {"ok": True, "text": r.text[:200]}, n, ""

        return callmeter.METER.call("POST", url, do, parse=parse, use_cache=False)

    def prefetch_ds_tokens(self, mints: List[str], batch_size: int = 30) -> dict:
        """合并查询：DexScreener /tokens/v1 一次最多 30 个 CA，结果按 mint 预灌进 TTL 缓存，
        之后 enrich_dexscreener 的单查 URL 直接命中缓存。只缓存 baseToken==mint 的结果；
        批量里没有的 CA 不缓存 → 照旧单查（行为不变）。"""
        st = {"batches": 0, "seeded": 0, "fallback": 0}
        if not mints or callmeter.METER.ttl_for("ds_token") <= 0:
            st["fallback"] = len(mints or [])
            return st
        uniq = list(dict.fromkeys(m for m in mints if m))
        for i in range(0, len(uniq), max(1, int(batch_size))):
            chunk = uniq[i:i + max(1, int(batch_size))]
            data = self.get(DS_TOKENS_BATCH.format(",".join(chunk)))
            st["batches"] += 1
            grouped = callmeter.ds_group_batch(data, chunk)
            for m in chunk:
                if grouped.get(m):
                    callmeter.METER.put(DS_TOKENS.format(m), {"pairs": grouped[m]}, "ds_token")
                    st["seeded"] += 1
                else:
                    st["fallback"] += 1
        return st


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


def fmt_age(hours: Optional[float]) -> str:
    if hours is None:
        return "N/A"
    if hours < 1:
        return f"{hours*60:.0f}m"
    return f"{hours:.1f}h"


def now_ts() -> float:
    return time.time()


def _src_add(src_lists: Optional[Dict[str, List[str]]], src: str, m: str) -> None:
    """记录 mint 出现在哪个源（同源去重；跨源都记）。src 去掉「(缓存)」后缀。"""
    if src_lists is None:
        return
    lst = src_lists.setdefault(src.replace("(缓存)", ""), [])
    if m not in lst:
        lst.append(m)


def collect_mints(http: Http, cfg: dict, stats: Optional[dict] = None,
                  src_lists: Optional[Dict[str, List[str]]] = None) -> List[str]:
    ignore = set(cfg.get("ignore_mints") or [])
    mints: List[str] = []
    seen: Set[str] = set()

    def add(m: Optional[str], src: str = "?") -> None:
        if not m or m in ignore:
            return
        if len(m) < 32:
            return
        _src_add(src_lists, src, m)
        if m in seen:
            return
        seen.add(m)
        mints.append(m)

    failed: List[str] = []

    def fail(src: str) -> None:
        if src not in failed:
            failed.append(src)

    # GeckoTerminal new pools
    for page in (1, 2):
        data = http.get(f"{GT_NEW}?page={page}")
        if not data:
            fail("GeckoTerminal")
            break
        for item in data.get("data") or []:
            try:
                bid = item["relationships"]["base_token"]["data"]["id"]
                mint = bid.replace("solana_", "")
                add(mint, "gt_new")
            except Exception:
                continue

    # GeckoTerminal trending 5m
    data = http.get(f"{GT_TREND}?duration=5m")
    if not data:
        fail("GeckoTerminal")
    if data:
        for item in data.get("data") or []:
            try:
                bid = item["relationships"]["base_token"]["data"]["id"]
                mint = bid.replace("solana_", "")
                add(mint, "gt_trend_5m")
            except Exception:
                continue

    # DexScreener latest profiles + boosts (SOL only)
    for url, dsrc in ((DS_PROFILES, "dex_profiles"), (DS_BOOSTS, "dex_boost_top")):
        data = http.get(url)
        if not isinstance(data, list):
            fail("DexScreener")
            continue
        for item in data:
            if item.get("chainId") != "solana":
                continue
            add(item.get("tokenAddress"), dsrc)

    max_c = int(cfg.get("scan", {}).get("max_candidates_per_round", 80))
    log.info("collected %d unique mints (cap %d) failed=%s", len(mints), max_c, failed or "-")
    if stats is not None:
        stats["collected"] = len(mints)
        stats["failed_sources"] = failed
        stats["cap"] = max_c
    # cap is applied by caller after known-skip
    return mints


def enrich_dexscreener(http: Http, mint: str) -> Optional[dict]:
    data = http.get(DS_TOKENS.format(mint))
    if not data:
        return None
    pairs = data.get("pairs") or []
    sol_pairs = [p for p in pairs if p.get("chainId") == "solana"]
    if not sol_pairs:
        return None

    def score(p: dict) -> float:
        liq = (p.get("liquidity") or {}).get("usd") or 0
        return float(liq)

    # 只使用 baseToken==mint 的池。没有任何计价池时返回 None，禁止拿对手币的 MC/成交量做门槛。
    base_pairs = [c for c in sol_pairs if (c.get("baseToken") or {}).get("address") == mint]
    if not base_pairs:
        return None
    p = max(base_pairs, key=score)
    base = p.get("baseToken") or {}

    created = p.get("pairCreatedAt")
    age_h = None
    if created:
        try:
            age_h = max(0.0, (now_ts() * 1000 - float(created)) / 3600000.0)
        except Exception:
            age_h = None

    vol = p.get("volume") or {}
    txns = p.get("txns") or {}
    m5 = txns.get("m5") or {}
    h1 = txns.get("h1") or {}
    buys_1h = float(h1.get("buys") or 0)
    sells_1h = float(h1.get("sells") or 0)
    buys_5m = float(m5.get("buys") or 0)
    sells_5m = float(m5.get("sells") or 0)
    bs = (buys_1h / sells_1h) if sells_1h > 0 else (99.0 if buys_1h > 0 else 0.0)

    mc = p.get("marketCap")
    if mc is None:
        mc = p.get("fdv")
    liq = (p.get("liquidity") or {}).get("usd")

    dex_id = (p.get("dexId") or "").lower()
    platform = dex_id
    if "pump" in dex_id:
        platform = "pump"
    elif "raydium" in dex_id:
        platform = "raydium"
    elif "meteora" in dex_id:
        platform = "meteora"
    elif "orca" in dex_id:
        platform = "orca"

    pc = p.get("priceChange") or {}
    def _pct(key: str) -> Optional[float]:
        v = pc.get(key)
        if v is None:
            return None
        try:
            return float(v)
        except Exception:
            return None

    row = {
        "mint": mint,
        "symbol": base.get("symbol") or "?",
        "name": base.get("name") or "?",
        "dexId": dex_id,
        "platform": platform,
        "pair_url": p.get("url") or f"https://dexscreener.com/solana/{mint}",
        "pair_address": p.get("pairAddress"),
        "mc": float(mc) if mc is not None else None,
        "liq": float(liq) if liq is not None else None,
        "vol_1h": float(vol.get("h1") or 0),
        "vol_5m": float(vol.get("m5") or 0),
        "vol_6h": float(vol.get("h6") or 0),
        "vol_24h": float(vol.get("h24") or 0),
        "buys_1h": buys_1h,
        "sells_1h": sells_1h,
        "buys_5m": buys_5m,
        "sells_5m": sells_5m,
        "buys_sells": bs,
        "txns_1h": buys_1h + sells_1h,
        "age_h": age_h,
        "pairCreatedAt": created,
        "chg_h1": _pct("h1"),
        "chg_h6": _pct("h6"),
        "chg_h24": _pct("h24"),
        "price_usd": p.get("priceUsd"),
    }
    # 2026-11-04：流动性 = 同链 base==mint 全部 pair 合计（liquidity.sum_all_pools；主池仍定价/成交）
    return liqsum.apply(row, sol_pairs, mint, "solana")


def liq_disp(row: dict) -> str:
    """TG 展示流动性：合计 + 「(N池)」。"""
    return fmt_usd(row.get("liq")) + liqsum.pools_suffix(row)


def check_rpc_authorities(http: Http, rpc: str, mint: str) -> dict:
    """Return mintAuthority, freezeAuthority, transfer_fee_pct (or None)."""
    out = {
        "mintAuthority": "unknown",
        "freezeAuthority": "unknown",
        "transfer_fee_pct": None,
        "token_program": None,
    }
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getAccountInfo",
        "params": [mint, {"encoding": "jsonParsed"}],
    }
    # 权限已放弃(None)在 Solana 上不可逆；经典 SPL Token（无 Token-2022 扩展/转账税）→ 结果可安全缓存
    ckey = "rpc_immutable:" + mint
    ttl_imm = callmeter.METER.ttl_for("rpc_immutable")
    if ttl_imm > 0:
        hit = callmeter.METER.cache.get(ckey)
        if hit is not callmeter.MISS:
            callmeter.METER.record(svc="solana_rpc", ep="rpc", method="POST", status=200, ok=True, cache="hit")
            return hit
    try:
        data = http.post_json(rpc, payload)
        if not isinstance(data, dict):
            log.warning("RPC fail/skip for %s", mint[:8])
            return out
        val = (data.get("result") or {}).get("value")
        if not val:
            return out
        out["token_program"] = val.get("owner")
        parsed = (val.get("data") or {}).get("parsed") or {}
        info = parsed.get("info") or {}
        out["mintAuthority"] = info.get("mintAuthority")  # None is OK (revoked)
        out["freezeAuthority"] = info.get("freezeAuthority")
        # Token-2022 transfer fee
        for ext in info.get("extensions") or []:
            if ext.get("extension") == "transferFeeConfig":
                st = ext.get("state") or {}
                newer = st.get("newerTransferFee") or st.get("olderTransferFee") or {}
                bps = newer.get("transferFeeBasisPoints")
                if bps is not None:
                    out["transfer_fee_pct"] = float(bps) / 100.0
        exts = {str((e or {}).get("extension")) for e in (info.get("extensions") or [])}
        if (ttl_imm > 0 and out["mintAuthority"] is None and out["freezeAuthority"] is None
                and out["transfer_fee_pct"] is None and out["token_program"] in CACHEABLE_TOKEN_PROGRAMS
                and exts <= SAFE_IMMUTABLE_EXTENSIONS):
            callmeter.METER.cache.set(ckey, out, ttl_imm)
        return out
    except Exception as e:
        log.warning("RPC fail %s: %s", mint[:8], e)
        return out


def rugcheck_report(http: Http, mint: str, *, retries: int = 2, backoff_s: float = 1.5) -> Optional[dict]:
    """Fetch RugCheck report. Retry up to ``retries`` times on miss; never fabricate a pass."""
    data = None
    attempts = max(0, int(retries)) + 1
    for i in range(attempts):
        data = http.get(RUGCHECK.format(mint))
        if isinstance(data, dict):
            break
        if i + 1 < attempts:
            time.sleep(float(backoff_s) * (i + 1))
    if not isinstance(data, dict):
        return None
    risks = data.get("risks") or []
    critical = [r for r in risks if str(r.get("level", "")).lower() == "critical"]
    top = data.get("topHolders") or []
    # Exclude LP/pool-like: owners that look like pool accounts — heuristic:
    # rugcheck topHolders often include pool; we sum pct of top10 non-insider if possible
    # Spec: top10 非池地址合计 — skip holder whose owner == markets pool address
    market_addrs = set()
    for m in data.get("markets") or []:
        for k in ("pubkey", "market", "lp", "liquidityA", "liquidityB", "pool"):
            v = m.get(k) if isinstance(m, dict) else None
            if isinstance(v, str):
                market_addrs.add(v)
            if isinstance(v, dict):
                for kk in ("pubkey", "address", "id"):
                    if v.get(kk):
                        market_addrs.add(v[kk])
        if isinstance(m, dict) and m.get("pubkey"):
            market_addrs.add(m["pubkey"])

    top10_pct = 0.0
    counted = 0
    for h in top[:15]:
        addr = h.get("address") or ""
        owner = h.get("owner") or ""
        if addr in market_addrs or owner in market_addrs:
            continue
        # also skip if pct insanely is the bonding curve / pool itself (>50% single often pool on pump)
        top10_pct += float(h.get("pct") or 0)
        counted += 1
        if counted >= 10:
            break

    # LP burn/lock from markets if present
    lp_status = "未知"
    lp_locked_pct = None  # None = unreadable
    try:
        locked = 0.0
        found = False
        for m in data.get("markets") or []:
            # rugcheck sometimes has lp.lpLockedPct
            lp = m.get("lp") if isinstance(m, dict) else None
            if isinstance(lp, dict):
                pct = lp.get("lpLockedPct") or lp.get("baseLockedPct")
                if pct is not None:
                    locked = max(locked, float(pct))
                    found = True
        if found:
            lp_locked_pct = locked
            lp_status = f"locked {locked:.0f}%"
    except Exception:
        lp_locked_pct = None

    # Also use freeze/mint from report as fallback
    return {
        "score_normalised": data.get("score_normalised"),
        "score": data.get("score"),
        "critical": critical,
        "risks": risks,
        "holders": data.get("totalHolders"),
        "top10_pct": top10_pct if counted > 0 else None,
        "mintAuthority": data.get("mintAuthority"),
        "freezeAuthority": data.get("freezeAuthority"),
        "lp_status": lp_status,
        "lp_locked_pct": lp_locked_pct,
        "rugged": data.get("rugged"),
        "creator": data.get("creator"),
        "raw_ok": True,
        "raw": data,  # hardgate 用（topHolders/knownAccounts/graphInsidersDetected）
    }


def passes_aggressive(row: dict, cfg: dict) -> Tuple[bool, str]:
    a = cfg["aggressive"]
    age = row.get("age_h")
    mc = row.get("mc")
    liq = row.get("liq")
    if age is None or mc is None or liq is None:
        return False, "缺 age/mc/liq"
    if not (a["age_hours_min"] <= age <= a["age_hours_max"]):
        return False, f"年龄{age:.2f}h"
    if not (a["mc_min"] <= mc <= a["mc_max"]):
        return False, f"MC{mc:.0f}"
    if liq < a["liq_min"]:
        return False, f"Liq{liq:.0f}"
    vol_ok = row["vol_1h"] >= a["vol_1h_min"] or (
        row["vol_5m"] >= a["vol_5m_min"] and row["buys_5m"] >= a["buys_5m_min"]
    )
    if not vol_ok:
        return False, "成交不足"
    if row["buys_sells"] < a["buys_sells_min"]:
        return False, f"买卖比{row['buys_sells']:.2f}"
    if "buys_sells_max" in a and row["buys_sells"] > a["buys_sells_max"]:
        return False, f"买卖比过高{row['buys_sells']:.2f}"
    if "vol1h_liq_max" in a and liq > 0:
        ratio = row["vol_1h"] / liq
        if ratio > a["vol1h_liq_max"]:
            return False, f"过热v/l{ratio:.1f}"
    holders = row.get("holders")
    if a.get("holders_required") and holders is None:
        return False, "缺持有人"
    if holders is not None and holders < a["holders_min"]:
        return False, f"持有人{holders}"
    # LP: aggressive require >= lp_locked_min when readable; unreadable ALLOW
    if "lp_locked_min" in a:
        lp_pct = row.get("lp_locked_pct")
        if lp_pct is not None and lp_pct < a["lp_locked_min"]:
            return False, f"LP{lp_pct:.0f}%"
    return True, "激进硬规则OK"


def passes_steady(row: dict, cfg: dict) -> Tuple[bool, str]:
    s = cfg["steady"]
    age = row.get("age_h")
    mc = row.get("mc")
    liq = row.get("liq")
    if age is None or mc is None or liq is None:
        return False, "缺 age/mc/liq"
    if not (s["age_hours_min"] <= age <= s["age_hours_max"]):
        return False, f"年龄{age:.2f}h"
    if not (s["mc_min"] <= mc <= s["mc_max"]):
        return False, f"MC{mc:.0f}"
    if liq < s["liq_min"]:
        return False, f"Liq{liq:.0f}"
    if row["vol_1h"] < s["vol_1h_min"]:
        return False, "1h成交不足"
    alive = row["vol_5m"] >= s["vol_5m_alive"] or row["txns_1h"] >= s["txns_1h_min"]
    if not alive:
        return False, "5m死盘"
    if row["buys_sells"] < s["buys_sells_min"]:
        return False, f"买卖比{row['buys_sells']:.2f}"
    if "buys_sells_max" in s and row["buys_sells"] > s["buys_sells_max"]:
        return False, f"买卖比过高{row['buys_sells']:.2f}"
    if "vol1h_liq_max" in s and liq > 0:
        ratio = row["vol_1h"] / liq
        if ratio > s["vol1h_liq_max"]:
            return False, f"过热v/l{ratio:.1f}"
    holders = row.get("holders")
    if s.get("holders_required") and holders is None:
        return False, "缺持有人"
    if holders is not None and holders < s["holders_min"]:
        return False, f"持有人{holders}"
    top10 = row.get("top10_pct")
    if top10 is not None and top10 >= s["top10_max_pct"]:
        return False, f"top10 {top10:.1f}%"
    # LP: steady require >= lp_locked_min; unreadable FAIL
    if "lp_locked_min" in s:
        lp_pct = row.get("lp_locked_pct")
        if lp_pct is None:
            return False, "LP未知"
        if lp_pct < s["lp_locked_min"]:
            return False, f"LP{lp_pct:.0f}%"
    return True, "稳健硬规则OK"


def passes_second(row: dict, cfg: dict) -> Tuple[bool, str]:
    """二段旁路：已回撤 + 流动性还在；权限/Critical 已在主循环硬拦。"""
    s = cfg.get("second") or {}
    if not s.get("enabled"):
        return False, "二段关闭"
    age = row.get("age_h")
    mc = row.get("mc")
    liq = row.get("liq")
    if age is None or mc is None or liq is None:
        return False, "缺 age/mc/liq"
    if not (float(s["age_hours_min"]) <= age <= float(s["age_hours_max"])):
        return False, f"年龄{age:.2f}h"
    if not (float(s["mc_min"]) <= mc <= float(s["mc_max"])):
        return False, f"MC{mc:.0f}"
    if liq < float(s["liq_min"]):
        return False, f"Liq{liq:.0f}"
    if row.get("vol_1h", 0) < float(s["vol_1h_min"]):
        return False, "1h成交不足"

    chg_h1 = row.get("chg_h1")
    chg_h6 = row.get("chg_h6")
    chg_h24 = row.get("chg_h24")
    pb6 = float(s.get("pullback_h6_max", -20))
    pb24 = float(s.get("pullback_h24_max", -30))
    pulled = False
    if chg_h6 is not None and chg_h6 <= pb6:
        pulled = True
    if chg_h24 is not None and chg_h24 <= pb24:
        pulled = True
    if not pulled:
        return False, f"未回撤 h6={chg_h6} h24={chg_h24}"

    # 仍在自由落体则不接
    ff = float(s.get("freefall_h1_min", -18))
    if chg_h1 is not None and chg_h1 <= ff:
        return False, f"自由落体 h1={chg_h1:.1f}%"

    bs = float(row.get("buys_sells") or 0)
    if bs < float(s.get("buys_sells_min", 0.75)):
        return False, f"买卖比{bs:.2f}"
    if bs > float(s.get("buys_sells_max", 2.8)):
        return False, f"买卖比过高{bs:.2f}"
    if liq > 0 and "vol1h_liq_max" in s:
        ratio = float(row.get("vol_1h") or 0) / liq
        if ratio > float(s["vol1h_liq_max"]):
            return False, f"过热v/l{ratio:.1f}"

    holders = row.get("holders")
    if s.get("holders_required") and holders is None:
        return False, "缺持有人"
    if holders is not None and holders < int(s.get("holders_min", 150)):
        return False, f"持有人{holders}"

    # LP: 可读时要求；不可读 ALLOW（比稳健松）
    if "lp_locked_min" in s:
        lp_pct = row.get("lp_locked_pct")
        if lp_pct is not None and lp_pct < float(s["lp_locked_min"]):
            return False, f"LP{lp_pct:.0f}%"

    parts = []
    if chg_h6 is not None:
        parts.append(f"h6 {chg_h6:+.0f}%")
    if chg_h24 is not None:
        parts.append(f"h24 {chg_h24:+.0f}%")
    if chg_h1 is not None:
        parts.append(f"h1 {chg_h1:+.0f}%")
    pb_s = "/".join(parts) if parts else "回撤"
    reason = (
        f"回撤{pb_s}·MC{fmt_usd(mc)}·Liq{fmt_usd(liq)}"
        f"·v1h{fmt_usd(row.get('vol_1h'))}·年龄{fmt_age(age)}"
    )
    return True, reason



# ---------------- 【热榜】轨：存量热度盘 / 持续发酵 / 二段 ----------------
_HOT_GT_CACHE: Dict[str, Any] = {}


def collect_hot_mints(http: Http, cfg: dict, stats: Optional[dict] = None, gt_live: bool = False,
                      src_lists: Optional[Dict[str, List[str]]] = None) -> List[str]:
    """热榜源（全免费 JSON）：Dex boosts top/latest + profiles latest，GT trending 1h/6h/24h，
    GT 存量池按 24h 成交额/笔数排序。fomo 无公开 JSON 接口 → 不接。返回去重后的 mint（按源优先级）。"""
    h = cfg.get("hotlist") or {}
    srcs = h.get("sources") or {}
    ignore = set(cfg.get("ignore_mints") or [])
    out: List[str] = []
    seen_m: Set[str] = set()
    per_src: Dict[str, int] = {}
    gt_sleep = float(h.get("gt_sleep_s", 1.5))

    def add(m: Optional[str], src: str) -> None:
        if not m or m in ignore or len(m) < 32:
            return
        _src_add(src_lists, src, m)
        if m in seen_m:
            return
        seen_m.add(m)
        out.append(m)
        per_src[src] = per_src.get(src, 0) + 1

    def gt_items(url: str, src: str) -> Optional[List[str]]:
        """返回该源完整 mint 列表（含与其他源重复的，供缓存/来源标注）；失败 None。"""
        time.sleep(gt_sleep)
        data = http.get(url)
        if not isinstance(data, dict):
            log.info("hotlist: GT source %s unavailable this round (429/超时)，用缓存", src)
            return None
        got: List[str] = []
        for item in data.get("data") or []:
            try:
                bid = item["relationships"]["base_token"]["data"]["id"]
                m = bid.replace("solana_", "")
                add(m, src)
                got.append(m)
            except Exception:
                continue
        return got

    if srcs.get("dex_boosts", True):
        for url, src in ((DS_BOOSTS, "dex_boost_top"), (DS_BOOSTS_LATEST, "dex_boost_latest"), (DS_PROFILES, "dex_profiles")):
            data = http.get(url)
            if isinstance(data, list):
                for item in data:
                    if item.get("chainId") == "solana":
                        add(item.get("tokenAddress"), src)
    # GT 免费额度易 429：每轮只轮询 gt_calls_per_round 个 GT 源，其余用缓存（≤ gt_cache_min 分钟）
    gt_srcs = [(f"{GT_TREND}?duration={d}", f"gt_trend_{d}") for d in (srcs.get("gt_trending") or [])]
    gt_srcs += [(f"{GT_POOLS}?sort={so}&page=1", f"gt_{so}") for so in (srcs.get("gt_pools_sort") or [])]
    if gt_srcs:
        n_call = max(1, int(h.get("gt_calls_per_round", 2)))
        start = _HOT_GT_CACHE.get("_cursor", 0) % len(gt_srcs)
        # 2026-11-04 missfix：gt_every_round 里的源（默认 gt_trend_1h）每轮都刷新，不占轮换名额；其余照旧轮换
        every = set(h.get("gt_every_round") or [])
        rot = [x for x in gt_srcs if x[1] not in every] or gt_srcs
        start = start % len(rot)
        to_call = [rot[(start + i) % len(rot)] for i in range(min(n_call, len(rot)))]
        to_call += [x for x in gt_srcs if x[1] in every and x not in to_call]
        if gt_live:
            _HOT_GT_CACHE["_cursor"] = (start + min(n_call, len(rot))) % len(rot)
        max_age = float(h.get("gt_cache_min", 40)) * 60
        if not gt_live:
            to_call = []  # 轮内不打 GT：聪明钱优先；GT 热榜源在轮末 refresh_hot_gt_cache() 刷新
        for url, src in gt_srcs:
            if (url, src) in to_call:
                fresh = gt_items(url, src)
                if fresh is not None:
                    _HOT_GT_CACHE[src] = (now_ts(), fresh)
                    continue
            ts_m = _HOT_GT_CACHE.get(src)
            if ts_m and now_ts() - ts_m[0] <= max_age:
                for m in ts_m[1]:
                    add(m, src + "(缓存)")
    log.info("hotlist sources: %d mints %s", len(out), per_src)
    if stats is not None:
        stats["hot_collected"] = len(out)
    return out


def load_hotlist_state() -> dict:
    try:
        if HOTLIST_STATE_PATH.exists():
            d = json.loads(HOTLIST_STATE_PATH.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
    except Exception as e:
        log.warning("hotlist_state load failed: %s", e)
    return {}


def save_hotlist_state(st: dict) -> None:
    cutoff = now_ts() - 7 * 86400
    st = {k: v for k, v in st.items() if float((v or {}).get("ts") or 0) >= cutoff}
    tmp = HOTLIST_STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(HOTLIST_STATE_PATH)


def hotlist_recent(st: dict, mint: str, hours: float, now: Optional[float] = None) -> bool:
    v = st.get(mint) or {}
    t = now_ts() if now is None else now
    return t - float(v.get("ts") or 0) < hours * 3600


def hotlist_dedupe_hours(hot_cfg: dict, age_h: Any = None) -> float:
    """热榜按池龄/币龄分档去重窗口。

    币龄 > dedupe_old_age_hours（默认 72）用 dedupe_hours_old（配置为 72）；
    否则用 dedupe_hours（24）。缺新键时 old 窗口回退为 dedupe_hours，行为与改前一致。
    年龄未知时走短窗口；拿到 age 后再套完整分档。不是改全局 scan.dedupe_hours。
    """
    cfg = hot_cfg or {}
    base = float(cfg.get("dedupe_hours", 24) or 24)
    try:
        age = float(age_h) if age_h is not None else None
    except (TypeError, ValueError):
        age = None
    thresh = float(cfg.get("dedupe_old_age_hours", 72) or 72)
    old_h = float(cfg.get("dedupe_hours_old", base) or base)
    if age is not None and age > thresh:
        return old_h
    return base


def hotlist_dedupe_blocked(hot_cfg: dict, age_h: Any, mint: str, hot_state: dict,
                           seen: dict, now: Optional[float] = None) -> bool:
    """上次热榜或任意轨推送是否仍在按币龄分档的去重窗口内。"""
    hours = hotlist_dedupe_hours(hot_cfg, age_h)
    t = now_ts() if now is None else now
    if hotlist_recent(hot_state or {}, mint, hours, now=t):
        return True
    last = float(((seen or {}).get(mint) or {}).get("last_ts") or 0)
    return bool(last) and (t - last < hours * 3600)


def hotlist_hg_cfg(cfg: dict) -> dict:
    """仅热榜轨用：在全局 hardgate 基础上应用 hotlist.hardgate_overrides（如 insiders_max）。
    返回浅拷贝 cfg，不影响其他轨。"""
    import copy
    ov = (cfg.get("hotlist") or {}).get("hardgate_overrides") or {}
    if not ov:
        return cfg
    c2 = dict(cfg)
    hg = copy.deepcopy(cfg.get("hardgate") or {})
    if "insiders_max" in ov:
        hg.setdefault("insiders", {})["max"] = int(ov["insiders_max"])
    c2["hardgate"] = hg
    return c2


def hotlist_window_ok(row: dict, cfg: dict) -> Tuple[bool, str]:
    """只做 age/MC/liq/vol 窗口（便宜，RugCheck 之前）。"""
    h = cfg.get("hotlist") or {}
    age, mc, liq = row.get("age_h"), row.get("mc"), row.get("liq")
    if age is None or mc is None or liq is None:
        return False, "缺 age/mc/liq"
    if not (float(h.get("age_hours_min", 6)) <= age <= float(h.get("age_hours_max", 504))):
        return False, f"年龄{age:.1f}h"
    if not (float(h.get("mc_min", 80000)) <= mc <= float(h.get("mc_max", 5000000))):
        return False, f"MC{fmt_usd(mc)}"
    if liq < float(h.get("liq_min", 20000)):
        return False, f"Liq{fmt_usd(liq)}"
    if float(row.get("vol_1h") or 0) < float(h.get("vol_1h_min", 10000)):
        return False, f"1h成交{fmt_usd(row.get('vol_1h'))}不足"
    return True, "窗口OK"


def hotlist_signal(row: dict, cfg: dict, hot_src: bool = False) -> Tuple[bool, float, List[str], str]:
    """持续发酵/二段信号 + 打分。返回 (有信号, score, 信号列表, 过热警告)。
    放量 accel = vol_1h / (vol_6h/6)。
      发酵: (chg_h6>0 或 chg_h24>0) 且 accel ≥ ferment_accel_min 且 chg_h1 > -10
      二段: (chg_h6 ≤ pullback 或 chg_h24 ≤ pullback) 且 chg_h1 > 0 且 accel ≥ second_accel_min
    """
    import math
    h = cfg.get("hotlist") or {}
    v1 = float(row.get("vol_1h") or 0)
    v6 = float(row.get("vol_6h") or 0)
    v24 = float(row.get("vol_24h") or 0)
    liq = float(row.get("liq") or 0)
    c1, c6, c24 = row.get("chg_h1"), row.get("chg_h6"), row.get("chg_h24")
    avg6 = v6 / 6.0 if v6 > 0 else 0.0
    accel = (v1 / avg6) if avg6 > 0 else 0.0
    sig: List[str] = []
    pb = float(h.get("pullback_pct", -20))
    if ((c6 is not None and c6 > 0) or (c24 is not None and c24 > 0)) and accel >= float(h.get("ferment_accel_min", 1.3)) \
            and (c1 is None or c1 > -10):
        sig.append("发酵")
    if ((c6 is not None and c6 <= pb) or (c24 is not None and c24 <= pb)) and (c1 is not None and c1 > 0) \
            and accel >= float(h.get("second_accel_min", 1.5)):
        sig.append("二段")
    score = 0.0
    score += min(accel, 5.0) * 10.0
    score += 10.0 * math.log10(max(v24, 1.0)) - 40.0   # $10k→0, $1M→20, $10M→30
    if "二段" in sig:
        score += 15.0
    if "发酵" in sig:
        score += 10.0
    if c1 is not None:
        score += max(-10.0, min(c1, 30.0)) / 3.0
    if hot_src:
        score += 5.0
    warn = ""
    if liq > 0 and v1 / liq > float(h.get("overheat_vol_liq", 15)):
        warn = f"⚠️过热 v1h/Liq {v1/liq:.1f}x"
        score -= 10.0
    return bool(sig), round(score, 1), sig, warn


def _hot_insiders_line(n: Any) -> str:
    if n is None:
        return "关联地址 未知 ⚠️（RugCheck 无数据）"
    try:
        n = int(n)
    except Exception:
        return f"关联地址 {n} ⚠️"
    return f"关联地址 {n} ⚠️（热榜轨放宽≤50，其他轨=0）" if n > 0 else "关联地址 0"


def build_hotlist_message(row: dict, reason: str, sig: List[str], warn: str, score: float) -> str:
    def pct(v: Any) -> str:
        return f"{float(v):+.0f}%" if v is not None else "N/A"
    mint = row["mint"]
    title = (
        f"【热榜】${_tg_esc(row.get('symbol'))} | {'/'.join(sig) or '热度'} | 分{score:.0f}"
    )
    lines = [
        title,
        "",
        f"CA: {_tg_code(mint)}",
        f"币龄 {fmt_age(row.get('age_h'))} | MC {fmt_usd(row.get('mc'))} | Liq {liq_disp(row)}",
        f"涨跌 1h {pct(row.get('chg_h1'))} / 6h {pct(row.get('chg_h6'))} / 24h {pct(row.get('chg_h24'))}",
        f"成交 1h {fmt_usd(row.get('vol_1h'))} / 6h {fmt_usd(row.get('vol_6h'))} / 24h {fmt_usd(row.get('vol_24h'))}",
        f"持有人 {row.get('holders') if row.get('holders') is not None else 'N/A'} | RugCheck {row.get('rc_score') if row.get('rc_score') is not None else 'N/A'} | 权限 mint❌ freeze❌",
        _hot_insiders_line(row.get("hg_insiders")),
        f"链接: {_tg_a(row.get('pair_url'), 'Dex')} | {_tg_a('https://rugcheck.xyz/tokens/' + str(mint), 'RugCheck')}",
        f"理由: {_tg_esc(reason)}",
    ]
    if warn:
        lines.append(_tg_esc(warn) + "（仅警告，热榜轨不否决）")
    lines.append("交接: Susie二筛（热度+筹码双过）→ 过则 @memeboss 深挖")
    return "\n".join(lines)


def should_notify(seen: dict, mint: str, mc: Optional[float] = None, risk_upgrade: bool = False, dedupe_h: float = 0) -> Tuple[bool, str]:
    """Hard discard: once a mint was notified (in seen.json), never push again.

    Clearing seen.json is the only way to re-allow a CA. No mc_double/mc_half,
    no after-window refresh, no 【风险】 Critical upgrade re-push.
    reason_tag: new|skip
    """
    if mint in seen:
        return False, "skip"
    return True, "new"


def build_message(track: str, row: dict, reason: str, smart_line: str = "") -> str:
    title = (
        f"【{track}】${_tg_esc(row['symbol'])} | MC {fmt_usd(row.get('mc'))} | "
        f"Liq {liq_disp(row)} | 年龄 {fmt_age(row.get('age_h'))}"
    )
    holders = row.get("holders")
    holders_s = str(holders) if holders is not None else "N/A"
    top10 = row.get("top10_pct")
    top10_s = f"{top10:.1f}%" if top10 is not None else "集中度未知"
    rc = row.get("rc_score")
    rc_s = str(rc) if rc is not None else "N/A"
    risk_names = row.get("risk_names") or []
    risk_s = ", ".join(risk_names[:3]) if risk_names else "无"
    tax = row.get("transfer_fee_pct")
    tax_s = f"有{tax:g}%" if tax else "无"
    lp = row.get("lp_status") or "未知"
    mint_ok = "❌" if row.get("mintAuthority") in (None, "null") else "⚠️有"
    # Spec: mintAuthority = null → ❌ meaning revoked/good
    if row.get("mintAuthority") is None:
        mint_icon = "❌"
    else:
        mint_icon = "⚠️有"
    if row.get("freezeAuthority") is None:
        freeze_icon = "❌"
    else:
        freeze_icon = "⚠️有"

    body = "\n".join(
        [
            title,
            "",
            f"CA: {_tg_code(row['mint'])}",
            f"链: SOL | 平台: {_tg_esc(row.get('platform'))}/{_tg_esc(row.get('dexId'))} | dexId {_tg_esc(row.get('dexId'))}",
            (
                f"市值 {fmt_usd(row.get('mc'))} / 流动性 {liq_disp(row)} / "
                f"1h成交 {fmt_usd(row.get('vol_1h'))} / 5m成交 {fmt_usd(row.get('vol_5m'))} / "
                f"1h买卖 {int(row.get('buys_1h') or 0)}/{int(row.get('sells_1h') or 0)}"
            ),
            f"持有人 {holders_s} / top10 {top10_s} / RugCheck score {rc_s} / risks: {_tg_esc(risk_s)}",
            f"权限: mint{mint_icon} freeze{freeze_icon} | 税: {tax_s} | LP: {_tg_esc(lp)}",
            f"链接: {_tg_a(row.get('pair_url'), 'Dex')} | {_tg_a('https://rugcheck.xyz/tokens/' + str(row['mint']), 'RugCheck')}",
            f"初筛理由: {_tg_esc(reason)}",
        ]
        + ([_tg_esc(smart_line)] if smart_line else [])
        + [
            "交接: Susie二筛 → 过则 @memeboss 深挖",
        ]
    )
    return body


def touch_heartbeat(round_n: Optional[int] = None) -> None:
    """Watchdog stale-check file. Update mtime at round start and end."""
    try:
        payload = {
            "ts": now_ts(),
            "round": round_n,
            "pid": os.getpid(),
            "bj": datetime.now(BJ_TZ).strftime("%F %T"),
        }
        tmp = HEARTBEAT_PATH.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        tmp.replace(HEARTBEAT_PATH)
    except Exception as e:
        log.warning("heartbeat touch failed: %s", e)


def append_jsonl(path: Path, obj: dict) -> None:
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")
    except Exception as e:
        log.warning("jsonl append %s failed: %s", path.name, e)


_FOLD_CFG_CACHE: Optional[dict] = None


def _telegram_fold_cfg() -> dict:
    global _FOLD_CFG_CACHE
    if _FOLD_CFG_CACHE is None:
        try:
            _FOLD_CFG_CACHE = (load_config().get("telegram") or {})
        except Exception:
            _FOLD_CFG_CACHE = {}
    return _FOLD_CFG_CACHE


def send_telegram(http: Http, token: str, chat_id: int, text: str, *, mint: Optional[str] = None,
                  track: Optional[str] = None, kind: str = "msg", panel_info: Optional[dict] = None) -> bool:
    """HTML 发送；解析错误降级纯文本；>4096 切块；429 读 retry_after；网络错误重建连接；最多 3 次退避；
    仍失败 → state/tg_outbox.jsonl，下一轮开头补发（2026-10-28 稳定性）。
    无 CA 运维日志（【扫完】等）→ 固定「运维面板」editMessageText 刷新；带 CA 预警单独正常发送。"""
    meta = {"proc": "scanner", "kind": kind, "mint": mint, "track": track}
    # 带 CA / 预警：单独展开发送（不碰运维面板 message_id）
    if mint or kind == "alert" or (kind not in ("summary", "health", "ops", "status", "usage", "ping")
                                   and tg_fold.looks_like_ca(text or "")):
        return reliab.send_telegram(http, token, chat_id, text, timeout=TG_POST_TIMEOUT, queue_meta=meta)
    # 运维状态：刷新固定面板
    if tg_fold.is_status_message(kind=kind, mint=mint, text=text or ""):
        cfg_tg = _telegram_fold_cfg()
        panel_on = cfg_tg.get("panel_enabled")
        if panel_on is None:
            panel_on = cfg_tg.get("fold_status", True)
        if panel_on is False:
            return reliab.send_telegram(http, token, chat_id, text, timeout=TG_POST_TIMEOUT, queue_meta=meta)
        max_lines = int(cfg_tg.get("panel_max_lines") or cfg_tg.get("fold_max_lines") or 12)
        try_pin = bool(cfg_tg.get("panel_pin", True))
        state_name = (cfg_tg.get("panel_state_path") or "state/tg_ops_panel.json").lstrip("./")
        state_path = Path(__file__).resolve().parent / state_name
        return tg_fold.send_panel_status(
            http, token, chat_id, text,
            max_lines=max_lines,
            timeout=TG_POST_TIMEOUT,
            try_pin=try_pin,
            state_path=state_path,
            queue_meta=meta,
            panel_info=panel_info,
        )
    return reliab.send_telegram(http, token, chat_id, text, timeout=TG_POST_TIMEOUT, queue_meta=meta)


def flush_tg_outbox(http: Http, token: str, seen: Optional[dict] = None) -> dict:
    """补发上轮失败的 TG 消息。预警：若该 CA 之后已成功推过（seen.last_ts 更新）→ 不重复补发；
    补发成功 → 记入 seen（避免本轮再推一条重复预警）。"""
    seen = seen if seen is not None else {}

    def skip_if(e: dict) -> bool:
        m = (e.get("meta") or {}).get("mint")
        return bool(m) and float((seen.get(m) or {}).get("last_ts") or 0) > float(e.get("queued_ts") or 0)

    def on_sent(e: dict) -> None:
        meta = e.get("meta") or {}
        m = meta.get("mint")
        if m:
            prev = seen.get(m) or {}
            seen[m] = dict(prev, first_ts=prev.get("first_ts", now_ts()), last_ts=now_ts(),
                           track=meta.get("track") or prev.get("track"), had_critical=False, tg_resent=True)
            save_seen(seen)

    return reliab.flush_outbox(http, token, proc="scanner", skip_if=skip_if, on_sent=on_sent)


def _susie_post_once(http: Http, webhook: str, payload: dict) -> bool:
    if not webhook:
        return False
    key = os.environ.get("SUSIE_WEBHOOK_KEY", "").strip()
    headers = {"Authorization": f"Bearer {key}"} if key else None
    resp = http.post_json(webhook, payload, headers=headers, timeout=SUSIE_POST_TIMEOUT)
    return resp is not None


def post_susie_webhook(http: Http, webhook: str, payload: dict, *, enqueue_on_fail: bool = True) -> bool:
    """POST Susie with 3 retries. On persistent fail, optionally queue to outbox."""
    if not webhook:
        return False
    backoffs = (2.0, 5.0, 10.0)
    for attempt in range(1, 4):
        if _susie_post_once(http, webhook, payload):
            if attempt > 1:
                log.info("Susie webhook ok on attempt %d", attempt)
            else:
                log.info("Susie webhook posted")
            return True
        if attempt < 3:
            wait = backoffs[attempt - 1]
            log.warning("Susie webhook attempt %d failed; retry in %.0fs", attempt, wait)
            time.sleep(wait)
    log.error("Susie webhook FAILED after 3 attempts")
    if enqueue_on_fail:
        append_jsonl(
            SUSIE_OUTBOX_PATH,
            {"queued_ts": now_ts(), "webhook": webhook, "payload": payload},
        )
        log.warning("Susie payload queued to %s", SUSIE_OUTBOX_PATH.name)
    return False


def flush_susie_outbox(http: Http) -> int:
    """Resend queued Susie payloads. Returns number successfully flushed."""
    # Susie 暂停时 config/env webhook 为空 → 不补发（避免打已禁用 automation）
    cur = (os.environ.get("SUSIE_WEBHOOK_URL") or "").strip()
    if not cur:
        try:
            cur = str((load_config().get("susie_webhook_url") or "")).strip()
        except Exception:
            cur = ""
    if not cur:
        return 0
    if not SUSIE_OUTBOX_PATH.exists():
        return 0
    try:
        lines = SUSIE_OUTBOX_PATH.read_text(encoding="utf-8").splitlines()
    except Exception as e:
        log.warning("outbox read failed: %s", e)
        return 0
    if not lines:
        return 0
    keep: List[str] = []
    flushed = 0
    stop_flush = False
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            keep.append(line)
            continue
        webhook = (obj.get("webhook") or "").strip()
        payload = obj.get("payload")
        if not webhook or not isinstance(payload, dict):
            continue
        if stop_flush:  # 已有一条失败：本轮不再逐条重试（避免 N 条×3 次×90s 卡住整轮）
            keep.append(json.dumps(obj, ensure_ascii=False))
            continue
        if post_susie_webhook(http, webhook, payload, enqueue_on_fail=False):
            flushed += 1
        else:
            keep.append(json.dumps(obj, ensure_ascii=False))
            stop_flush = True
    try:
        if keep:
            SUSIE_OUTBOX_PATH.write_text("\n".join(keep) + "\n", encoding="utf-8")
        else:
            SUSIE_OUTBOX_PATH.unlink(missing_ok=True)
    except Exception as e:
        log.warning("outbox rewrite failed: %s", e)
    if flushed:
        log.info("Susie outbox flushed %d item(s); remaining=%d", flushed, len(keep))
    elif keep:
        log.warning("Susie outbox still has %d item(s)", len(keep))
    return flushed



def load_viral_sightings() -> dict:
    if not VIRAL_SIGHTINGS_PATH.exists():
        return {}
    try:
        with open(VIRAL_SIGHTINGS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        log.warning("viral_sightings.json load failed: %s", e)
        return {}


def save_viral_sightings(sightings: dict) -> None:
    tmp = VIRAL_SIGHTINGS_PATH.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sightings, f, ensure_ascii=False, indent=2)
    tmp.replace(VIRAL_SIGHTINGS_PATH)


def record_viral_sighting(sightings: dict, row: dict, window_h: float) -> None:
    """Record mint under its symbol for name-frenzy clustering. Prunes old peers."""
    sym = (row.get("symbol") or "").strip()
    mint = row.get("mint")
    if not sym or not mint or sym == "?":
        return
    key = sym.lower()
    now = now_ts()
    bucket = sightings.setdefault(key, {})
    bucket[mint] = {
        "ts": now,
        "mc": row.get("mc"),
        "liq": row.get("liq"),
        "vol_1h": row.get("vol_1h"),
        "age_h": row.get("age_h"),
        "symbol": sym,
        "name": row.get("name"),
        "pair_url": row.get("pair_url"),
        "platform": row.get("platform"),
        "dexId": row.get("dexId"),
    }
    cutoff = now - float(window_h) * 3600.0
    for m in [m for m, v in bucket.items() if float((v or {}).get("ts") or 0) < cutoff]:
        del bucket[m]
    if not bucket:
        sightings.pop(key, None)


def passes_viral(row: dict, cfg: dict) -> Tuple[bool, str]:
    v = cfg.get("viral") or {}
    age = row.get("age_h")
    mc = row.get("mc")
    liq = row.get("liq")
    vol = float(row.get("vol_1h") or 0)
    if age is None or mc is None or liq is None:
        return False, "缺 age/mc/liq"
    if age > float(v.get("age_hours_max", 6)):
        return False, f"年龄{age:.2f}h"
    if not (float(v["mc_min"]) <= mc <= float(v["mc_max"])):
        return False, f"MC{mc:.0f}"
    if liq < float(v.get("liq_min", 0)):
        return False, f"Liq{liq:.0f}"
    if vol < float(v.get("vol_1h_min", 0)):
        return False, "1h成交不足"
    return True, "爆火名硬规则OK"


def maybe_log_viral_peers2_near_miss(
    info: dict, row: dict, peer_count: int, min_peers: int, cfg: dict
) -> None:
    """试行 2026-11-11：被 min_same_symbol_peers 2→3 挡掉的 peers=2 写入 near_miss。

    仅在硬规则已过、liq_mc/vol_liq 硬门槛已过后记录（即旧阈值本会继续走推送路径的币）。
    同一 sighting 24h 窗口内只记一次（写在 sighting['_nm_peers2']）。
    """
    if peer_count != 2 or peer_count >= int(min_peers or 0):
        return
    if (info or {}).get("_nm_peers2"):
        return
    try:
        import evolve72h as _e72
        _e72.record_near_miss(
            track="爆火名",
            symbol=row.get("symbol"),
            mint=str(row.get("mint") or ""),
            gate="min_same_symbol_peers",
            value=2,
            threshold=min_peers,
            detail="试行2→3挡掉 peers=2，待复核24h走势",
            cfg=cfg,
        )
        if info is not None:
            info["_nm_peers2"] = True
    except Exception:
        pass


def hotlist_journal_fields(row: dict) -> dict:
    """热榜预警附加字段：liq/mc、1h量/24h均量。ATH 回撤仅在已有 ath_drawdown_pct 时写入（DexScreener/RugCheck 无 ATH，通常跳过）。零额外 API。"""
    extra: dict = {}
    try:
        mc, liq = row.get("mc"), row.get("liq")
        if mc is not None and liq is not None and float(mc) > 0:
            extra["liq_mc"] = round(float(liq) / float(mc), 4)
    except Exception:
        pass
    try:
        v1, v24 = row.get("vol_1h"), row.get("vol_24h")
        if v1 is not None and v24 is not None and float(v24) > 0:
            extra["vol1h_vs_24h_avg"] = round(float(v1) / (float(v24) / 24.0), 3)
    except Exception:
        pass
    dd = row.get("ath_drawdown_pct")
    if dd is not None:
        extra["ath_drawdown_pct"] = dd
    return extra


def build_viral_message(row: dict, peer_count: int, reason: str) -> str:
    title = (
        f"【爆火名】${_tg_esc(row.get('symbol'))} | MC {fmt_usd(row.get('mc'))} | "
        f"Liq {liq_disp(row)} | 年龄 {fmt_age(row.get('age_h'))}"
    )
    body = "\n".join(
        [
            title,
            "",
            f"同名 mint 扎堆：本窗 {peer_count} 个（最高市值提醒）",
            f"CA: {_tg_code(row['mint'])}",
            (
                f"市值 {fmt_usd(row.get('mc'))} / 流动性 {liq_disp(row)} / "
                f"1h成交 {fmt_usd(row.get('vol_1h'))}"
            ),
            f"链接: {_tg_a(row.get('pair_url'), 'Dex')}",
            f"初筛理由: {_tg_esc(reason)}",
            "⚠️ 仅 Telegram 提醒 · 未推 Susie · 主轨未放宽",
        ]
    )
    return body


def evaluate_and_push_viral(
    cfg: dict,
    http: Http,
    seen: dict,
    token: str,
    sightings: dict,
    dry_run: bool = False,
    stats: Optional[dict] = None,
    sym_cd: Optional[dict] = None,
) -> int:
    """Telegram-only side track for viral high-MC name frenzy. Never posts Susie."""
    v = cfg.get("viral") or {}
    if not v.get("enabled"):
        return 0
    chat_id = int(cfg["telegram"]["chat_id"])
    max_n = int(v.get("max_pushes_per_round", 2))
    min_peers = int(v.get("min_same_symbol_peers", 3))
    single_mc_min = float(v.get("single_peer_mc_min", 2000000))
    window_h = float(v.get("peer_window_hours", 6))
    cutoff = now_ts() - window_h * 3600.0
    if stats is not None:
        stats.setdefault("tracks", {})
        stats["tracks"].setdefault("爆火名", 0)
    if sym_cd is None:
        sym_cd = load_symbol_cooldown(cfg)
        prune_symbol_cooldown(sym_cd, cfg)

    # Prune globally
    for sym in list(sightings.keys()):
        bucket = sightings.get(sym) or {}
        for m in [m for m, info in bucket.items() if float((info or {}).get("ts") or 0) < cutoff]:
            del bucket[m]
        if not bucket:
            sightings.pop(sym, None)

    # Per symbol: need ≥N distinct mints; among filter-passers pick highest MC
    per_sym: Dict[str, Tuple[float, str, dict, int, str]] = {}
    for sym, bucket in sightings.items():
        if is_generic_symbol(sym, cfg):
            if stats is not None:
                stats["generic_skip"] = stats.get("generic_skip", 0) + 1
            continue
        alive = {
            m: info
            for m, info in (bucket or {}).items()
            if float((info or {}).get("ts") or 0) >= cutoff
        }
        peer_count = len(alive)
        if peer_count < 1:
            continue
        any_info = next(iter(alive.values()), {}) or {}
        nc_why = reliab.name_collision(any_info.get("symbol") or sym, any_info.get("name"), cfg)
        if nc_why:
            if stats is not None:
                stats["name_collision_skip"] = stats.get("name_collision_skip", 0) + 1
                stats.setdefault("name_collision_syms", []).append(str(any_info.get("symbol") or sym))
            log.info("name_collision skip [爆火名] $%s: %s", sym, nc_why)
            continue
        best = None  # (mc, mint, row, why)
        for mint, info in alive.items():
            if mint in seen:
                continue
            row = {
                "mint": mint,
                "symbol": info.get("symbol") or sym,
                "name": info.get("name") or "?",
                "mc": info.get("mc"),
                "liq": info.get("liq"),
                "vol_1h": info.get("vol_1h"),
                "age_h": info.get("age_h"),
                "pair_url": info.get("pair_url")
                or f"https://dexscreener.com/solana/{mint}",
                "platform": info.get("platform"),
                "dexId": info.get("dexId"),
            }
            ok, why = passes_viral(row, cfg)
            if not ok:
                continue
            # 同名 peers 不足时：MC ≥ single_peer_mc_min（默认 $2M）允许单 mint；否则仍需 ≥min_peers
            if peer_count < min_peers and float(row.get("mc") or 0) < single_mc_min:
                # 试行 2→3：旧阈值本会放行的 peers=2 记 near_miss（需先过 liq_mc/vol_liq）
                if peer_count == 2:
                    hgr_nm = hardgate.evaluate(row, cfg, rules=["liq_mc", "vol_liq"])
                    if hgr_nm["ok"]:
                        maybe_log_viral_peers2_near_miss(info, row, peer_count, min_peers, cfg)
                continue
            hgr_v = hardgate.evaluate(row, cfg, rules=["liq_mc", "vol_liq"])
            if not hgr_v["ok"]:
                _hardgate_count(stats, hgr_v)
                log.info("hardgate reject [爆火名] $%s %s: %s", row.get("symbol"), mint[:12],
                         hardgate.fmt_fails(hgr_v))
                continue
            mc = float(row.get("mc") or 0)
            if best is None or mc > best[0]:
                best = (mc, mint, row, why)
        if best is not None:
            mc, mint, row, why = best
            per_sym[sym] = (mc, mint, row, peer_count, why)

    ranked = sorted(per_sym.values(), key=lambda x: x[0], reverse=True)[:max_n]
    peer_sizes = sorted((len(b) for b in sightings.values()), reverse=True)
    log.info(
        "viral: symbols=%d max_peers=%s candidates=%d push_cap=%d",
        len(sightings),
        peer_sizes[0] if peer_sizes else 0,
        len(per_sym),
        max_n,
    )
    if not ranked:
        save_viral_sightings(sightings)
        return 0

    pushed = 0
    hg_cfg = hardgate.merged_cfg(cfg)
    viral_rules = list(hg_cfg.get("viral_rules") or ["insiders"])
    for mc, mint, row, peer_count, why in ranked:
        blocked, bwhy = symbol_cooldown_blocks(sym_cd, cfg, row.get("symbol"), mint, float(mc or 0) / 1e6)
        if blocked:
            if stats is not None:
                stats["symbol_cooldown_skip"] = stats.get("symbol_cooldown_skip", 0) + 1
            log.info("symbol_cooldown skip [爆火名] $%s %s: %s", row.get("symbol"), mint[:12], bwhy)
            continue
        # 爆火名：只对最终候选拉一次 RugCheck，跑 insiders（及 config 里 viral_rules）
        hg_flag = ""
        if hg_cfg.get("enabled", True) and viral_rules:
            rc_v = rugcheck_report(http, mint)
            raw_v = (rc_v or {}).get("raw") or {}
            row["hg_holders"] = hardgate.extract_nonpool_holders(raw_v, hg_cfg.get("exclude_owners")) if rc_v else None
            row["hg_insiders"] = raw_v.get("graphInsidersDetected") if rc_v else None
            if rc_v and row.get("holders") is None:
                row["holders"] = rc_v.get("holders")  # 重复预警标注用，复用已拉的 RugCheck
            hgr_v = hardgate.evaluate(row, cfg, rules=viral_rules)
            if not hgr_v["ok"]:
                _hardgate_count(stats, hgr_v)
                if stats is not None:
                    stats["hardgate_blocked"] = stats.get("hardgate_blocked", 0) + 1
                log.info("hardgate VETO [爆火名] $%s %s would-push blocked: %s", row.get("symbol"),
                         mint[:12], hardgate.fmt_fails(hgr_v))
                continue
            hg_flag = hardgate.flag_text(hgr_v, cfg)
        t_f = tighten.for_track(row, cfg, "爆火名")
        if t_f:
            tighten.count(stats, t_f)
            if stats is not None:
                stats["hardgate_blocked"] = stats.get("hardgate_blocked", 0) + 1
            log.info("tighten VETO [爆火名] $%s %s would-push blocked: %s", row.get("symbol"), mint[:12],
                     tighten.fmt(t_f))
            continue
        reason = (
            f"同名{peer_count}个·MC{fmt_usd(mc)}·Liq{fmt_usd(row.get('liq'))}"
            f"·v1h{fmt_usd(row.get('vol_1h'))}·{why}"
        )
        if hg_flag:
            reason = f"{reason}·{hg_flag}"
        msg = build_viral_message(row, peer_count, reason)
        msg = alert_journal.annotate(msg, alert_journal.repeat_block(mint, {
            "mc": row.get("mc"), "liq": row.get("liq"), "holders": row.get("holders"),
            "vol_1h": row.get("vol_1h"), "price": row.get("price_usd"), "track": "爆火名"},
            seen.get(mint)))
        msg = same_name.annotate_message(msg, http, symbol=row.get("symbol"), mint=mint, chain="solana", cfg=cfg)
        log.info(
            "viral candidate $%s mc=%s peers=%d %s",
            row.get("symbol"),
            fmt_usd(mc),
            peer_count,
            mint[:12],
        )
        if dry_run:
            log.info("DRY-RUN would push [爆火名] $%s %s", row.get("symbol"), mint)
            pushed += 1
            continue
        if send_telegram(http, token, chat_id, msg, mint=mint, track="爆火名", kind="alert"):
            pushed += 1
            if stats is not None:
                stats["tracks"]["爆火名"] = stats["tracks"].get("爆火名", 0) + 1
            prev = seen.get(mint) or {}
            seen[mint] = {
                "first_ts": prev.get("first_ts", now_ts()),
                "last_ts": now_ts(),
                "last_mc": mc,
                "track": "爆火名",
                "had_critical": False,
                "symbol": row.get("symbol"),
            }
            save_seen(seen)
            record_symbol_push(sym_cd, row.get("symbol"), mint, "爆火名", float(mc or 0) / 1e6)
            save_symbol_cooldown(cfg, sym_cd)
            try:
                alert_journal.append_alert(
                    track="爆火名", symbol=row.get("symbol"), mint=mint,
                    mc=row.get("mc"), liq=row.get("liq"), vol_1h=row.get("vol_1h"),
                    holders=row.get("holders"), price=row.get("price_usd"),
                    reason=reason, tg_ok=True,
                    extra={"peers": peer_count},
                )
            except Exception:
                pass
            log.info(
                "pushed [爆火名] $%s %s (peers=%d, no Susie)",
                row.get("symbol"),
                mint[:12],
                peer_count,
            )
        else:
            log.warning("viral telegram failed for %s", mint[:12])

    save_viral_sightings(sightings)
    return pushed



def push_hotlist(cfg: dict, http: Http, token: str, chat_id: int, webhook: str,
                 cands: list, hot_state: dict, seen: dict, dry_run: bool = False,
                 stats: Optional[dict] = None, sym_cd: Optional[dict] = None) -> int:
    h = cfg.get("hotlist") or {}
    max_n = int(h.get("max_pushes_per_round", 2))
    ranked = sorted(cands, key=lambda x: x[0], reverse=True)
    log.info("hotlist: %d candidates; top=%s", len(ranked),
             [(r[2].get("symbol"), r[0]) for r in ranked[:5]])
    pushed = 0
    if sym_cd is None:
        sym_cd = load_symbol_cooldown(cfg)
        prune_symbol_cooldown(sym_cd, cfg)
    for hscore, mint, row, why, sig, warn in ranked:
        if pushed >= max_n:
            break
        if is_generic_symbol(row.get("symbol"), cfg):
            if stats is not None:
                stats["generic_skip"] = stats.get("generic_skip", 0) + 1
            continue
        blocked, bwhy = symbol_cooldown_blocks(sym_cd, cfg, row.get("symbol"), mint, float(hscore))
        if blocked:
            if stats is not None:
                stats["symbol_cooldown_skip"] = stats.get("symbol_cooldown_skip", 0) + 1
            log.info("symbol_cooldown skip [热榜] $%s %s: %s", row.get("symbol"), mint[:12], bwhy)
            continue
        if bwhy:
            why = f"{why}·{bwhy}"
        msg = build_hotlist_message(row, why, sig, warn, hscore)
        msg = alert_journal.annotate(msg, alert_journal.repeat_block(mint, {
            "mc": row.get("mc"), "liq": row.get("liq"), "holders": row.get("holders"),
            "vol_1h": row.get("vol_1h"), "price": row.get("price_usd"), "track": "热榜"},
            seen.get(mint)))
        msg = same_name.annotate_message(msg, http, symbol=row.get("symbol"), mint=mint, chain="solana", cfg=cfg)
        payload = {
            "track": "hotlist",
            "track_cn": "热榜",
            "symbol": row.get("symbol"),
            "ca": mint,
            "signals": sig,
            "score": hscore,
            "overheat_warning": warn,
            "insiders": row.get("hg_insiders"),
            "metrics": {k: row.get(k) for k in (
                "mc", "liq", "age_h", "vol_1h", "vol_6h", "vol_24h", "chg_h1", "chg_h6", "chg_h24",
                "buys_1h", "sells_1h", "holders", "top10_pct", "rc_score", "platform", "dexId")},
            "links": {"dexscreener": row.get("pair_url"), "rugcheck": f"https://rugcheck.xyz/tokens/{mint}"},
            "reason": why,
            "ask": "Susie 二筛：热度（讨论度/阅读量/帖子质量）+ 筹码 双过才交 memeboss",
        }
        if dry_run:
            log.info("DRY-RUN would push [热榜] $%s %s score=%.1f", row.get("symbol"), mint, hscore)
            pushed += 1
            continue
        if not send_telegram(http, token, chat_id, msg, mint=mint, track="热榜", kind="alert"):
            log.warning("hotlist telegram failed for %s", mint[:12])
            continue
        pushed += 1
        if stats is not None:
            stats["tracks"]["热榜"] = stats["tracks"].get("热榜", 0) + 1
        susie_ok = post_susie_webhook(http, webhook, payload) if webhook else False
        hot_state[mint] = {"ts": now_ts(), "symbol": row.get("symbol"), "mc": row.get("mc"),
                           "score": hscore, "sig": sig, "susie_ok": susie_ok}
        save_hotlist_state(hot_state)
        prev = seen.get(mint) or {}
        seen[mint] = {
            "first_ts": prev.get("first_ts", now_ts()),
            "last_ts": now_ts(),
            "last_mc": row.get("mc"),
            "track": "热榜",
            "had_critical": False,
            "symbol": row.get("symbol"),
            "susie_ok": susie_ok,
        }
        save_seen(seen)
        record_symbol_push(sym_cd, row.get("symbol"), mint, "热榜", float(hscore))
        save_symbol_cooldown(cfg, sym_cd)
        try:
            extra_hot = {"score": hscore, "signals": sig, "susie_ok": susie_ok}
            extra_hot.update(hotlist_journal_fields(row))
            alert_journal.append_alert(
                track="热榜", symbol=row.get("symbol"), mint=mint,
                mc=row.get("mc"), liq=row.get("liq"), vol_1h=row.get("vol_1h"),
                holders=row.get("holders"), price=row.get("price_usd"),
                reason=why, tg_ok=True,
                extra=extra_hot,
            )
        except Exception:
            pass
        log.info("pushed [热榜] $%s %s score=%.1f sig=%s susie_ok=%s", row.get("symbol"), mint[:12],
                 hscore, sig, susie_ok)
    return pushed


# ---------------------------------------------------------------------------
# 2026-11-04【突破重检】（Kyxos 批准）：近 72h 被判不推的 CA → 放量 + 突破 7 天横盘上沿 → 过安全硬门槛 → 重推
# 零 Grok；DS 单查走 60s 缓存，GT OHLCV 走 GT 全局令牌桶，每轮复查/拉 K 线均有上限。
# ---------------------------------------------------------------------------
def build_breakout_message(row: dict, info: dict) -> str:
    mint = row["mint"]
    rc = row.get("rc_score")
    title = (f"【突破重检】${_tg_esc(row.get('symbol'))} | MC {fmt_usd(row.get('mc'))} | "
             f"Liq {liq_disp(row)} | 年龄 {fmt_age(row.get('age_h'))}")
    ceil = info.get("ceiling")
    lines = [
        title,
        "",
        f"CA: {_tg_code(mint)}",
        (f"放量: 1h成交 {fmt_usd(row.get('vol_1h'))} = 24h均值×{float(info.get('vol_ratio') or 0):.1f}"
         f"（24h {fmt_usd(row.get('vol_24h'))}）"),
        (f"突破: 现价 {_tg_esc(row.get('price_usd'))} > 近{info.get('days', 7):g}天上沿 {ceil:.6g}"
         f"（{info.get('candles', 0)}根{info.get('tf', '4h')}K）" if ceil else "突破: N/A"),
        (f"持有人 {row.get('holders') if row.get('holders') is not None else 'N/A'} | "
         f"RugCheck {rc if rc is not None else 'N/A'} | 权限 mint❌ freeze❌"),
        f"链接: {_tg_a(row.get('pair_url'), 'Dex')} | {_tg_a('https://rugcheck.xyz/tokens/' + str(mint), 'RugCheck')}",
        f"上次不推: {_tg_esc(info.get('why_prev') or '?')}",
        "交接: Susie二筛 → 过则 @memeboss 深挖",
    ]
    return "\n".join(lines)


def run_breakout_recheck(cfg: dict, http: Http, seen: dict, token: str, chat_id: int, webhook: str,
                         bw_state: dict, *, dry_run: bool = False, stats: Optional[dict] = None,
                         sym_cd: Optional[dict] = None, deadline: Optional[float] = None) -> int:
    c = breakout.cfg_of(cfg)
    stats = stats if stats is not None else {}
    bs = stats.setdefault("breakout", {"watch": 0, "checked": 0, "spike": 0, "gt": 0,
                                       "hits": 0, "pushed": 0, "dead": 0, "blocked": 0})
    now = now_ts()
    rpc = cfg.get("solana_rpc") or "https://api.mainnet-beta.solana.com"
    todo = breakout.due(bw_state, now=now, limit=int(c["max_checks_per_round"]),
                        interval_s=float(c["recheck_interval_s"]))
    gt_left = int(c["max_gt_per_round"])
    pushed = 0
    for mint in todo:
        if deadline is not None and now_ts() >= deadline:
            bs["deadline_stop"] = True
            break
        e = bw_state["watch"].get(mint)
        if e is None:
            continue
        e["last_check_ts"] = now_ts()
        bs["checked"] += 1
        try:
            sk0 = sum(callmeter.METER.r_skips.values())
            row = enrich_dexscreener(http, mint)
            if not row:
                if sum(callmeter.METER.r_skips.values()) > sk0:
                    e["last_check_ts"] = 0  # 被预算/熔断/deadline 跳过 ≠ 查不到，下一轮再查
                    continue
                e["miss"] = int(e.get("miss") or 0) + 1
                if e["miss"] >= int(c["dead_miss_max"]):
                    e["dead"] = "DS无数据"
                    bs["dead"] += 1
                continue
            e["miss"] = 0
            dr = breakout.dead_reason(row, c)
            if dr:
                e["dead"] = dr
                bs["dead"] += 1
                continue
            spike, ratio = breakout.vol_spike(row, float(c["vol_mult"]), float(c.get("vol_1h_min") or 0))
            e["last"] = {"ts": now_ts(), "liq": row.get("liq"), "mc": row.get("mc"),
                         "v1": row.get("vol_1h"), "v24": row.get("vol_24h"), "ratio": ratio}
            if not spike:
                continue
            bs["spike"] += 1
            pool = row.get("pair_address") or ""
            if not pool:
                continue
            cached = breakout.ceiling_cached(e, pool, now_ts(), float(c["ceiling_cache_s"]))
            if cached is None:
                if gt_left <= 0:
                    bs["gt_capped"] = bs.get("gt_capped", 0) + 1
                    e["last_check_ts"] = 0  # 下一轮优先再查
                    continue
                gt_left -= 1
                bs["gt"] += 1
                data = http.get(breakout.ohlcv_url(pool, c, token=mint))
                if data is None:
                    continue
                ceil, n = breakout.range_ceiling(
                    breakout.parse_ohlcv(data), now=now_ts(), days=float(c["range_days"]),
                    candle_s=breakout.candle_seconds(c), mode=str(c.get("ceiling") or "high"))
                e["ceil"] = {"pool": pool, "ts": now_ts(), "v": ceil, "n": n}
            else:
                ceil, n = cached
            if n < int(c["min_candles"]) or not breakout.is_breakout(
                    row.get("price_usd"), ceil, float(c.get("breakout_margin") or 0)):
                continue
            bs["hits"] += 1
            log.info("breakout HIT $%s %s v1h×%.1f price=%s ceil=%.6g n=%d", row.get("symbol"), mint[:12],
                     ratio or 0, row.get("price_usd"), ceil or 0, n)
            if pushed >= int(c["max_pushes_per_round"]):
                continue
            if not breakout.can_push(e, now=now_ts(), dedupe_h=float(c["push_dedupe_hours"]),
                                     journal_rows=alert_journal.prior_alerts(mint)):
                log.info("breakout dedupe24h skip $%s %s", row.get("symbol"), mint[:12])
                continue
            if is_generic_symbol(row.get("symbol"), cfg):
                continue
            # ---- 安全硬门槛（与主轨一致，缺数据≠通过）----
            auth = check_rpc_authorities(http, rpc, mint)
            rc = rugcheck_report(http, mint)
            if rc is None:
                bs["blocked"] += 1
                log.info("breakout RugCheck miss %s — skip (缺数据≠通过)", mint[:12])
                continue
            mint_auth = auth.get("mintAuthority")
            freeze_auth = auth.get("freezeAuthority")
            if mint_auth == "unknown":
                mint_auth = rc.get("mintAuthority")
            if freeze_auth == "unknown":
                freeze_auth = rc.get("freezeAuthority")
            if mint_auth is not None or freeze_auth is not None or rc.get("rugged") or rc.get("critical"):
                e["dead"] = "安全否决(权限/rugged/critical)"
                bs["blocked"] += 1
                log.info("breakout safety VETO $%s %s", row.get("symbol"), mint[:12])
                continue
            score = rc.get("score_normalised")
            if score is not None and float(score) > float(c["rc_score_max"]):
                bs["blocked"] += 1
                log.info("breakout skip $%s %s: RC score %s", row.get("symbol"), mint[:12], score)
                continue
            row.update({"holders": rc.get("holders"), "top10_pct": rc.get("top10_pct"), "rc_score": score,
                        "mintAuthority": mint_auth, "freezeAuthority": freeze_auth,
                        "lp_status": rc.get("lp_status")})
            raw_rc = rc.get("raw") or {}
            row["hg_holders"] = hardgate.extract_nonpool_holders(raw_rc, hardgate.merged_cfg(cfg).get("exclude_owners"))
            row["hg_insiders"] = raw_rc.get("graphInsidersDetected")
            rules = [r for r in ["uniform", "insiders", "concentration", "liq_mc", "vol_liq"]
                     if r not in (c.get("hardgate_skip_rules") or [])]
            hgr = hardgate.evaluate(row, cfg, rules=rules)
            if not hgr["ok"]:
                bs["blocked"] += 1
                _hardgate_count(stats, hgr)
                log.info("hardgate VETO [突破重检] $%s %s: %s", row.get("symbol"), mint[:12], hardgate.fmt_fails(hgr))
                continue
            if sym_cd is not None:
                blocked, bwhy = symbol_cooldown_blocks(sym_cd, cfg, row.get("symbol"), mint, float(row.get("mc") or 0) / 1e6)
                if blocked:
                    stats["symbol_cooldown_skip"] = stats.get("symbol_cooldown_skip", 0) + 1
                    log.info("symbol_cooldown skip [突破重检] $%s %s: %s", row.get("symbol"), mint[:12], bwhy)
                    continue
            info = {"vol_ratio": ratio, "ceiling": ceil, "candles": n, "days": float(c["range_days"]),
                    "tf": f"{int(c['ohlcv_aggregate'])}{'d' if c['ohlcv_timeframe'] == 'day' else 'h'}",
                    "why_prev": "、".join((e.get("sources") or [])[:3])}
            reason = (f"突破重检·1h量×{(ratio or 0):.1f}·价>{info['days']:g}天上沿{(ceil or 0):.6g}"
                      f"·MC{fmt_usd(row.get('mc'))}·Liq{fmt_usd(row.get('liq'))}")
            flag = hardgate.flag_text(hgr, cfg)
            if flag:
                reason = f"{reason}·{flag}"
            msg = build_breakout_message(row, info)
            msg = alert_journal.annotate(msg, alert_journal.repeat_block(mint, {
                "mc": row.get("mc"), "liq": row.get("liq"), "holders": row.get("holders"),
                "vol_1h": row.get("vol_1h"), "price": row.get("price_usd"), "track": breakout.TRACK},
                seen.get(mint)))
            msg = same_name.annotate_message(msg, http, symbol=row.get("symbol"), mint=mint, chain="solana", cfg=cfg)
            payload = {
                "track": "breakout_recheck", "track_cn": breakout.TRACK, "symbol": row.get("symbol"), "ca": mint,
                "metrics": {k: row.get(k) for k in (
                    "mc", "liq", "liq_main", "liq_pools", "age_h", "vol_1h", "vol_6h", "vol_24h", "chg_h1",
                    "chg_h6", "chg_h24", "price_usd", "holders", "top10_pct", "rc_score", "platform", "dexId")},
                "breakout": {"vol_ratio": ratio, "ceiling": ceil, "candles": n},
                "links": {"dexscreener": row.get("pair_url"), "rugcheck": f"https://rugcheck.xyz/tokens/{mint}"},
                "reason": reason, "prev_reject": e.get("sources"),
            }
            if dry_run:
                log.info("DRY-RUN would push [突破重检] $%s %s", row.get("symbol"), mint)
                pushed += 1
                continue
            if not send_telegram(http, token, chat_id, msg, mint=mint, track=breakout.TRACK, kind="alert"):
                log.warning("breakout telegram failed for %s", mint[:12])
                continue
            pushed += 1
            bs["pushed"] += 1
            stats["tracks"][breakout.TRACK] = stats["tracks"].get(breakout.TRACK, 0) + 1
            susie_ok = post_susie_webhook(http, webhook, payload) if webhook else False
            e["last_push_ts"] = now_ts()
            prev = seen.get(mint) or {}
            seen[mint] = {"first_ts": prev.get("first_ts", now_ts()), "last_ts": now_ts(),
                          "last_mc": row.get("mc"), "track": breakout.TRACK, "had_critical": False,
                          "symbol": row.get("symbol"), "susie_ok": susie_ok}
            save_seen(seen)
            if sym_cd is not None:
                record_symbol_push(sym_cd, row.get("symbol"), mint, breakout.TRACK, float(row.get("mc") or 0) / 1e6)
                save_symbol_cooldown(cfg, sym_cd)
            try:
                alert_journal.append_alert(
                    track=breakout.TRACK, symbol=row.get("symbol"), mint=mint,
                    mc=row.get("mc"), liq=row.get("liq"), vol_1h=row.get("vol_1h"),
                    holders=row.get("holders"), price=row.get("price_usd"), reason=reason, tg_ok=True,
                    extra={"susie_ok": susie_ok, "vol_ratio": ratio, "ceiling": ceil, "liq_pools": row.get("liq_pools")},
                )
            except Exception:
                pass
            log.info("pushed [突破重检] $%s %s susie_ok=%s", row.get("symbol"), mint[:12], susie_ok)
        except Exception as ex:
            log.warning("breakout %s error: %s", mint[:12], ex)
    return pushed


def filter_symbol(sym: str, cfg: dict) -> bool:
    s = (sym or "").lower()
    for sub in cfg.get("exclude_symbols_substr") or []:
        if sub.lower() in s:
            return False
    if is_generic_symbol(sym, cfg):
        return False
    return True


def _hardgate_count(stats: Optional[dict], hgr: dict) -> None:
    if stats is None:
        return
    stats["hardgate_rejects"] = stats.get("hardgate_rejects", 0) + 1
    rules = stats.setdefault("hardgate_rules", {})
    keys = [r for r, _ in hgr["fails"]] or [f"缺{r}" for r, _ in hgr["missing"]]
    for r in keys:
        rules[r] = rules.get(r, 0) + 1


CARRY_PATH = BASE_DIR / "state" / "carry_candidates.json"


DEFAULT_SOURCE_PRIORITY = [
    "gt_trend_1h", "gt_trend_5m", "carry", "gt_trend_6h", "gt_h24_volume_usd_desc", "gt_h24_tx_count_desc",
    "gt_trend_24h", "gt_new", "dex_boost_latest", "dex_profiles", "dex_boost_top",
]


def interleave_candidates(src_lists: Dict[str, List[str]], priority: Optional[List[str]] = None) -> List[str]:
    """按源轮转交错（round-robin）：每圈按 priority 顺序各取一个未出现过的 mint。
    未列在 priority 里的源排在最后（按名字排序，结果确定）。"""
    pri = list(priority or DEFAULT_SOURCE_PRIORITY)
    names = [n for n in pri if src_lists.get(n)] + sorted(n for n in src_lists if n not in pri and src_lists.get(n))
    idx = {n: 0 for n in names}
    out: List[str] = []
    got: Set[str] = set()
    active = list(names)
    while active:
        nxt = []
        for n in active:
            lst = src_lists[n]
            i = idx[n]
            while i < len(lst) and lst[i] in got:
                i += 1
            if i < len(lst):
                got.add(lst[i])
                out.append(lst[i])
                i += 1
            idx[n] = i
            if i < len(lst):
                nxt.append(n)
        active = nxt
    return out


def select_candidates(src_lists: Dict[str, List[str]], cap: int, ok, neg_soft,
                      bypass: Set[str], priority: Optional[List[str]] = None) -> Tuple[List[str], List[str], Dict[str, str]]:
    """交错排序 → 过滤（已推过/热榜冷却/软负缓存）→ 截到 cap。
    ok(m)->str|None：返回跳过原因（None=可查）；neg_soft(m)->上次原因|None；bypass 内的 mint 不吃软负缓存。
    返回 (本轮检查, 名额外尾巴, 跳过原因)。"""
    ordered = interleave_candidates(src_lists, priority)
    skips: Dict[str, str] = {}
    keep: List[str] = []
    for m in ordered:
        why = ok(m)
        if why:
            skips[m] = why
            continue
        if m not in bypass:
            prev = neg_soft(m)
            if prev:
                skips[m] = "neg_cache:" + str(prev)
                continue
        keep.append(m)
    return keep[:cap], keep[cap:], skips


def load_carry(max_age_s: float = 3600.0) -> List[str]:
    """上轮因单轮预算/休眠没检查完的候选（≤1h 内）。"""
    try:
        d = json.loads(CARRY_PATH.read_text(encoding="utf-8"))
        if now_ts() - float(d.get("ts") or 0) > max_age_s:
            return []
        return [m for m in d.get("mints") or [] if isinstance(m, str)]
    except Exception:
        return []


def save_carry(mints: List[str]) -> None:
    try:
        CARRY_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CARRY_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({"ts": now_ts(), "mints": list(dict.fromkeys(mints))}, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(CARRY_PATH)
    except Exception as e:
        log.warning("carry save failed: %s", e)


def process_round(cfg: dict, http: Http, seen: dict, token: str, dry_run: bool = False,
                  stats: Optional[dict] = None, sm: Any = None,
                  deadline: Optional[float] = None) -> int:
    """Return number of pushes. Fills `stats` (collected/evaluated/known_skip/tracks/failed_sources).
    deadline: wall-clock epoch seconds; when exceeded, skip remaining mints but still finish summary paths.
    """
    liqsum.configure(cfg)
    if stats is None:
        stats = {}
    stats.update({"collected": 0, "evaluated": 0, "known_skip": 0,
                  "tracks": {"激进": 0, "稳健": 0, "双轨": 0, "爆火名": 0, "二段": 0, "热榜": 0, "RH": 0, "突破重检": 0}, "failed_sources": [],
                  "hardgate_rejects": 0, "hardgate_blocked": 0, "hardgate_rules": {},
                  "hotlist_veto": 0, "symbol_cooldown_skip": 0, "generic_skip": 0})
    chat_id = int(cfg["telegram"]["chat_id"])
    dedupe_h = float(cfg["scan"]["dedupe_hours"])
    rpc = cfg.get("solana_rpc") or "https://api.mainnet-beta.solana.com"
    webhook = os.environ.get("SUSIE_WEBHOOK_URL") or (cfg.get("susie_webhook_url") or "")
    webhook = webhook.strip()
    viral_cfg = cfg.get("viral") or {}
    viral_enabled = bool(viral_cfg.get("enabled"))
    viral_window_h = float(viral_cfg.get("peer_window_hours", 6))
    viral_sightings = load_viral_sightings() if viral_enabled else {}
    second_cfg = cfg.get("second") or {}
    second_enabled = bool(second_cfg.get("enabled"))
    second_max = int(second_cfg.get("max_pushes_per_round", 2))
    second_pushed = 0
    hot_cfg = cfg.get("hotlist") or {}
    hot_enabled = bool(hot_cfg.get("enabled"))
    hot_dedupe_h = float(hot_cfg.get("dedupe_hours", 24))
    hot_state = load_hotlist_state() if hot_enabled else {}
    hot_cands: List[Tuple[float, str, dict, str, List[str], str]] = []
    try:
        import evolve72h as _e72_confirm
        confirm_st = _e72_confirm.load_aggressive_confirm(cfg)
    except Exception:
        confirm_st = {}
    sym_cd = load_symbol_cooldown(cfg)
    prune_symbol_cooldown(sym_cd, cfg)
    round_t0 = now_ts()
    # 【突破重检】观察名单：本轮被否决的候选记入（breakout_recheck.enabled 关 → 不记不查）
    bw_on = breakout.enabled(cfg)
    bw_c = breakout.cfg_of(cfg)
    bw_path = breakout.state_path(cfg)
    bw_state = breakout.load_state(bw_path) if bw_on else {"watch": {}}

    def _bw(m: str, r: dict, why: str) -> None:
        if bw_on and (bw_c.get("sources") or {}).get("veto", True):
            try:
                breakout.add(bw_state, m, symbol=r.get("symbol"), source=why)
            except Exception:
                pass
    ignore_set = set(cfg.get("ignore_mints") or [])

    suspend_gap = float((cfg.get("scan") or {}).get("suspend_gap_seconds") or 240)
    _last_chk = [round_t0]

    def _timed_out(where: str = "") -> bool:
        if deadline is None:
            return False
        t_now = now_ts()
        gap = t_now - _last_chk[0]
        _last_chk[0] = t_now
        if gap > suspend_gap and not stats.get("suspend_gap_s"):
            # box 休眠：两次检查之间墙钟跳了几分钟到几小时 → 本轮数据已过时，结束本轮，剩余候选顺延到下一轮
            stats["suspend_gap_s"] = int(gap)
            stats["round_timed_out"] = True
            stats["round_timeout_s"] = int(float((cfg.get("scan") or {}).get("round_timeout_seconds") or 270))
            log.warning("box suspend detected at %s: wall-clock gap %.0fs — end round, carry remaining", where or "?", gap)
            return True
        if t_now >= deadline:
            if not stats.get("round_timed_out"):
                stats["round_timed_out"] = True
                stats["round_timeout_s"] = int(deadline - round_t0 + (now_ts() - round_t0))
                # better: store configured timeout
                try:
                    stats["round_timeout_s"] = int(float((cfg.get("scan") or {}).get("round_timeout_seconds") or 270))
                except Exception:
                    stats["round_timeout_s"] = 270
                log.warning("round timeout fuse at %s — skip remaining", where or "?")
            return True
        return False

    if not dry_run:
        try:
            flush_susie_outbox(http)
        except Exception as e:
            log.warning("outbox flush error: %s", e)
        try:
            stats["tg_outbox"] = flush_tg_outbox(http, token, seen)
        except Exception as e:
            log.warning("tg outbox flush error: %s", e)

    src_lists: Dict[str, List[str]] = {}
    all_mints = collect_mints(http, cfg, stats, src_lists=src_lists)
    hot_mints: List[str] = []
    if hot_enabled:
        try:
            hot_mints = collect_hot_mints(http, cfg, stats, src_lists=src_lists)
        except Exception as e:
            log.warning("hotlist: collect failed: %s", e)
    hot_set = set(hot_mints)

    def _hot_recheck(m: str) -> bool:
        """已推过(seen)的 CA：仅热榜轨可在上次推送 ≥dedupe_hours 后复评（再热/二段）。"""
        if not hot_enabled or m not in seen:
            return False
        last = float((seen.get(m) or {}).get("last_ts") or 0)
        return now_ts() - last >= hot_dedupe_h * 3600

    def _ok(m: str) -> bool:
        return (m not in seen or _hot_recheck(m)) and not (hot_enabled and hotlist_recent(hot_state, m, hot_dedupe_h))

    # 2026-11-04 missfix（Kyxos 批准）：按源轮转交错（GT 1h/5m 热度在前）、软负缓存、名额外尾巴顺延下一轮
    scan_c = cfg.get("scan") or {}
    carry = [m for m in load_carry() if m not in ignore_set] if not dry_run else []
    if carry:
        src_lists["carry"] = carry
    cap = int(stats.get("cap") or 80)
    neg_c = (cfg.get("quota") or {}).get("negative_cache") or {}
    soft_ttl = float(neg_c.get("soft_reject_ttl_s") or 0) if (cfg.get("quota") or {}).get("enabled", True) else 0.0
    bypass = set()
    for bs in (scan_c.get("neg_cache_bypass_sources") or ["gt_trend_1h", "gt_trend_5m"]):
        bypass.update(src_lists.get(bs) or [])

    def _skip_why(m: str) -> Optional[str]:
        if m in seen and not _hot_recheck(m):
            return "already_pushed"
        if hot_enabled and hotlist_recent(hot_state, m, hot_dedupe_h):
            return "hot_dedupe"
        return None

    def _neg_soft(m: str) -> Optional[str]:
        if soft_ttl <= 0:
            return None
        v = callmeter.METER.cache.get("nsoft:" + m)
        if v is callmeter.MISS:
            return None
        return candidate_trace.usable_soft_neg(v)

    mints, cap_tail, pre_skips = select_candidates(
        src_lists, cap, _skip_why, _neg_soft, bypass, scan_c.get("source_priority"))
    mint_srcs: Dict[str, List[str]] = {}
    for sname, lst in src_lists.items():
        for m in lst:
            mint_srcs.setdefault(m, []).append(sname)
    stats["collected"] = len(mint_srcs)
    stats["known_skip"] = sum(1 for v in pre_skips.values() if not v.startswith("neg_cache:"))
    stats["neg_soft_skip"] = sum(1 for v in pre_skips.values() if v.startswith("neg_cache:"))
    stats["cut_by_cap"] = len(cap_tail)
    stats["carried_in"] = len(carry)
    stats["hot_evaluated"] = sum(1 for m in mints if m in hot_set)
    stats["evaluated"] = len(mints)
    trace_o: Dict[str, str] = dict(pre_skips)
    for m in cap_tail:
        trace_o[m] = "cut_by_cap"
    rank_of = {m: i + 1 for i, m in enumerate(mints + cap_tail)}
    sym_of: Dict[str, str] = {}
    pushed = 0
    qcfg = cfg.get("quota") or {}
    # 合并查询：本轮候选一次性按 30 个/批拉 DexScreener，替代逐个单查（同一 pair 选择逻辑）
    if qcfg.get("enabled", True) and qcfg.get("ds_batch_enrich", True) and mints:
        try:
            stats["ds_batch"] = http.prefetch_ds_tokens(mints, int(qcfg.get("ds_batch_size") or 30))
            log.info("quota: ds batch prefetch %s", stats["ds_batch"])
        except Exception as e:
            log.warning("quota: ds batch prefetch failed (fallback to single): %s", e)
    neg = qcfg.get("negative_cache") or {}
    neg_hard_ttl = float(neg.get("hard_reject_ttl_s") or 0) if qcfg.get("enabled", True) else 0.0
    neg_crit_ttl = float(neg.get("critical_ttl_s") or 0) if qcfg.get("enabled", True) else 0.0

    def _neg_set(m: str, why: str, ttl: float) -> None:
        if ttl > 0:
            callmeter.METER.cache.set("neg:" + m, why, ttl)

    # 软预筛年龄上限 = 所有启用轨的最大值（含热榜 504h、爆火名）
    age_soft_max = float(cfg["steady"]["age_hours_max"])
    if second_enabled:
        age_soft_max = max(age_soft_max, float(second_cfg.get("age_hours_max", age_soft_max)))
    if hot_enabled:
        age_soft_max = max(age_soft_max, float(hot_cfg.get("age_hours_max", 504)))
    if viral_enabled:
        age_soft_max = max(age_soft_max, float(viral_cfg.get("age_hours_max", 18)))

    carry_out: List[str] = list(cap_tail)
    for mi, mint in enumerate(mints):
        if _timed_out("mint-loop"):
            carry_out = list(mints[mi:]) + list(cap_tail)
            for m in mints[mi:]:
                trace_o[m] = "timeout_carry"
            break
        cur = {"o": "?"}
        trace_o[mint] = "?"
        try:
            # Hard discard: same CA already pushed → skip (热榜复评除外，且只走热榜轨)
            hot_only = False
            if mint in seen:
                if not _hot_recheck(mint):
                    continue
                hot_only = True
            row = enrich_dexscreener(http, mint)
            if not row:
                cur["o"] = "no_ds_data"
                continue
            sym_of[mint] = str(row.get("symbol") or "")
            if sm is not None:
                try:
                    sm.observe(row)
                except Exception as e:
                    log.warning("smart: observe failed: %s", e)
            if viral_enabled and not hot_only:
                try:
                    record_viral_sighting(viral_sightings, row, viral_window_h)
                except Exception as e:
                    log.warning("viral: sighting failed: %s", e)
            if is_generic_symbol(row.get("symbol"), cfg):
                stats["generic_skip"] = stats.get("generic_skip", 0) + 1
                cur["o"] = "prefilter:generic"
                continue
            if not filter_symbol(row.get("symbol") or "", cfg):
                cur["o"] = "prefilter:symbol"
                continue
            nc_why = reliab.name_collision(row.get("symbol"), row.get("name"), cfg)
            if nc_why:
                stats["name_collision_skip"] = stats.get("name_collision_skip", 0) + 1
                stats.setdefault("name_collision_syms", []).append(str(row.get("symbol")))
                log.info("name_collision skip $%s %s: %s", row.get("symbol"), mint[:12], nc_why)
                cur["o"] = "prefilter:name_collision"
                continue

            # Soft prefilter: skip obvious garbage before RPC/RugCheck to save QPS
            mc = row.get("mc")
            age = row.get("age_h")
            liq = row.get("liq")
            # 热榜分档去重：预筛仍按 dedupe_hours=24；拿到币龄后，>72h 的按 72h 补拦。
            if hot_enabled and hotlist_dedupe_blocked(hot_cfg, age, mint, hot_state, seen):
                cur["o"] = "hot_dedupe"
                continue
            if mc is None or mc < cfg["aggressive"]["mc_min"] * 0.5:
                cur["o"] = "prefilter:mc_low"
                continue
            if age is not None and age > age_soft_max:
                cur["o"] = "prefilter:age_old"
                continue
            if liq is not None and liq < cfg["aggressive"]["liq_min"] * 0.5:
                cur["o"] = "prefilter:liq_low"
                continue

            # Only call RugCheck + RPC for candidates near any track window
            near_agg = (
                age is not None
                and cfg["aggressive"]["age_hours_min"] * 0.5
                <= age
                <= cfg["aggressive"]["age_hours_max"] * 1.2
            )
            near_std = (
                age is not None
                and cfg["steady"]["age_hours_min"] * 0.5
                <= age
                <= cfg["steady"]["age_hours_max"] * 1.1
            )
            near_second = (
                second_enabled
                and age is not None
                and float(second_cfg.get("age_hours_min", 6)) * 0.8
                <= age
                <= float(second_cfg.get("age_hours_max", 72)) * 1.05
            )
            near_hot = False
            if hot_enabled:
                near_hot = hotlist_window_ok(row, cfg)[0]
            if hot_only:
                near_agg = near_std = near_second = False
            if not (near_agg or near_std or near_second or near_hot):
                young = age is None or age < float(cfg["aggressive"]["age_hours_min"]) * 0.5
                cur["o"] = "prefilter:age_young" if young else "window"
                continue

            # Quick volume gate before expensive calls
            vol_gate = (
                row["vol_1h"] >= cfg["aggressive"]["vol_1h_min"] * 0.5
                or (
                    row["vol_5m"] >= cfg["aggressive"]["vol_5m_min"] * 0.5
                    and row["buys_5m"] >= 4
                )
            )
            if second_enabled and not vol_gate:
                vol_gate = row["vol_1h"] >= float(second_cfg.get("vol_1h_min", 30000)) * 0.5
            if near_hot:
                vol_gate = True  # hotlist_window_ok 已含 vol_1h_min
            if not vol_gate:
                cur["o"] = "prefilter:vol_low"
                continue

            # 负缓存：近期已确认「权限未放弃 / rugged / critical」的 CA 不再重复打 RPC+RugCheck（只会少推，不会多推）
            neg_hit = callmeter.METER.cache.get("neg:" + mint)
            if neg_hit is not callmeter.MISS:
                stats["neg_cache_skip"] = stats.get("neg_cache_skip", 0) + 1
                cur["o"] = "neg_cache:" + str(neg_hit)
                continue

            auth = check_rpc_authorities(http, rpc, mint)
            # Prefer RPC; fall back later from rugcheck
            mint_auth = auth.get("mintAuthority")
            freeze_auth = auth.get("freezeAuthority")

            rc = rugcheck_report(http, mint)
            if rc is None:
                log.info("RugCheck miss %s — skip this round (缺数据≠通过)", mint[:8])
                stats["rugcheck_miss"] = stats.get("rugcheck_miss", 0) + 1
                cur["o"] = "rugcheck_miss"
                continue
            if sm is not None and rc.get("creator"):
                try:
                    sm.observe(row, creator=rc.get("creator"))
                except Exception as e:
                    log.warning("smart: observe failed: %s", e)

            if mint_auth == "unknown":
                mint_auth = rc.get("mintAuthority")
            if freeze_auth == "unknown":
                freeze_auth = rc.get("freezeAuthority")

            # Authorities must be null
            if mint_auth is not None or freeze_auth is not None:
                log.debug("auth fail %s mint=%s freeze=%s", mint[:8], mint_auth, freeze_auth)
                stats["reject_auth"] = stats.get("reject_auth", 0) + 1
                _neg_set(mint, "auth", neg_hard_ttl)
                cur["o"] = "gate:auth"
                continue

            if rc.get("rugged"):
                stats["reject_rugged"] = stats.get("reject_rugged", 0) + 1
                _neg_set(mint, "rugged", neg_hard_ttl)
                cur["o"] = "gate:rugged"
                continue
            if rc.get("critical"):
                # Hard discard policy: never re-push known CA; Critical also never first-pushes
                stats["reject_critical"] = stats.get("reject_critical", 0) + 1
                _neg_set(mint, "critical", neg_crit_ttl)
                cur["o"] = "gate:critical"
                continue

            score = rc.get("score_normalised")
            row.update(
                {
                    "holders": rc.get("holders"),
                    "top10_pct": rc.get("top10_pct"),
                    "rc_score": score,
                    "risk_names": [r.get("name") for r in (rc.get("risks") or []) if r.get("name")],
                    "mintAuthority": mint_auth,
                    "freezeAuthority": freeze_auth,
                    "transfer_fee_pct": auth.get("transfer_fee_pct"),
                    "lp_status": rc.get("lp_status"),
                    "lp_locked_pct": rc.get("lp_locked_pct"),
                }
            )

            # ---- 硬门槛（零成本一票否决）：先算，过轨后再拦，便于统计「拦下本会推送」 ----
            hg_cfg = hardgate.merged_cfg(cfg)
            raw_rc = rc.get("raw") or {}
            row["hg_holders"] = hardgate.extract_nonpool_holders(raw_rc, hg_cfg.get("exclude_owners"))
            row["hg_insiders"] = raw_rc.get("graphInsidersDetected")
            hgr = hardgate.evaluate(row, cfg)
            if not hgr["ok"]:
                _hardgate_count(stats, hgr)
                log.info("hardgate reject $%s %s: %s", row.get("symbol"), mint[:12], hardgate.fmt_fails(hgr))
            elif hgr["missing"]:
                log.info("hardgate missing $%s %s: %s", row.get("symbol"), mint[:12],
                         "; ".join(f"{r}:{d}" for r, d in hgr["missing"]))

            def _try_hot() -> None:
                """主轨/二段都不推时，热榜候选入池（轮末排序，每轮最多 N 条）。"""
                if not near_hot:
                    return
                hs_max = float(hot_cfg.get("score_max", 35))
                if score is not None and score > hs_max:
                    log.info("hotlist skip $%s %s: RC score %s", row.get("symbol"), mint[:12], score)
                    cur["o"] = "hot_veto:rc_score"
                    return
                hot_rules = [r for r in ["uniform", "insiders", "concentration", "liq_mc", "vol_liq"]
                             if r not in (hot_cfg.get("hardgate_skip_rules") or ["vol_liq"])]
                hgr_h = hardgate.evaluate(row, hotlist_hg_cfg(cfg), rules=hot_rules)
                if not hgr_h["ok"]:
                    _hardgate_count(stats, hgr_h)
                    stats["hardgate_blocked"] = stats.get("hardgate_blocked", 0) + 1
                    stats["hotlist_veto"] = stats.get("hotlist_veto", 0) + 1
                    log.info("hardgate VETO [热榜] $%s %s would-push blocked: %s", row.get("symbol"),
                             mint[:12], hardgate.fmt_fails(hgr_h))
                    _bw(mint, row, "hardgate:热榜")
                    cur["o"] = "hot_veto:" + "/".join(r for r, _ in hgr_h.get("fails") or [])
                    return
                t_f = tighten.for_track(row, cfg, "热榜")
                if t_f:
                    tighten.count(stats, t_f)
                    log.info("tighten VETO [热榜] $%s %s: %s", row.get("symbol"), mint[:12], tighten.fmt(t_f))
                    _bw(mint, row, "tighten:热榜")
                    cur["o"] = "tighten:热榜"
                    return
                has_sig, hscore, sig, warn = hotlist_signal(row, cfg, hot_src=mint in hot_set)
                if hot_cfg.get("require_signal", True) and not has_sig:
                    log.info("hotlist no-signal $%s %s h1=%s h6=%s h24=%s v1h=%s v6h=%s",
                             row.get("symbol"), mint[:12], row.get("chg_h1"), row.get("chg_h6"),
                             row.get("chg_h24"), fmt_usd(row.get("vol_1h")), fmt_usd(row.get("vol_6h")))
                    cur["o"] = "hot_nosignal"
                    return
                flag = hardgate.flag_text(hgr_h, cfg)
                why = (f"{'/'.join(sig)}·年龄{fmt_age(row.get('age_h'))}·MC{fmt_usd(row.get('mc'))}"
                       f"·Liq{fmt_usd(row.get('liq'))}·v1h{fmt_usd(row.get('vol_1h'))}"
                       + ("·热榜源" if mint in hot_set else "") + (f"·{flag}" if flag else ""))
                hot_cands.append((hscore, mint, dict(row), why, sig, warn))
                cur["o"] = "hot_cand"
                log.info("hotlist candidate $%s %s score=%.1f sig=%s %s", row.get("symbol"), mint[:12],
                         hscore, sig, warn)

            if hot_only:
                cur["o"] = "hot_recheck_nowindow"
                _try_hot()
                continue

            ok_a, why_a = passes_aggressive(row, cfg)
            ok_s, why_s = passes_steady(row, cfg)
            try:
                import evolve72h as _e72
                slack = float(((cfg.get("near_miss") or {}).get("slack") or 0.15))
                a = cfg.get("aggressive") or {}
                if not ok_a:
                    _e72.maybe_near_miss_numeric(
                        track="激进", symbol=row.get("symbol"), mint=mint,
                        gate="mc_min", value=row.get("mc"), threshold=a.get("mc_min"),
                        mode="below", slack=slack, cfg=cfg)
                    _e72.maybe_near_miss_numeric(
                        track="激进", symbol=row.get("symbol"), mint=mint,
                        gate="liq_min", value=row.get("liq"), threshold=a.get("liq_min"),
                        mode="below", slack=slack, cfg=cfg)
                    _e72.maybe_near_miss_numeric(
                        track="激进", symbol=row.get("symbol"), mint=mint,
                        gate="vol1h_liq", value=(float(row.get("vol_1h") or 0) / float(row["liq"])) if row.get("liq") else None,
                        threshold=a.get("vol1h_liq_max"), mode="above", slack=slack, cfg=cfg)
            except Exception:
                pass

            # Score gates
            if ok_a and score is not None and score > cfg["public"]["aggressive_score_max"]:
                ok_a = False
                why_a = f"RC score {score}"
            if ok_s and score is not None and score > cfg["public"]["steady_score_max"]:
                ok_s = False
                why_s = f"RC score {score}"

            # 2026-11-16：激进轨池龄 <2h 短窗确认须同时满足持有人增长+买压（最低币龄仍 0.5；窗口仍 2h）
            if ok_a:
                try:
                    import evolve72h as _e72c
                    ok_c, why_c, c_info = _e72c.aggressive_confirm_ok(
                        row, cfg, confirm_st)
                    if not ok_c:
                        ok_a = False
                        why_a = why_c
                        _e72c.record_near_miss(
                            track="激进", symbol=row.get("symbol"), mint=mint,
                            gate=why_c, value=row.get("age_h"),
                            threshold=(cfg.get("aggressive") or {}).get("confirm_under_hours", 2),
                            detail="短窗确认未过: " + ",".join(
                                k for k in ("holder_growth", "buy_pressure")
                                if not c_info.get(k)
                            ) + f" n_prior={c_info.get('n_prior')}",
                            cfg=cfg,
                        )
                        log.info("aggressive confirm VETO $%s %s: %s %s",
                                 row.get("symbol"), mint[:12], why_c, c_info)
                except Exception as e:
                    log.warning("aggressive confirm error %s: %s", mint[:8], e)

            if not ok_a and not ok_s:
                # 主轨未过 → 尝试二段（不与主轨同推；主轨优先）
                cur["o"] = "no_track"
                if not second_enabled or second_pushed >= second_max:
                    _try_hot()
                    continue
                ok_2, why_2 = passes_second(row, cfg)
                if ok_2 and score is not None and score > float(second_cfg.get("score_max", 35)):
                    ok_2 = False
                    why_2 = f"RC score {score}"
                if not ok_2:
                    _try_hot()
                    continue
                track = "二段"
                reason = why_2
            elif ok_a and ok_s:
                track = "双轨"
                reason = f"两档都过·{why_a}"
            elif ok_a:
                track = "激进"
                reason = (
                    f"新池{fmt_age(age)}·MC{fmt_usd(mc)}·Liq{fmt_usd(liq)}"
                    f"·v1h{fmt_usd(row['vol_1h'])}·RC OK"
                )
            else:
                track = "稳健"
                reason = (
                    f"年龄{fmt_age(age)}·MC{fmt_usd(mc)}·Liq{fmt_usd(liq)}"
                    f"·v1h{fmt_usd(row['vol_1h'])}·RC OK"
                )

            if not hgr["ok"]:
                stats["hardgate_blocked"] = stats.get("hardgate_blocked", 0) + 1
                log.info("hardgate VETO [%s] $%s %s would-push blocked: %s", track, row.get("symbol"),
                         mint[:12], hardgate.fmt_fails(hgr))
                _bw(mint, row, f"hardgate:{track}")
                cur["o"] = f"gate:{track}:" + "/".join(r for r, _ in hgr.get("fails") or [])
                _try_hot()
                continue
            t_f = tighten.for_track(row, cfg, track)
            if t_f:
                tighten.count(stats, t_f)
                log.info("tighten VETO [%s] $%s %s would-push blocked: %s", track, row.get("symbol"),
                         mint[:12], tighten.fmt(t_f))
                _bw(mint, row, f"tighten:{track}")
                cur["o"] = f"tighten:{track}"
                _try_hot()
                continue
            hg_flag = hardgate.flag_text(hgr, cfg)
            if hg_flag:
                reason = f"{reason}·{hg_flag}"

            notify, tag = should_notify(seen, mint, mc, False, dedupe_h)
            if not notify:
                cur["o"] = "dedupe"
                continue

            # 同名冷却：N 小时内同 symbol 已推其他 mint → 跳过（分数破纪录除外）
            score_hint = float(mc or 0) / 1e6
            blocked, bwhy = symbol_cooldown_blocks(sym_cd, cfg, row.get("symbol"), mint, score_hint)
            if blocked:
                stats["symbol_cooldown_skip"] = stats.get("symbol_cooldown_skip", 0) + 1
                log.info("symbol_cooldown skip [%s] $%s %s: %s", track, row.get("symbol"), mint[:12], bwhy)
                cur["o"] = "symbol_cooldown"
                _try_hot()
                continue
            if bwhy:
                reason = f"{reason}·{bwhy}"

            smart_found: List[str] = []
            smart_line = ""
            if sm is not None:
                try:
                    smart_found = sm.tag(row)
                    if smart_found:
                        smart_line = sm.tag_line(smart_found)
                        log.info("smart: %s $%s", smart_line, row.get("symbol"))
                except Exception as e:
                    log.warning("smart: tag failed %s: %s", mint[:8], e)
                    smart_found, smart_line = [], ""
            msg = build_message(track, row, reason, smart_line)
            msg = alert_journal.annotate(msg, alert_journal.repeat_block(mint, {
                "mc": row.get("mc"), "liq": row.get("liq"), "holders": row.get("holders"),
                "vol_1h": row.get("vol_1h"), "price": row.get("price_usd"), "track": track,
                "smart_n": len(smart_found)}, seen.get(mint)))
            msg = same_name.annotate_message(msg, http, symbol=row.get("symbol"), mint=mint, chain="solana", cfg=cfg)
            payload = {
                "track": track,
                "symbol": row.get("symbol"),
                "ca": mint,
                "metrics": {
                    "mc": row.get("mc"),
                    "liq": row.get("liq"),
                    "vol_1h": row.get("vol_1h"),
                    "vol_5m": row.get("vol_5m"),
                    "buys_1h": row.get("buys_1h"),
                    "sells_1h": row.get("sells_1h"),
                    "buys_sells": row.get("buys_sells"),
                    "age_h": row.get("age_h"),
                    "holders": row.get("holders"),
                    "top10_pct": row.get("top10_pct"),
                    "rc_score": row.get("rc_score"),
                    "platform": row.get("platform"),
                    "dexId": row.get("dexId"),
                },
                "links": {
                    "dexscreener": row.get("pair_url"),
                    "rugcheck": f"https://rugcheck.xyz/tokens/{mint}",
                },
                "reason": reason,
                "dedupe_tag": tag,
                "smart_buyers": smart_found,
                "hardgate_flag": hg_flag,
            }

            if dry_run:
                log.info("DRY-RUN would push [%s] $%s %s", track, row.get("symbol"), mint)
                cur["o"] = f"pushed:{track}(dry)"
                pushed += 1
                if track == "二段":
                    second_pushed += 1
                continue

            cur["o"] = "tg_fail"
            if send_telegram(http, token, chat_id, msg, mint=mint, track=track, kind="alert"):
                cur["o"] = f"pushed:{track}"
                pushed += 1
                stats["tracks"][track] = stats["tracks"].get(track, 0) + 1
                if track == "二段":
                    second_pushed += 1
                susie_ok = False
                if webhook:
                    susie_ok = post_susie_webhook(http, webhook, payload)
                prev = seen.get(mint) or {}
                seen[mint] = {
                    "first_ts": prev.get("first_ts", now_ts()),
                    "last_ts": now_ts(),
                    "last_mc": mc,
                    "track": track,
                    "had_critical": False,
                    "symbol": row.get("symbol"),
                    "susie_ok": susie_ok,
                }
                save_seen(seen)
                record_symbol_push(sym_cd, row.get("symbol"), mint, track, score_hint)
                save_symbol_cooldown(cfg, sym_cd)
                try:
                    alert_journal.append_alert(
                        track=track, symbol=row.get("symbol"), mint=mint,
                        mc=row.get("mc"), liq=row.get("liq"), vol_1h=row.get("vol_1h"),
                        holders=row.get("holders"), price=row.get("price_usd"),
                        reason=reason, tg_ok=True,
                        extra={"susie_ok": susie_ok, "smart_n": len(smart_found)},
                    )
                except Exception:
                    pass
                log.info(
                    "pushed [%s] $%s %s susie_ok=%s",
                    track,
                    row.get("symbol"),
                    mint[:12],
                    susie_ok,
                )

        except Exception as e:
            log.warning("mint %s error: %s\n%s", mint[:12], e, traceback.format_exc())
            cur["o"] = "error"
            continue
        finally:
            trace_o[mint] = cur["o"]
            # 软负缓存：硬门槛/窗口/预筛没过 → N 分钟内不再占名额（GT 1h/5m 热度源里的不受影响）
            if soft_ttl > 0 and not dry_run and candidate_trace.soft_neg_eligible(cur["o"]):
                callmeter.METER.cache.set("nsoft:" + mint, cur["o"], soft_ttl)

    if not dry_run:
        save_carry(carry_out)
    stats["carried_out"] = len(carry_out)
    if carry_out:
        log.info("round budget: %d candidates carried to next round", len(carry_out))

    if hot_enabled and hot_cands:
        try:
            pushed += push_hotlist(cfg, http, token, chat_id, webhook, hot_cands, hot_state, seen,
                                   dry_run=dry_run, stats=stats, sym_cd=sym_cd)
        except Exception as e:
            log.warning("hotlist: push failed: %s\n%s", e, traceback.format_exc())
    elif hot_enabled:
        log.info("hotlist: 0 candidates this round")
    for _hs, _m, *_ in hot_cands:
        try:
            if float((hot_state.get(_m) or {}).get("ts") or 0) >= round_t0:
                trace_o[_m] = "pushed:热榜" + ("(dry)" if dry_run else "")
        except Exception:
            pass
    try:
        tr_cfg = cfg.get("candidate_trace") or {}
        if tr_cfg.get("enabled", True) and not dry_run:
            rn = stats.get("round_n")
            t_now = now_ts()
            candidate_trace.append_rows(
                {"ts": round(t_now, 1), "round": rn, "mint": m, "sym": sym_of.get(m, ""),
                 "src": mint_srcs.get(m) or [], "rank": rank_of.get(m), "o": o}
                for m, o in trace_o.items())
            if int(rn or 0) % int(tr_cfg.get("prune_every_rounds") or 12) == 1:
                candidate_trace.prune(keep_s=float(tr_cfg.get("keep_hours") or 72) * 3600)
    except Exception as e:
        log.warning("candidate_trace failed: %s", e)

    try:
        import evolve72h as _e72_confirm_save
        if not dry_run:
            _e72_confirm_save.save_aggressive_confirm(confirm_st, cfg)
    except Exception as e:
        log.warning("aggressive confirm save failed: %s", e)

    # 热榜当日累计：push=0 且 veto 多 →【扫完】说明
    if hot_enabled:
        try:
            day = datetime.now(BJ_TZ).strftime("%F")
            day_st = hot_state.setdefault("_day", {})
            if day_st.get("day") != day:
                day_st = {"day": day, "push": 0, "veto": 0}
                hot_state["_day"] = day_st
            day_st["push"] = int(day_st.get("push") or 0) + int((stats.get("tracks") or {}).get("热榜") or 0)
            day_st["veto"] = int(day_st.get("veto") or 0) + int(stats.get("hotlist_veto") or 0)
            save_hotlist_state(hot_state)
            min_v = int((cfg.get("hotlist") or {}).get("zero_push_min_veto") or 3)
            if (cfg.get("hotlist") or {}).get("zero_push_note", True) and day_st["push"] == 0 and day_st["veto"] >= min_v:
                stats["hotlist_zero_push_note"] = (
                    f"热榜今日推送 0（硬门槛否决累计 {day_st['veto']}）：多半卡在关联地址/分仓/筹码或无发酵信号，非源挂掉"
                )
        except Exception as e:
            log.warning("hotlist day-stat failed: %s", e)

    if viral_enabled and not stats.get("round_timed_out"):
        try:
            vp = evaluate_and_push_viral(
                cfg, http, seen, token, viral_sightings, dry_run=dry_run, stats=stats, sym_cd=sym_cd
            )
            pushed += vp
            if vp:
                log.info("viral: pushed %d this round", vp)
        except Exception as e:
            log.warning("viral: evaluate failed: %s", e)
            try:
                save_viral_sightings(viral_sightings)
            except Exception:
                pass
    elif viral_sightings:
        try:
            save_viral_sightings(viral_sightings)
        except Exception:
            pass

    if stats.get("round_timed_out") and viral_enabled:
        skipped = stats.setdefault("skipped_lanes", [])
        if "爆火名" not in skipped:
            skipped.append("爆火名")

    if sm is not None:
        try:
            if not stats.get("round_timed_out"):
                sm.sample()
        except Exception as e:
            log.warning("smart: sampling failed: %s", e)

    # 热榜 GT 源：聪明钱采样之后再刷新缓存（下一轮使用），避免抢 GT 免费额度
    if hot_enabled:
        try:
            if (deadline is None or now_ts() < deadline) and not stats.get("round_timed_out"):
                time.sleep(float(hot_cfg.get("gt_after_smart_sleep_s", 6)))
                collect_hot_mints(http, cfg, None, gt_live=True)
            elif stats.get("round_timed_out"):
                skipped = stats.setdefault("skipped_lanes", [])
                if "热榜GT刷新" not in skipped:
                    skipped.append("热榜GT刷新")
        except Exception as e:
            log.warning("hotlist: GT cache refresh failed: %s", e)
        if sm is not None:
            try:
                sm.maybe_evaluate()
            except Exception as e:
                log.warning("smart: eval failed: %s", e)
            try:
                sm.save()
            except Exception as e:
                log.warning("smart: save failed: %s", e)
            stats["smart_wallets"] = len(sm.smart_set())
            stats["smart_sampled"] = sm.sampled_this_round
            stats["smart_tracked"] = len(sm.early)

    # 【RH】Robinhood 链扫轨（零 Grok）；Solana 专用门槛跳过；默认不推 Susie
    # 2026-11-01：单轮超时则跳过低优先级 RH，记「本轮部分超时」
    if rh_scan is not None and rh_scan.enabled(cfg):
        if stats.get("round_timed_out"):
            skipped = stats.setdefault("skipped_lanes", [])
            if "RH" not in skipped:
                skipped.append("RH")
            log.info("rh_scan: skipped due to round timeout")
        else:
            try:
                rp = rh_scan.process_rh_round(
                    cfg, http, seen, token, chat_id,
                    send_tg=send_telegram,
                    dry_run=bool(dry_run),
                    stats=stats,
                    post_susie=post_susie_webhook if not dry_run else None,
                    webhook="" if dry_run else webhook,
                    tg_helpers={"esc": _tg_esc, "code": _tg_code, "a": _tg_a},
                )
                pushed += int(rp or 0)
                if not dry_run:
                    save_seen(seen)
            except Exception as e:
                log.warning("rh_scan: failed: %s", e)
                stats["rh_error"] = str(e)

    # 【突破重检】每轮顺带复查观察名单（超时轮跳过；失败不影响主扫）
    if bw_on:
        try:
            if (bw_c.get("sources") or {}).get("near_miss", True):
                nm_path = Path(str((cfg.get("near_miss") or {}).get("state_file") or "state/near_miss.jsonl"))
                nm_path = nm_path if nm_path.is_absolute() else BASE_DIR / nm_path
                breakout.ingest_near_miss(bw_state, nm_path, hours=float(bw_c["watch_hours"]))
            pr = breakout.prune(bw_state, hours=float(bw_c["watch_hours"]), seen=seen,
                                max_watch=int(bw_c["max_watch"]))
            if stats.get("round_timed_out"):
                skipped = stats.setdefault("skipped_lanes", [])
                if "突破重检" not in skipped:
                    skipped.append("突破重检")
            else:
                pushed += run_breakout_recheck(cfg, http, seen, token, chat_id, webhook, bw_state,
                                               dry_run=dry_run, stats=stats, sym_cd=sym_cd, deadline=deadline)
            stats.setdefault("breakout", {})["watch"] = len(bw_state.get("watch") or {})
            stats["breakout"]["pruned"] = pr
            if not dry_run:
                breakout.save_state(bw_state, bw_path)
        except Exception as e:
            log.warning("breakout: failed: %s\n%s", e, traceback.format_exc())
            stats["breakout_error"] = str(e)

    # 【MEME盯盘】每轮一次（零 Grok）；失败不影响主扫
    if meme_watch is not None and (cfg.get("meme_watch") or {}).get("enabled", True):
        try:
            mw = meme_watch.run_once(
                http, cfg, dry=bool(dry_run),
                send_tg=None if dry_run else send_telegram,
                token="" if dry_run else token,
                chat_id=0 if dry_run else int(chat_id),
            )
            stats["meme_watch"] = {k: mw.get(k) for k in
                                   ("alerted", "triggers", "price", "mc", "tg_ok", "outbox") if k in (mw or {})}
        except Exception as e:
            log.warning("meme_watch: failed: %s", e)
            stats["meme_watch"] = {"error": str(e)}

    # 【聪明钱】白名单买入：独立进程 scan-bot-walletwatch 轮询；这里只读它的统计，每轮最多一行进运维面板
    if wallet_watch is not None and wallet_watch.enabled(cfg):
        try:
            sp = BASE_DIR / str((cfg.get("wallet_watch") or {}).get("stats_path") or "state/wallet_watch_stats.json")
            if sp.exists():
                stats["wallet_watch"] = json.loads(sp.read_text(encoding="utf-8")) or {}
            else:
                stats["wallet_watch"] = {"error": "统计文件未生成（服务未运行？）"}
        except Exception as e:
            stats["wallet_watch"] = {"error": str(e)[:80]}

    return pushed



def build_round_summary(round_n: int, stats: dict, pushed: int, crashed: bool = False) -> str:
    hhmm = datetime.now(BJ_TZ).strftime("%H:%M")
    t = stats.get("tracks") or {}
    lines = [
        f"【扫完】第{round_n}轮 {hhmm}（北京时间）",
        (
            f"采集 {stats.get('collected', 0)} 个 | 检查 {stats.get('evaluated', 0)} 个 | "
            f"已推过跳过 {stats.get('known_skip', 0)} | 负缓存 {stats.get('neg_soft_skip', 0)} | "
            f"顺延 {stats.get('cut_by_cap', 0)} | 新推送 {pushed} 条"
            f"（激进 {t.get('激进', 0)} / 稳健 {t.get('稳健', 0)} / 双轨 {t.get('双轨', 0)} / 爆火名 {t.get('爆火名', 0)} / 二段 {t.get('二段', 0)} / 热榜 {t.get('热榜', 0)} / RH {t.get('RH', 0)} / 突破重检 {t.get('突破重检', 0)}）"
        ),
    ]
    if "smart_wallets" in stats:
        lines.append(f"聪明钱名单 {stats['smart_wallets']} 个 | 本轮采样 {stats.get('smart_sampled', 0)} 个币")
    if stats.get("rh_collected") is not None or stats.get("rh_pushed") is not None or stats.get("rh_error"):
        if stats.get("rh_error"):
            lines.append(f"RH轨：本轮异常 {stats.get('rh_error')}")
        else:
            lines.append(
                f"RH轨：采集 {stats.get('rh_collected', 0)} | 检查 {stats.get('rh_evaluated', 0)} | "
                f"推送 {stats.get('rh_pushed', 0)}（已见跳过 {stats.get('rh_seen_skip', 0)}）"
            )
    bo = stats.get("breakout") or {}
    if stats.get("breakout_error"):
        lines.append(f"突破重检：本轮异常 {stats.get('breakout_error')}")
    elif bo:
        lines.append(f"突破重检：名单 {bo.get('watch', 0)} | 复查 {bo.get('checked', 0)} | 放量 {bo.get('spike', 0)} | "
                     f"突破 {bo.get('hits', 0)} | 推送 {bo.get('pushed', 0)}")
    mw = stats.get("meme_watch") or {}
    if mw:
        if mw.get("error"):
            lines.append(f"MEME盯盘：本轮异常 {mw.get('error')}")
        elif mw.get("alerted"):
            lines.append(f"MEME盯盘：⚠️触发 {','.join(mw.get('triggers') or [])} · 价{mw.get('price')} MC{mw.get('mc')}")
        else:
            lines.append(f"MEME盯盘：静默 价{mw.get('price')} MC{mw.get('mc')}")
    ww = stats.get("wallet_watch") or {}
    if ww:
        if ww.get("error"):
            lines.append(f"聪明钱：异常 {ww.get('error')}")
        else:
            age = int(time.time() - float(ww.get("ts") or 0))
            stale = "⚠️统计" + str(age // 60) + "分钟未更新 " if age > 300 else ""
            lines.append(
                f"聪明钱：{stale}名单 {ww.get('wallets', 0)} | RPC 10分钟 {ww.get('rpc_10m', 0)} 次"
                f"（429 {ww.get('rpc_429', 0)}）| 买入命中 {ww.get('hits', 0)} | 推送 {ww.get('pushed', 0)}"
                f" | 门槛 ≥{ww.get('need_buyers', 1)} 钱包"
            )
    if stats.get("hardgate_rejects"):
        dist = "/".join(
            f"{hardgate.RULE_LABEL.get(k, k)}{v}" for k, v in sorted(
                (stats.get("hardgate_rules") or {}).items(), key=lambda kv: -kv[1])
        )
        lines.append(
            f"硬门槛否决 {stats['hardgate_rejects']} 个（拦下本会推送 {stats.get('hardgate_blocked', 0)}）"
            + (f"：{dist}" if dist else "")
        )
    if stats.get("name_collision_skip"):
        syms = list(dict.fromkeys(stats.get("name_collision_syms") or []))[:6]
        lines.append(f"撞名跳过 {stats['name_collision_skip']} 个" + (f"（{'、'.join('$' + x for x in syms)}）" if syms else ""))
    if stats.get("tighten"):
        lines.append("新门槛拦截：" + "/".join(
            f"{tighten.LABEL.get(k, k)}{v}" for k, v in sorted(stats["tighten"].items(), key=lambda kv: -kv[1])))
    failed = stats.get("failed_sources") or []
    if failed:
        lines.append("⚠️ 数据源超时：" + "、".join(failed))
    if stats.get("suspend_gap_s"):
        lines.append(
            f"⚠️ 检测到 box 休眠约 {int(stats['suspend_gap_s']) // 60} 分钟，本轮提前结束；"
            f"未检查的 {stats.get('carried_out', 0)} 个候选顺延到下一轮"
        )
    elif stats.get("round_timed_out"):
        lines.append(
            f"⚠️ 本轮部分超时（>{stats.get('round_timeout_s', '?')}s），未检查的 {stats.get('carried_out', 0)} 个候选顺延到下一轮"
            + (f"；跳过 {','.join(stats.get('skipped_lanes') or [])}" if stats.get("skipped_lanes") else "")
        )
    if stats.get("carried_in"):
        lines.append(f"本轮优先检查上轮顺延候选 {stats['carried_in']} 个")
    tgo = stats.get("tg_outbox") or {}
    if tgo.get("sent") or tgo.get("left"):
        lines.append(f"TG 补发 {tgo.get('sent', 0)} 条（队列剩 {tgo.get('left', 0)}）")
    # 热榜零推日说明
    if stats.get("hotlist_zero_push_note"):
        lines.append(str(stats["hotlist_zero_push_note"]))
    for note in stats.get("quota_notes") or []:
        lines.append("⚠️ " + str(note))
    if crashed:
        lines.append("⚠️ 本轮异常中断，详见日志")
    return "\n".join(lines)


def send_startup_ping(http: Http, token: str, chat_id: int, text: str) -> bool:
    return send_telegram(http, token, chat_id, text)


PROC_START = time.time()  # 稳定运行起点 = 本进程（systemd 每次拉起即新进程）


def _systemd_nrestarts(unit: str = "scan-bot-scanner.service") -> Optional[int]:
    """systemd 自动重启次数（NRestarts）；非 systemd / 失败 → None（面板不显示）。"""
    try:
        import subprocess
        r = subprocess.run(["systemctl", "show", "-p", "NRestarts", "--value", unit],
                           capture_output=True, text=True, timeout=3)
        v = (r.stdout or "").strip()
        return int(v) if r.returncode == 0 and v.isdigit() else None
    except Exception:
        return None


def main() -> int:
    cfg = load_config()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        log.error("TELEGRAM_BOT_TOKEN missing")
        return 1

    scan_cfg = cfg.get("scan") or {}
    callmeter.configure(cfg, "scanner")
    http = Http(
        timeout=float(scan_cfg.get("request_timeout", 20)),
        sleep_s=float(scan_cfg.get("sleep_between_requests", 0.35)),
    )
    chat_id = int(cfg["telegram"]["chat_id"])
    interval = int(scan_cfg.get("interval_seconds", 300))
    heartbeat_h = float(scan_cfg.get("heartbeat_hours", 6))
    round_summary = bool(scan_cfg.get("round_summary", False))
    round_timeout = float(scan_cfg.get("round_timeout_seconds") or 270)

    args = set(sys.argv[1:])
    test_only = "--test" in args
    dry = "--dry-run" in args
    once = "--once" in args or dry or test_only

    # 单实例锁：长跑 / --once / --dry-run 互斥；--test 不占锁
    lock_fh = None
    if not test_only:
        lock_fh = acquire_instance_lock()
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    seen = load_seen()

    if test_only:
        ok = send_startup_ping(
            http,
            token,
            chat_id,
            "【测试】scan-bot 连通性测试（非真实信号，请忽略）",
        )
        log.info("test telegram ok=%s", ok)
        return 0 if ok else 2

    # Startup notice (once when entering normal loop / first run)
    if "--no-startup-ping" not in args:
        send_startup_ping(http, token, chat_id, "scan-bot 已启动（Solana + RH链 硬规则初筛 → Telegram）")

    touch_heartbeat(0)

    sm = None
    if smart_money is not None:
        try:
            sm = smart_money.SmartMoney(cfg, http)
            if not sm.enabled:
                sm = None
            else:
                log.info("smart: enabled tracked=%d wallets=%d smart=%d",
                         len(sm.early), len(sm.wallets), len(sm.smart_set()))
        except Exception as e:
            log.warning("smart: init failed, disabled: %s", e)
            sm = None
    else:
        log.warning("smart: module import failed, disabled")

    last_hb = now_ts()
    round_n = 0
    while True:
        round_n += 1
        t0 = now_ts()
        touch_heartbeat(round_n)
        log.info("=== round %d start ===", round_n)
        stats: dict = {"round_n": round_n}
        n = 0
        crashed = False
        try:
            if sm is not None:
                try:
                    sm.begin_round(cfg)
                except Exception as e:
                    log.warning("smart: begin_round failed: %s", e)
            deadline = t0 + round_timeout
            callmeter.METER.begin_round(round_n, deadline)
            try:
                same_name.begin_round()
            except Exception:
                pass
            n = process_round(cfg, http, seen, token, dry_run=dry, stats=stats, sm=sm,
                              deadline=deadline)
            log.info("round %d done pushes=%d elapsed=%.1fs timed_out=%s",
                     round_n, n, now_ts() - t0, bool(stats.get("round_timed_out")))
        except Exception as e:
            crashed = True
            log.error("round crash: %s\n%s", e, traceback.format_exc())
        finally:
            touch_heartbeat(round_n)
            try:
                stats["quota_notes"] = callmeter.METER.guard_notes()
                rep_q = callmeter.METER.end_round({
                    "pushes": n, "timed_out": bool(stats.get("round_timed_out")), "crashed": crashed,
                    "collected": stats.get("collected"), "evaluated": stats.get("evaluated"),
                    "neg_cache_skip": stats.get("neg_cache_skip", 0), "ds_batch": stats.get("ds_batch"),
                    "reject_auth": stats.get("reject_auth", 0), "reject_rugged": stats.get("reject_rugged", 0),
                    "reject_critical": stats.get("reject_critical", 0),
                    "hardgate_rejects": stats.get("hardgate_rejects", 0),
                    "suspend_gap_s": stats.get("suspend_gap_s", 0),
                    "carried_in": stats.get("carried_in", 0), "carried_out": stats.get("carried_out", 0),
                    "tg_outbox": stats.get("tg_outbox"),
                    "tighten": stats.get("tighten"), "name_collision_skip": stats.get("name_collision_skip", 0),
                })
                log.info("quota: round %d calls=%d cache_hits=%d skips=%d by_svc=%s",
                         round_n, rep_q["calls_total"], rep_q["hits_total"], rep_q["skips_total"], rep_q["calls"])
                callmeter.METER.deadline = None  # 【扫完】/休眠期间不受本轮 deadline 限制
            except Exception as e:
                log.warning("quota: round report failed: %s", e)

        try:
            import lux_feed
            lux_feed.touch_scan()
        except Exception:
            pass

        if round_summary and not dry:
            # Telegram only — never POSTed to Susie webhook
            # Always send even when pushes=0 (status/heartbeat for Kyxos)
            try:
                summary = build_round_summary(round_n, stats, n, crashed)
                ww_s = stats.get("wallet_watch") or {}
                panel_info = {
                    "round_done": True, "pushed": int(n or 0),
                    "ok": not crashed and not stats.get("round_timed_out"),
                    "elapsed_s": round(now_ts() - t0), "round_end_ts": time.time(),
                    "proc_start": PROC_START, "restarts": _systemd_nrestarts(),
                    "ww": ({"error": ww_s["error"]} if ww_s.get("error") else
                           {k: ww_s.get(k, 0) for k in ("wallets", "hits", "rpc_429", "pending_candidates")
                            if ww_s.get(k) is not None}) if ww_s else None,
                }
                ok = send_telegram(http, token, chat_id, summary, kind="summary", panel_info=panel_info)
                log.info("round %d summary sent ok=%s", round_n, ok)
                if not ok:
                    append_jsonl(
                        FAILED_SUMMARY_PATH,
                        {
                            "ts": now_ts(),
                            "round": round_n,
                            "summary": summary,
                            "bj": datetime.now(BJ_TZ).strftime("%F %T"),
                        },
                    )
                    log.error("round %d summary FAILED — saved to %s", round_n, FAILED_SUMMARY_PATH.name)
            except Exception as e:
                log.error("round summary error: %s", e)

        if once:
            break

        # Heartbeat disabled when per-round summary is on (avoid duplicate spam)
        if not round_summary and now_ts() - last_hb >= heartbeat_h * 3600:
            log.info("heartbeat: alive rounds=%d seen=%d", round_n, len(seen))
            last_hb = now_ts()

        # sleep remaining
        elapsed = now_ts() - t0
        sleep_for = max(5.0, interval - elapsed)
        log.info("sleep %.0fs", sleep_for)
        if wall_sleep(sleep_for):
            log.warning("box resume detected during sleep — run next round now")

    return 0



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
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        log.info("interrupted")
        raise SystemExit(0)
