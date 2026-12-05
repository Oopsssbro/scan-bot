"""reliab — 稳定性工具（零 Grok、零额外付费 API）。2026-10-28 Kyxos 批准：限流 / 单轮预算 / TG 重发 + 撞名。

* SharedRateLimiter：跨进程（文件锁）令牌桶 + 429 冷却（Retry-After / 指数退避）。
  scanner 与 x_heat 共用 state/rl_<service>.json；只做“等/跳过”，从不放宽任何筛选。
* send_telegram：HTML → 解析失败降级纯文本；>4096 按行切块；429 读 parameters.retry_after；
  网络错误重建连接（box 休眠后 keep-alive 连接失效）；最多 3 次退避；仍失败写 state/tg_outbox.jsonl，下一轮补发。
* name_collision：ticker/名称与主流币完全相同，或名称含知名协议/品牌 → 撞名。
"""
from __future__ import annotations

import fcntl
import html
import json
import logging
import re
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
STATE_DIR = BASE_DIR / "state"
TG_OUTBOX = STATE_DIR / "tg_outbox.jsonl"
BJ_TZ = timezone(timedelta(hours=8))
TG_MAX_LEN = 4096
log = logging.getLogger("reliab")


@contextmanager
def _flock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# --------------------------------------------------------------------------- rate limiter
class SharedRateLimiter:
    """令牌桶：rate_per_min 个/分钟，桶容量 burst；状态落盘 + flock → 多进程共享同一配额。"""

    def __init__(self, name: str, rate_per_min: float, burst: int = 2, *, state_dir: Optional[Path] = None,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 base_cooldown_s: float = 15.0, max_cooldown_s: float = 300.0):
        self.name = name
        self.rate = max(0.1, float(rate_per_min)) / 60.0  # tokens / s
        self.burst = max(1, int(burst))
        self.path = (state_dir or STATE_DIR) / f"rl_{name}.json"
        self.clock = clock
        self.sleep = sleep
        self.base_cd = float(base_cooldown_s)
        self.max_cd = float(max_cooldown_s)

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except Exception:
            return {"tokens": float(self.burst), "ts": self.clock(), "cooldown_until": 0.0, "consec_429": 0}

    def _save(self, st: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st))
        tmp.replace(self.path)

    def _refill(self, st: dict, now: float) -> None:
        dt = max(0.0, now - float(st.get("ts") or now))
        st["tokens"] = min(float(self.burst), float(st.get("tokens", self.burst)) + dt * self.rate)
        st["ts"] = now

    def cooldown_left(self) -> float:
        with _flock(self.path):
            st = self._load()
        return max(0.0, float(st.get("cooldown_until") or 0) - self.clock())

    def acquire(self, max_wait_s: float = 20.0, deadline: Optional[float] = None) -> Tuple[bool, str, float]:
        """拿 1 个令牌。返回 (ok, why, waited_s)。等待不超过 max_wait_s，也不越过 deadline。
        why: ''(ok) | 'cooldown'(429 冷却中且等不起) | 'rate_wait'(令牌等不起)。"""
        waited = 0.0
        while True:
            now = self.clock()
            with _flock(self.path):
                st = self._load()
                self._refill(st, now)
                cd = float(st.get("cooldown_until") or 0) - now
                if cd <= 0 and st["tokens"] >= 1.0:
                    st["tokens"] -= 1.0
                    self._save(st)
                    return True, "", waited
                self._save(st)
                if cd > 0:
                    need, why = cd, "cooldown"
                else:
                    need, why = (1.0 - st["tokens"]) / self.rate, "rate_wait"
            budget = max_wait_s - waited
            if deadline is not None:
                budget = min(budget, deadline - now)
            if need > budget:
                return False, why, waited
            step = max(0.05, need)
            self.sleep(step)
            waited += step

    def on_result(self, status: Optional[int], retry_after: Optional[float] = None) -> float:
        """429 → 冷却 max(Retry-After, base×2^(n-1))，上限 max_cd；成功 → 连续 429 计数清零。返回冷却秒数。"""
        now = self.clock()
        with _flock(self.path):
            st = self._load()
            self._refill(st, now)
            cd = 0.0
            if status == 429:
                n = int(st.get("consec_429") or 0) + 1
                st["consec_429"] = n
                cd = min(self.max_cd, max(float(retry_after or 0), self.base_cd * (2 ** (n - 1))))
                st["cooldown_until"] = max(float(st.get("cooldown_until") or 0), now + cd)
                st["tokens"] = 0.0
            elif status is not None and 200 <= status < 400:
                st["consec_429"] = 0
            self._save(st)
        return cd


