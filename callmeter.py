"""callmeter — 外呼计量 / TTL 缓存 / 熔断 / 每轮预算（零 Grok、零额外 API）。

所有 scanner.py / x_heat.py 的出站 HTTP 都经 Http.get/post_json → 这里：
  * 每次调用写一行 JSONL 到 usage_log/calls-YYYYMMDD.jsonl（北京日期）
    字段：ts, bj, proc, service, endpoint, task, method, status, ok, latency_ms, bytes,
          cache(hit|miss|off), skipped(None|round_cap|daily_cap|breaker|deadline|cooldown|rate_wait), reason,
          model/tokens_in/tokens_out/cost_usd（本项目不调用任何 LLM，恒为 null，保留字段便于以后对比）
  * URL 永不落盘（TG bot token / webhook 在 URL 里）；只记 service + endpoint 类别。
  * TTL 缓存：按 endpoint 类别配置 TTL（config.yaml quota.cache.ttl_s），支持过期、按 key / 前缀失效。
  * 熔断：同一 service 连续 N 次失败(429/5xx/超时) → 打开 cooldown_s 秒，期间该 service 调用直接跳过。
    telegram 属于 essential，不熔断、不受预算限制（保持 send_telegram 自身 3 次有限重试）。
  * 每轮预算：每 service 每轮最多 X 次真实请求；超出后跳过（返回 None）。调用方已有“数据缺失→不推送”的
    逻辑（RugCheck miss → skip），所以预算/熔断只会让推送变少，绝不会让未核验的币被推出去。
  * 轮次 deadline：超过后非 essential 调用一律跳过（与 scanner 的 round_timeout 共用同一 deadline）。
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

BJ_TZ = timezone(timedelta(hours=8))
BASE_DIR = Path(__file__).resolve().parent
MISS = object()

# (host 片段, service)
_HOSTS = (
    ("dexscreener.com", "dexscreener"),
    ("geckoterminal.com", "geckoterminal"),
    ("rugcheck.xyz", "rugcheck"),
    ("coingecko.com", "coingecko"),
    ("gopluslabs.io", "goplus"),
    ("robinhood.com", "robinhood_rpc"),
    ("telegram.org", "telegram"),
    ("cursor.sh", "susie_webhook"),
    ("cursor.com", "susie_webhook"),
)

TASK_OF = {
    "ds_lists": "collect", "gt_new": "collect", "gt_trend": "collect", "gt_pools": "collect",
    "cg_trending": "collect", "ds_search": "search",
    "ds_token": "enrich", "ds_batch": "enrich",
    "rugcheck": "safety", "rpc": "safety",
    "gt_trades": "smart_money", "gt_ohlcv": "breakout",
    "tg_send": "notify", "susie_webhook": "susie",
}

DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "usage_log": True,
    "usage_log_dir": "usage_log",
    "usage_log_keep_days": 14,
    "cache": {
        "enabled": True,
        "max_entries": 4000,
        "ttl_s": {
            "ds_lists": 120, "ds_token": 60, "ds_batch": 60, "ds_search": 120,
            "gt_new": 0, "gt_trend": 0, "gt_pools": 0, "gt_trades": 0,
            "rugcheck": 60, "cg_trending": 600, "rpc": 0, "rpc_immutable": 3600,
            "goplus_security": 60,

        },
    },
    "breaker": {"enabled": True, "fail_threshold": 5, "cooldown_s": 300,
                "exempt": ["telegram"]},
    "round_caps": {},
    "daily_caps": {},
    "essential_endpoints": ["tg_send"],
}


def _merge(a: dict, b: dict) -> dict:
    out = copy.deepcopy(a)
    for k, v in (b or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def classify(url: str, method: str = "GET") -> Tuple[str, str]:
    """Return (service, endpoint) without leaking secrets."""
    u = (url or "").lower()
    svc = "other"
    for frag, name in _HOSTS:
        if frag in u:
            svc = name
            break
    if svc == "other" and method == "POST" and ("rpc" in u or "solana" in u or "helius" in u):
        svc = "solana_rpc"
    elif svc == "other" and method == "POST":
        svc = "meme_webhook"  # meme_watch 可选 routine webhook 等未知 POST
    ep = "other"
    if svc == "dexscreener":
        if "/token-boosts/" in u or "/token-profiles/" in u:
            ep = "ds_lists"
        elif "/latest/dex/search" in u:
            ep = "ds_search"
        elif "/tokens/v1/" in u:
            ep = "ds_batch"
        elif "/latest/dex/tokens/" in u:
            ep = "ds_token"
    elif svc == "geckoterminal":
        if "/trades" in u:
            ep = "gt_trades"
        elif "/ohlcv" in u:
            ep = "gt_ohlcv"  # 2026-11-04【突破重检】7 天横盘上沿
        elif "new_pools" in u:
            ep = "gt_new"
        elif "trending_pools" in u:
            ep = "gt_trend"
        elif "/pools" in u:
            ep = "gt_pools"
    elif svc == "rugcheck":
        ep = "rugcheck"
    elif svc == "coingecko":
        ep = "cg_trending"
    elif svc == "telegram":
        ep = "tg_send"
    elif svc == "susie_webhook":
        ep = "susie_webhook"
    elif svc == "solana_rpc":
        ep = "rpc"
    elif svc == "goplus":
        ep = "goplus_security"
    elif svc == "robinhood_rpc":
        ep = "rpc"
    elif svc == "meme_webhook":
        ep = "meme_webhook"
    return svc, ep


class TTLCache:
    def __init__(self, max_entries: int = 4000, clock: Callable[[], float] = time.time):
        self.max_entries = int(max_entries)
        self.clock = clock
        self._d: Dict[str, Tuple[float, Any]] = {}  # key -> (expires_at, value)
        self.hits = 0
        self.misses = 0
        self._lock = threading.Lock()

    def get(self, key: str) -> Any:
        with self._lock:
            e = self._d.get(key)
            if e is None:
                self.misses += 1
                return MISS
            if self.clock() >= e[0]:
                self._d.pop(key, None)
                self.misses += 1
                return MISS
            self.hits += 1
            return copy.deepcopy(e[1])

    def set(self, key: str, value: Any, ttl: float) -> None:
        if ttl is None or ttl <= 0:
            return
        with self._lock:
            if len(self._d) >= self.max_entries:
                self.purge()
                if len(self._d) >= self.max_entries:  # 仍满 → 丢最早过期的 1/4
                    for k, _ in sorted(self._d.items(), key=lambda kv: kv[1][0])[: max(1, self.max_entries // 4)]:
                        self._d.pop(k, None)
            self._d[key] = (self.clock() + float(ttl), copy.deepcopy(value))

    def invalidate(self, key: Optional[str] = None, prefix: Optional[str] = None) -> int:
        with self._lock:
            if key is not None:
                return 1 if self._d.pop(key, None) is not None else 0
            if prefix is not None:
                ks = [k for k in self._d if k.startswith(prefix)]
                for k in ks:
                    self._d.pop(k, None)
                return len(ks)
            n = len(self._d)
            self._d.clear()
            return n

    def purge(self) -> int:
        now = self.clock()
        ks = [k for k, (exp, _) in self._d.items() if now >= exp]
        for k in ks:
            self._d.pop(k, None)
        return len(ks)

    def __len__(self) -> int:
        return len(self._d)


class CircuitBreaker:
    """Per-service: N consecutive failures → open for cooldown_s; then half-open (one probe)."""

    def __init__(self, fail_threshold: int = 5, cooldown_s: float = 300,
                 clock: Callable[[], float] = time.time):
        self.fail_threshold = max(1, int(fail_threshold))
        self.cooldown_s = float(cooldown_s)
        self.clock = clock
        self.fails: Dict[str, int] = {}
        self.open_until: Dict[str, float] = {}
        self.opened_events: List[Tuple[str, float]] = []  # (service, until) 未报告的打开事件
        self.trips: Dict[str, int] = {}

    def allow(self, svc: str) -> bool:
        until = self.open_until.get(svc)
        if until is None:
            return True
        if self.clock() >= until:
            # half-open：放一次探测；若再失败立即重新打开
            self.open_until.pop(svc, None)
            self.fails[svc] = self.fail_threshold - 1
            return True
        return False

    def record(self, svc: str, ok: bool) -> bool:
        """Return True if this failure just opened the breaker."""
        if ok:
            self.fails[svc] = 0
            return False
        self.fails[svc] = self.fails.get(svc, 0) + 1
        if self.fails[svc] >= self.fail_threshold and svc not in self.open_until:
            until = self.clock() + self.cooldown_s
            self.open_until[svc] = until
            self.trips[svc] = self.trips.get(svc, 0) + 1
            self.opened_events.append((svc, until))
            return True
        return False

    def is_open(self, svc: str) -> bool:
        u = self.open_until.get(svc)
        return u is not None and self.clock() < u

    def pop_events(self) -> List[Tuple[str, float]]:
        ev, self.opened_events = self.opened_events, []
        return ev


class Meter:
    def __init__(self, cfg: Optional[dict] = None, proc: str = "?", clock: Callable[[], float] = time.time,
                 log_dir: Optional[Path] = None):
        self.clock = clock
        self.proc = proc
        self.configure(cfg or {}, log_dir=log_dir)
        self.deadline: Optional[float] = None
        self.round_n = 0
        self._reset_round()
        self._day = ""
        self._daily: Dict[str, int] = {}

    # ---- config
    def configure(self, root_cfg: dict, log_dir: Optional[Path] = None) -> None:
        q = _merge(DEFAULTS, (root_cfg or {}).get("quota") or {})
        self.q = q
        self.enabled = bool(q.get("enabled", True))
        c = q.get("cache") or {}
        old = getattr(self, "cache", None)
        self.cache_enabled = bool(c.get("enabled", True)) and self.enabled
        self.ttl = dict(c.get("ttl_s") or {})
        if old is None:
            self.cache = TTLCache(int(c.get("max_entries") or 4000), clock=self.clock)
        else:
            old.max_entries = int(c.get("max_entries") or 4000)
        b = q.get("breaker") or {}
        self.breaker_enabled = bool(b.get("enabled", True)) and self.enabled
        if getattr(self, "breaker", None) is None:
            self.breaker = CircuitBreaker(int(b.get("fail_threshold") or 5), float(b.get("cooldown_s") or 300),
                                          clock=self.clock)
        else:
            self.breaker.fail_threshold = max(1, int(b.get("fail_threshold") or 5))
            self.breaker.cooldown_s = float(b.get("cooldown_s") or 300)
        self.breaker_exempt = set(b.get("exempt") or ["telegram"])
        self.round_caps = {k: int(v) for k, v in (q.get("round_caps") or {}).items() if v is not None}
        self.daily_caps = {k: int(v) for k, v in (q.get("daily_caps") or {}).items() if v is not None}
        self.essential = set(q.get("essential_endpoints") or ["tg_send"])
        self.log_enabled = bool(q.get("usage_log", True)) and self.enabled
        self.log_dir = Path(log_dir) if log_dir else BASE_DIR / str(q.get("usage_log_dir") or "usage_log")
        self.keep_days = int(q.get("usage_log_keep_days") or 14)
        # 2026-10-28 稳定性：跨进程令牌桶 + 429 冷却（Retry-After/指数退避）。只“等/跳过”，不改任何筛选。
        self.rl_cfg = dict(q.get("rate_limits") or {}) if self.enabled else {}
        if not hasattr(self, "limiters"):
            self.limiters = {}
        for svc, rc in self.rl_cfg.items():
            rc = rc or {}
            if not rc.get("enabled", True):
                self.limiters.pop(svc, None)
                continue
            import reliab
            self.limiters[svc] = reliab.SharedRateLimiter(
                svc, float(rc.get("per_min") or 10), int(rc.get("burst") or 2),
                state_dir=Path(rc["state_dir"]) if rc.get("state_dir") else None,
                clock=self.clock, sleep=getattr(self, "sleep_fn", time.sleep),
                base_cooldown_s=float(rc.get("base_cooldown_s") or 15),
                max_cooldown_s=float(rc.get("max_cooldown_s") or 300))
        for svc in [k for k in self.limiters if k not in self.rl_cfg]:
            self.limiters.pop(svc, None)

    # ---- round lifecycle
    def _reset_round(self) -> None:
        self.r_calls: Dict[str, int] = {}
        self.r_calls_ep: Dict[str, int] = {}
        self.r_hits: Dict[str, int] = {}
        self.r_skips: Dict[str, int] = {}
        self.r_fail: Dict[str, int] = {}
        self.r_wait: Dict[str, float] = {}
        self.r_t0 = self.clock()

    def begin_round(self, round_n: int = 0, deadline: Optional[float] = None) -> None:
        self.round_n = int(round_n or 0)
        self.deadline = deadline
        self._reset_round()
        self.cache.purge()

    def end_round(self, extra: Optional[dict] = None) -> dict:
        rep = self.round_report()
        if extra:
            rep.update(extra)
        self._write("rounds", rep)
        return rep

    def round_report(self) -> dict:
        return {
            "ts": round(self.clock(), 1), "bj": _bj(self.clock()), "proc": self.proc, "round": self.round_n,
            "elapsed_s": round(self.clock() - self.r_t0, 1),
            "calls": dict(self.r_calls), "cache_hits": dict(self.r_hits),
            "skips": dict(self.r_skips), "fails": dict(self.r_fail),
            "calls_total": sum(self.r_calls.values()), "hits_total": sum(self.r_hits.values()),
            "skips_total": sum(self.r_skips.values()),
            "rate_wait_s": {k: round(v, 1) for k, v in self.r_wait.items()},
            "breaker_open": sorted(s for s in list(self.breaker.open_until) if self.breaker.is_open(s)),
        }

    def guard_notes(self) -> List[str]:
        """人话提示（供【扫完】）：本轮因预算/熔断/超时跳过了什么。只在有跳过时返回。"""
        notes = []
        if self.r_skips:
            parts = "、".join(f"{k}×{v}" for k, v in sorted(self.r_skips.items(), key=lambda kv: -kv[1]))
            notes.append(f"额度护栏：本轮跳过非必要外呼 {sum(self.r_skips.values())} 次（{parts}）；推送前安全检查缺数据的币一律不推")
        for svc, until in self.breaker.pop_events():
            notes.append(f"熔断：{svc} 连续失败，暂停 {int(self.breaker.cooldown_s // 60)} 分钟（至北京 {_bj(until)[11:16]}）")
        return notes

    # ---- gating
    def _day_rollover(self) -> None:
        d = _bj(self.clock())[:10]
        if d != self._day:
            self._day = d
            self._daily = {}
            self._prune_logs()

    def gate(self, svc: str, ep: str) -> Optional[str]:
        """None = allowed; otherwise skip reason."""
        if not self.enabled:
            return None
        self._day_rollover()
        essential = ep in self.essential
        if essential:
            return None
        if self.deadline is not None and self.clock() >= self.deadline:
            return "deadline"
        if self.breaker_enabled and svc not in self.breaker_exempt and not self.breaker.allow(svc):
            return "breaker"
        cap = self.round_caps.get(svc)
        if cap is not None and self.r_calls.get(svc, 0) >= cap:
            return "round_cap"
        ecap = self.round_caps.get(ep)  # 端点级上限（如 ds_lists 60/min）
        if ecap is not None and self.r_calls_ep.get(ep, 0) >= ecap:
            return "round_cap"
        dcap = self.daily_caps.get(svc)
        if dcap is not None and self._daily.get(svc, 0) >= dcap:
            return "daily_cap"
        return None

    def ttl_for(self, ep: str) -> float:
        if not self.cache_enabled:
            return 0.0
        try:
            return float(self.ttl.get(ep) or 0)
        except Exception:
            return 0.0

    # ---- recording
    def record(self, *, svc: str, ep: str, method: str = "GET", status: Optional[int] = None, ok: bool = False,
               latency_ms: Optional[float] = None, nbytes: Optional[int] = None, cache: str = "off",
               skipped: Optional[str] = None, reason: str = "", model: Optional[str] = None,
               tokens_in: Optional[int] = None, tokens_out: Optional[int] = None,
               cost_usd: Optional[float] = None, task: Optional[str] = None) -> None:
        if cache == "hit":
            self.r_hits[svc] = self.r_hits.get(svc, 0) + 1
        elif skipped:
            k = f"{svc}:{skipped}"
            self.r_skips[k] = self.r_skips.get(k, 0) + 1
        else:
            self.r_calls[svc] = self.r_calls.get(svc, 0) + 1
            self.r_calls_ep[ep] = self.r_calls_ep.get(ep, 0) + 1
            self._daily[svc] = self._daily.get(svc, 0) + 1
            if not ok:
                self.r_fail[svc] = self.r_fail.get(svc, 0) + 1
            if self.breaker_enabled and svc not in self.breaker_exempt:
                # 4xx（非 408/429）= 请求本身的问题（如 RugCheck 未收录）→ 不算服务故障
                svc_fail = (not ok) and (status is None or status in (408, 429) or status >= 500)
                self.breaker.record(svc, not svc_fail)
        self._write("calls", {
            "ts": round(self.clock(), 3), "bj": _bj(self.clock()), "proc": self.proc, "round": self.round_n,
            "service": svc, "endpoint": ep, "task": task or TASK_OF.get(ep, "other"), "method": method,
            "status": status, "ok": bool(ok), "latency_ms": None if latency_ms is None else round(latency_ms, 1),
            "bytes": nbytes, "cache": cache, "skipped": skipped, "reason": (reason or "")[:120],
            "model": model, "tokens_in": tokens_in, "tokens_out": tokens_out, "cost_usd": cost_usd,
        })

    def _write(self, kind: str, obj: dict) -> None:
        if not self.log_enabled:
            return
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            day = _bj(self.clock())[:10].replace("-", "")
            with open(self.log_dir / f"{kind}-{day}.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _prune_logs(self) -> None:
        try:
            cut = self.clock() - self.keep_days * 86400
            for p in self.log_dir.glob("*.jsonl"):
                if p.stat().st_mtime < cut:
                    p.unlink()
        except Exception:
            pass

    # ---- generic wrapper used by both Http classes
    def call(self, method: str, url: str, do: Callable[[], Any], *, cache_key: Optional[str] = None,
             parse: Callable[[Any], Tuple[Optional[int], bool, Any, int, str]],
             use_cache: bool = True) -> Any:
        """do() → raw response; parse(raw) → (status, ok, value, nbytes, reason).
        Returns value (None on fail/skip)."""
        svc, ep = classify(url, method)
        if not self.enabled:
            try:
                return parse(do())[2]
            except Exception:
                return None
        key = cache_key or (url if method == "GET" else None)
        ttl = self.ttl_for(ep) if (use_cache and key) else 0.0
        if ttl > 0:
            v = self.cache.get(key)
            if v is not MISS:
                self.record(svc=svc, ep=ep, method=method, ok=True, cache="hit", status=200)
                return v
        why = self.gate(svc, ep)
        if why:
            self.record(svc=svc, ep=ep, method=method, ok=False, skipped=why, reason=why)
            return None
        lim = self.limiters.get(svc) if ep not in self.essential else None
        if lim is not None:
            rc = self.rl_cfg.get(svc) or {}
            got, rwhy, waited = lim.acquire(float(rc.get("max_wait_s") or 20), self.deadline)
            if waited:
                self.r_wait[svc] = self.r_wait.get(svc, 0.0) + waited
            if not got:
                self.record(svc=svc, ep=ep, method=method, ok=False, skipped=rwhy, reason=rwhy)
                return None
        t = time.time()
        status, ok, val, nbytes, reason = None, False, None, None, ""
        raw = None
        # 2026-11-01：GT 429 → 2/4/8+jitter 最多再试 max_retries 次
        max_retries = 0
        backoffs: list = []
        jitter = 0.0
        if svc == "geckoterminal":
            rc = self.rl_cfg.get(svc) or {}
            max_retries = int(rc.get("max_retries") or 0)
            backoffs = list(rc.get("retry_backoff_s") or [2, 4, 8])
            jitter = float(rc.get("retry_jitter_s") or 0.5)
        attempt = 0
        while True:
            try:
                raw = do()
                status, ok, val, nbytes, reason = parse(raw)
            except Exception as e:  # network error / timeout
                reason = f"{type(e).__name__}: {str(e)[:80]}"
                val = None
                status, ok, nbytes = None, False, None
            if lim is not None and status is not None:
                import reliab
                cd = lim.on_result(status, reliab.parse_retry_after(getattr(raw, "headers", None)))
                if cd:
                    reason = f"{reason} cooldown{cd:.0f}s"
            if ok or status != 429 or attempt >= max_retries:
                break
            # retry
            import random as _rnd
            bo = float(backoffs[min(attempt, len(backoffs) - 1)]) if backoffs else 2.0
            bo += _rnd.uniform(0, jitter if svc == "geckoterminal" else 0)
            if self.deadline is not None and self.clock() + bo >= self.deadline:
                break
            sleep = getattr(self, "sleep_fn", time.sleep)
            sleep(bo)
            attempt += 1
            # re-acquire token for retry
            if lim is not None:
                rc = self.rl_cfg.get(svc) or {}
                got, rwhy, waited = lim.acquire(float(rc.get("max_wait_s") or 20), self.deadline)
                if waited:
                    self.r_wait[svc] = self.r_wait.get(svc, 0.0) + waited
                if not got:
                    reason = f"retry_skip:{rwhy}"
                    break
        lat = (time.time() - t) * 1000
        if attempt:
            reason = f"{reason} retries={attempt}"
        self.record(svc=svc, ep=ep, method=method, status=status, ok=ok, latency_ms=lat, nbytes=nbytes,
                    cache="miss" if ttl > 0 else "off", reason=reason)
        if ok and ttl > 0 and val is not None:
            self.cache.set(key, val, ttl)
        return val if ok else None

    def put(self, url_or_key: str, value: Any, ep: str) -> None:
        """Pre-seed cache (DexScreener batch → per-mint entries)."""
        ttl = self.ttl_for(ep)
        if ttl > 0:
            self.cache.set(url_or_key, value, ttl)


def _bj(ts: float) -> str:
    return datetime.fromtimestamp(ts, BJ_TZ).strftime("%F %T")


METER = Meter({}, proc="?")


def configure(root_cfg: dict, proc: str) -> Meter:
    METER.proc = proc
    METER.configure(root_cfg)
    return METER


def ds_group_batch(pairs: Any, mints: List[str]) -> Dict[str, List[dict]]:
    """DexScreener /tokens/v1 批量结果 → {mint: [pair]}；只收 baseToken==mint 的 solana 对（与单查优先级一致）。"""
    want = set(mints)
    out: Dict[str, List[dict]] = {}
    if not isinstance(pairs, list):
        return out
    for p in pairs:
        if not isinstance(p, dict) or (p.get("chainId") or "").lower() != "solana":
            continue
        b = (p.get("baseToken") or {}).get("address")
        if b in want:
            out.setdefault(b, []).append(p)
    return out