def parse_retry_after(headers: Any) -> Optional[float]:
    try:
        v = (headers or {}).get("Retry-After")
    except Exception:
        return None
    if v is None:
        return None
    try:
        return max(0.0, float(v))
    except Exception:
        return None


# --------------------------------------------------------------------------- telegram
def _plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text or ""))


def split_message(text: str, limit: int = TG_MAX_LEN) -> List[str]:
    """按行切块（我们的 HTML 标签都在单行内，按行切不会切断标签）；单行超长再硬切。"""
    text = text or ""
    if len(text) <= limit:
        return [text]
    out, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                out.append(cur)
                cur = ""
            out.append(line[:limit])
            line = line[limit:]
        add = line if not cur else cur + "\n" + line
        if len(add) > limit:
            out.append(cur)
            cur = line
        else:
            cur = add
    if cur:
        out.append(cur)
    return out


def _is_parse_error(body: Any) -> bool:
    d = str((body or {}).get("description") or "").lower() if isinstance(body, dict) else ""
    return "parse entities" in d or "can't parse" in d or "unsupported start tag" in d


def tg_post_raw(http: Any, url: str, payload: dict, timeout: float) -> Tuple[Optional[int], Any, str]:
    """POST via http.s（requests.Session），经 callmeter 计量；返回 (status, body_json, err)。
    与 Http.post_json 不同：4xx 也返回 body（要读 description / parameters.retry_after）。"""
    import callmeter  # local import: keep module importable in tests
    cap: Dict[str, Any] = {}

    def do():
        pre = getattr(http, "_pre", None)
        if callable(pre):
            pre()
        r = http.s.post(url, json=payload, timeout=timeout)
        cap["r"] = r
        return r

    def parse(r):
        n = len(r.content or b"")
        try:
            body = r.json()
        except Exception:
            body = {"ok": False, "description": (r.text or "")[:200]}
        cap["body"] = body
        ok = r.status_code < 400 and bool(isinstance(body, dict) and body.get("ok"))
        return r.status_code, ok, body, n, "" if ok else f"HTTP {r.status_code} {str(body.get('description') if isinstance(body, dict) else '')[:60]}"

    try:
        callmeter.METER.call("POST", url, do, parse=parse, use_cache=False)
    except Exception as e:  # pragma: no cover
        return None, None, f"{type(e).__name__}: {e}"
    r = cap.get("r")
    if r is None:
        return None, None, "network"
    return r.status_code, cap.get("body"), ""


def _tg_retry_loop(http: Any, url: str, base_payload: dict, *, timeout: float, attempts: int,
                   backoffs: Iterable[float], sleep: Callable[[float], None], max_retry_after: float,
                   post: Callable[..., Tuple[Optional[int], Any, str]],
                   allow_plain_fallback: bool = True) -> Tuple[bool, Optional[dict], str, bool]:
    """共用发送/编辑重试。返回 (ok, last_ok_body, last_error, retryable)."""
    plain_mode = False
    bo = list(backoffs)
    last = ""
    retryable = True
    last_body: Optional[dict] = None
    for attempt in range(1, max(1, attempts) + 1):
        payload = dict(base_payload)
        if plain_mode:
            payload["text"] = _plain(payload.get("text") or "")
            payload.pop("parse_mode", None)
        status, body, err = post(http, url, payload, timeout)
        if status is not None and status < 400 and isinstance(body, dict) and body.get("ok"):
            if attempt > 1:
                log.info("telegram ok on attempt %d (%s)", attempt, url.rsplit("/", 1)[-1])
            return True, body, "", True
        if allow_plain_fallback and status == 400 and not plain_mode and _is_parse_error(body):
            log.warning("telegram HTML parse error → plain text: %s", (body or {}).get("description"))
            plain_mode = True
            payload2 = dict(base_payload)
            payload2["text"] = _plain(base_payload.get("text") or "")
            payload2.pop("parse_mode", None)
            status2, body2, _ = post(http, url, payload2, timeout)
            if status2 is not None and status2 < 400 and isinstance(body2, dict) and body2.get("ok"):
                return True, body2, "", True
            status, body = status2, body2
        if status == 429:
            ra = ((body or {}).get("parameters") or {}).get("retry_after") if isinstance(body, dict) else None
            wait = min(max_retry_after, float(ra or 5))
            last = f"429 retry_after={ra}"
        elif status is None:
            reset = getattr(http, "reset_session", None)
            if callable(reset):
                reset()
            wait = bo[min(attempt - 1, len(bo) - 1)] if bo else 2.0
            last = err or "network"
        elif 400 <= status < 500:
            desc = (body or {}).get('description') if isinstance(body, dict) else ''
            last = f"HTTP {status} {desc}"
            # editMessageText 内容未变 → 视为成功
            if "not modified" in str(desc).lower():
                return True, body if isinstance(body, dict) else {"ok": True}, "", True
            log.error("telegram non-retryable: %s", last)
            retryable = False
            break
        else:
            wait = bo[min(attempt - 1, len(bo) - 1)] if bo else 2.0
            last = f"HTTP {status}"
        if attempt < attempts and retryable:
            log.warning("telegram attempt %d failed (%s); retry in %.0fs", attempt, last, wait)
            sleep(wait)
    return False, last_body, last, retryable


def send_telegram_ex(http: Any, token: str, chat_id: int, text: str, *, timeout: float = 30.0,
                     attempts: int = 3, backoffs: Iterable[float] = (2.0, 5.0, 10.0),
                     sleep: Callable[[float], None] = time.sleep, max_retry_after: float = 60.0,
                     queue_meta: Optional[dict] = None, outbox: Optional[Path] = None,
                     queue_on_fail: bool = True,
                     post: Optional[Callable[..., Tuple[Optional[int], Any, str]]] = None
                     ) -> Tuple[bool, Optional[int]]:
    """发送（必要时切块）。返回 (全部成功?, 首块 message_id)。失败块可写 outbox。"""
    url = f"https://api.telegram.org/BOT_TOKEN/"
    post = post or tg_post_raw
    chunks = split_message(text)
    if len(chunks) > 1:
        log.warning("telegram text %d chars > %d — split into %d chunks", len(text or ""), TG_MAX_LEN, len(chunks))
    all_ok = True
    first_mid: Optional[int] = None
    for idx, chunk in enumerate(chunks):
        base = {"chat_id": chat_id, "text": chunk, "disable_web_page_preview": True, "parse_mode": "HTML"}
        ok, body, last, retryable = _tg_retry_loop(
            http, url, base, timeout=timeout, attempts=attempts, backoffs=backoffs,
            sleep=sleep, max_retry_after=max_retry_after, post=post)
        if ok:
            if first_mid is None and isinstance(body, dict):
                try:
                    first_mid = int((body.get("result") or {}).get("message_id"))
                except Exception:
                    first_mid = None
        else:
            all_ok = False
            if queue_on_fail and retryable:
                log.error("telegram send FAILED: %s — queued to %s", last, TG_OUTBOX.name)
                enqueue(chat_id, chunk, dict(queue_meta or {}, last_error=str(last)[:120]), path=outbox)
            else:
                log.error("telegram send FAILED: %s", last)
    return all_ok, first_mid


def send_telegram(http: Any, token: str, chat_id: int, text: str, *, timeout: float = 30.0,
                  attempts: int = 3, backoffs: Iterable[float] = (2.0, 5.0, 10.0),
                  sleep: Callable[[float], None] = time.sleep, max_retry_after: float = 60.0,
                  queue_meta: Optional[dict] = None, outbox: Optional[Path] = None,
                  queue_on_fail: bool = True,
                  post: Optional[Callable[..., Tuple[Optional[int], Any, str]]] = None) -> bool:
    """发送（必要时切块）。全部块成功才 True；失败的块写 outbox（queue_meta=None 时也写，标 kind=msg）。"""
    ok, _ = send_telegram_ex(http, token, chat_id, text, timeout=timeout, attempts=attempts,
                             backoffs=backoffs, sleep=sleep, max_retry_after=max_retry_after,
                             queue_meta=queue_meta, outbox=outbox, queue_on_fail=queue_on_fail, post=post)
    return ok


def edit_telegram(http: Any, token: str, chat_id: int, message_id: int, text: str, *,
                  timeout: float = 30.0, attempts: int = 3, backoffs: Iterable[float] = (2.0, 5.0, 10.0),
                  sleep: Callable[[float], None] = time.sleep, max_retry_after: float = 60.0,
                  post: Optional[Callable[..., Tuple[Optional[int], Any, str]]] = None) -> bool:
    """editMessageText；成功 True。消息过旧/找不到等 4xx → False（由调用方改发新消息）。"""
    url = f"https://api.telegram.org/BOT_TOKEN/"
    post = post or tg_post_raw
    # 编辑不切块：调用方应保证 <4096
    if len(text or "") > TG_MAX_LEN:
        text = (text or "")[: TG_MAX_LEN - 1] + "…"
    base = {"chat_id": chat_id, "message_id": int(message_id), "text": text,
            "disable_web_page_preview": True, "parse_mode": "HTML"}
    ok, body, last, _ = _tg_retry_loop(
        http, url, base, timeout=timeout, attempts=attempts, backoffs=backoffs,
        sleep=sleep, max_retry_after=max_retry_after, post=post)
    if not ok:
        # "message is not modified" 也算成功（内容相同）
        if "not modified" in str(last).lower():
            return True
        log.warning("telegram edit failed mid=%s: %s", message_id, last)
    return ok


def pin_telegram(http: Any, token: str, chat_id: int, message_id: int, *,
                 timeout: float = 15.0, attempts: int = 2, backoffs: Iterable[float] = (1.0, 2.0),
                 sleep: Callable[[float], None] = time.sleep, max_retry_after: float = 30.0,
                 disable_notification: bool = True,
                 post: Optional[Callable[..., Tuple[Optional[int], Any, str]]] = None) -> bool:
    """pinChatMessage；无权限/失败 → False（调用方忽略，不阻扫链）。"""
    url = f"https://api.telegram.org/BOT_TOKEN/"
    post = post or tg_post_raw
    base = {"chat_id": chat_id, "message_id": int(message_id),
            "disable_notification": bool(disable_notification)}
    ok, body, last, _ = _tg_retry_loop(
        http, url, base, timeout=timeout, attempts=attempts, backoffs=backoffs,
        sleep=sleep, max_retry_after=max_retry_after, post=post)
    if not ok:
        log.info("telegram pin failed mid=%s: %s", message_id, last)
    return ok


def enqueue(chat_id: int, text: str, meta: dict, path: Optional[Path] = None) -> None:
    p = path or TG_OUTBOX
    try:
        with _flock(p):
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps({"queued_ts": time.time(), "chat_id": chat_id, "text": text,
                                    "meta": meta or {}}, ensure_ascii=False) + "\n")
    except Exception as e:
        log.warning("tg outbox enqueue failed: %s", e)


def flush_outbox(http: Any, token: str, *, proc: str, max_n: int = 5, max_age_h: float = 24.0,
                 skip_if: Optional[Callable[[dict], bool]] = None, on_sent: Optional[Callable[[dict], None]] = None,
                 path: Optional[Path] = None, send: Optional[Callable[..., bool]] = None) -> Dict[str, int]:
    """补发本进程（meta.proc==proc）的排队消息；最旧优先，每轮最多 max_n 条；>max_age_h 丢弃（记日志）。
    补发失败的留在队列（不再二次入队）。"""
    p = path or TG_OUTBOX
    res = {"sent": 0, "failed": 0, "dropped": 0, "skipped": 0, "left": 0}
    if not p.exists() or not token:
        return res
    send = send or send_telegram
    with _flock(p):
        try:
            rows = [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
        except Exception as e:
            log.warning("tg outbox read failed: %s", e)
            return res
        keep: List[dict] = []
        tried = 0
        now = time.time()
        for e in rows:
            meta = e.get("meta") or {}
            if meta.get("proc", proc) != proc:
                keep.append(e)
                continue
            if now - float(e.get("queued_ts") or now) > max_age_h * 3600:
                res["dropped"] += 1
                log.warning("tg outbox drop (>%sh): %s", max_age_h, str(meta)[:80])
                continue
            if skip_if is not None and skip_if(e):
                res["skipped"] += 1
                continue
            if tried >= max_n:
                keep.append(e)
                continue
            tried += 1
            qbj = datetime.fromtimestamp(float(e.get("queued_ts") or now), BJ_TZ).strftime("%m-%d %H:%M")
            text = f"（补发：原定北京 {qbj} 发送，当时 Telegram 连接失败）\n" + str(e.get("text") or "")
            ok = send(http, token, int(e.get("chat_id") or 0), text, queue_on_fail=False)
            if ok:
                res["sent"] += 1
                if on_sent is not None:
                    try:
                        on_sent(e)
                    except Exception:
                        pass
            else:
                res["failed"] += 1
                keep.append(e)
        tmp = p.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in keep), encoding="utf-8")
        tmp.replace(p)
        res["left"] = len(keep)
    if any(res[k] for k in ("sent", "failed", "dropped", "skipped")):
        log.info("tg outbox flush %s", res)
    return res


# --------------------------------------------------------------------------- 撞名
DEFAULT_BRANDS = ["raydium", "jupiter", "pump.fun", "pumpfun", "pumpswap", "binance", "coinbase",
                  "phantom", "solana foundation", "metamask", "uniswap", "tether", "circle"]
WORD_BRANDS = ["pump", "jup", "bnb"]  # 只按整词匹配（避免误伤 pumpkin 之类）


def majors_list(cfg: dict) -> List[str]:
    nc = cfg.get("name_collision") or {}
    lst = nc.get("majors")
    if lst is None:
        lst = (cfg.get("x_heat") or {}).get("no_ca_cashtag_ignore") or []
    return [str(x).upper().lstrip("$") for x in lst if x]


def name_collision(symbol: Any, name: Any, cfg: dict) -> str:
    """'' = 不撞；否则返回原因。ticker 或名称（去空格/符号）与主流币完全相同；或名称含知名协议/品牌。"""
    nc = cfg.get("name_collision") or {}
    if not nc.get("enabled", False):
        return ""
    majors = set(majors_list(cfg))
    sym = re.sub(r"[^A-Z0-9]", "", str(symbol or "").upper())
    nm_raw = str(name or "")
    nm = re.sub(r"[^A-Z0-9]", "", nm_raw.upper())
    if sym and sym in majors:
        return f"ticker=${sym}(主流币)"
    names = {re.sub(r"[^A-Z0-9]", "", str(x).upper()) for x in (nc.get("major_names") or [])}
    if nm and (nm in majors or nm in names):
        return f"名称={nm_raw}(主流币)"
    low = nm_raw.lower()
    for b in nc.get("brand_substr") or DEFAULT_BRANDS:
        b = str(b).lower()
        if b and b in low:
            return f"名称含品牌「{b}」"
    words = set(re.findall(r"[a-z0-9]+", low)) | ({sym.lower()} if sym else set())
    for b in nc.get("brand_words") or WORD_BRANDS:
        if str(b).lower() in words:
            return f"名称含品牌「{b}」"
    return ""
