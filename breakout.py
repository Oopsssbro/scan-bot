"""2026-11-04【突破重检】观察名单（Kyxos 批准，零 Grok / 零 AI）。

收录近 72h 被判「不推」的 Solana CA（state/near_miss.jsonl + 主扫/热榜的 hardgate/tighten 否决），
每轮顺带复查至多 N 个：
  1h 成交 > 24h 成交/24 × 3  且  当前价 > 近 7 天横盘上沿（GT OHLCV 4h 线最高价，排除当前未收 K）
→ 安全硬门槛（RPC 权限 / RugCheck rugged·critical·score / hardgate）仍须全过才推【突破重检】。
同一 CA 24h 内最多推一次。已归零/流动性极低的死盘直接剔除，不跟。
本模块只放纯逻辑与状态；外呼与推送在 scanner.run_breakout_recheck（复用 Http/callmeter 缓存/令牌桶）。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
TRACK = "突破重检"
GT_OHLCV = ("https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/{tf}"
            "?aggregate={agg}&limit={limit}&currency=usd&token={token}")

DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "state_file": "state/breakout_watch.json",
    "watch_hours": 72,             # 被判不推后 72h 过期剔除
    "max_watch": 500,              # 名单上限（超出按最近被拒时间保留）
    "max_checks_per_round": 30,    # 每轮最多复查 N 个（DS 单查，60s 缓存）
    "recheck_interval_s": 600,     # 同一 CA 两次复查最少间隔
    "vol_mult": 3.0,               # h1 成交 > h24/24 × 3
    "vol_1h_min": 0,               # 可选绝对下限（默认 0 = 只看倍数）
    "dead_liq_min": 3000,          # 合计流动性 < $3k → 视为死盘剔除
    "dead_mc_min": 10000,          # MC < $10k → 视为归零剔除
    "dead_miss_max": 3,            # DexScreener 连续 N 次查不到 → 剔除
    "range_days": 7,
    "ohlcv_timeframe": "hour",
    "ohlcv_aggregate": 4,          # 4h 线
    "ceiling": "high",             # high = 近 7 天最高价；close = 最高收盘
    "min_candles": 6,              # 少于 6 根已收 K（~1 天）不判突破
    "ceiling_cache_s": 10800,      # 横盘上沿缓存 3h（存在名单文件里，重启不丢）
    "max_gt_per_round": 5,         # 每轮最多拉 N 次 GT OHLCV（GT 全局 25/min 令牌桶照旧）
    "breakout_margin": 0.0,        # 价格需 > 上沿 × (1+margin)
    "push_dedupe_hours": 24,       # 同一 CA 24h 内最多推一次
    "max_pushes_per_round": 2,
    "rc_score_max": 35,            # RugCheck normalised 上限（同热榜/二段）
    "hardgate_skip_rules": [],     # 默认 hardgate 五条全跑
    "sources": {"near_miss": True, "veto": True},
}


def cfg_of(cfg: Optional[dict]) -> dict:
    c = dict(DEFAULTS)
    user = (cfg or {}).get("breakout_recheck") or {}
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(c.get(k), dict):
            c[k] = {**c[k], **v}
        else:
            c[k] = v
    return c


def enabled(cfg: Optional[dict]) -> bool:
    return bool(((cfg or {}).get("breakout_recheck") or {}).get("enabled", False))


def state_path(cfg: Optional[dict]) -> Path:
    p = Path(str(cfg_of(cfg).get("state_file") or DEFAULTS["state_file"]))
    return p if p.is_absolute() else BASE_DIR / p


def is_solana_mint(m: Any) -> bool:
    s = str(m or "")
    return 32 <= len(s) <= 48 and not s.lower().startswith("0x")


# --------------------------------------------------------------------------- state
def load_state(path: Path) -> dict:
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(d, dict):
            d.setdefault("watch", {})
            d.setdefault("nm_offset", 0)
            return d
    except Exception:
        pass
    return {"watch": {}, "nm_offset": 0}


def save_state(st: dict, path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def add(st: dict, mint: str, *, symbol: Any = None, source: str = "", detail: str = "",
        ts: Optional[float] = None) -> bool:
    """收录一个「被判不推」的 CA；已在名单则刷新最近被拒时间。死盘不复活。"""
    if not is_solana_mint(mint):
        return False
    ts = float(ts if ts is not None else time.time())
    w = st.setdefault("watch", {})
    e = w.get(mint)
    if e is None:
        e = {"first_ts": ts, "last_reject_ts": ts, "symbol": str(symbol or ""), "sources": [],
             "last_check_ts": 0, "miss": 0}
        w[mint] = e
    if e.get("dead"):
        return False
    e["last_reject_ts"] = max(float(e.get("last_reject_ts") or 0), ts)
    if symbol and not e.get("symbol"):
        e["symbol"] = str(symbol)
    if source and source not in e["sources"]:
        e["sources"] = (e.get("sources") or []) + [source]
    if detail:
        e["detail"] = str(detail)[:120]
    return True


def ingest_near_miss(st: dict, path: Path, *, now: Optional[float] = None, hours: float = 72) -> int:
    """增量读 near_miss.jsonl（记字节偏移；文件被截断则从头）。只收近 hours 内、Solana 的。"""
    now = float(now if now is not None else time.time())
    path = Path(path)
    if not path.exists():
        return 0
    size = path.stat().st_size
    off = int(st.get("nm_offset") or 0)
    if off > size:
        off = 0
    n = 0
    with open(path, "rb") as f:
        f.seek(off)
        data = f.read()
    # 只处理完整行
    cut = data.rfind(b"\n")
    if cut < 0:
        return 0
    chunk, st["nm_offset"] = data[:cut + 1], off + cut + 1
    for line in chunk.splitlines():
        try:
            r = json.loads(line)
        except Exception:
            continue
        ts = float(r.get("ts") or 0)
        if now - ts > hours * 3600:
            continue
        if add(st, r.get("mint") or "", symbol=r.get("symbol"),
               source=f"near_miss:{r.get('track')}/{r.get('gate')}",
               detail=str(r.get("detail") or ""), ts=ts):
            n += 1
    return n


def prune(st: dict, *, now: Optional[float] = None, hours: float = 72, seen: Optional[dict] = None,
          max_watch: int = 500) -> Dict[str, int]:
    """剔除：超过 hours 没再被拒 / 死盘 / 已被其它轨推过（不再是「不推」）。"""
    now = float(now if now is not None else time.time())
    w = st.setdefault("watch", {})
    out = {"expired": 0, "dead": 0, "pushed_elsewhere": 0, "overflow": 0}
    for m in list(w):
        e = w[m]
        if e.get("dead"):
            w.pop(m)
            out["dead"] += 1
            continue
        if now - float(e.get("last_reject_ts") or 0) > hours * 3600:
            w.pop(m)
            out["expired"] += 1
            continue
        s = (seen or {}).get(m)
        if s and s.get("track") != TRACK:
            w.pop(m)
            out["pushed_elsewhere"] += 1
    if len(w) > max_watch:
        keep = sorted(w, key=lambda k: -float(w[k].get("last_reject_ts") or 0))[:max_watch]
        ks = set(keep)
        for m in list(w):
            if m not in ks:
                w.pop(m)
                out["overflow"] += 1
    return out


def due(st: dict, *, now: Optional[float] = None, limit: int = 30, interval_s: float = 600) -> List[str]:
    """本轮要复查的 CA：距上次复查 ≥ interval_s，最久没查的优先，最多 limit 个。"""
    now = float(now if now is not None else time.time())
    w = st.get("watch") or {}
    c = [m for m, e in w.items() if not e.get("dead")
         and now - float(e.get("last_check_ts") or 0) >= interval_s]
    c.sort(key=lambda m: float(w[m].get("last_check_ts") or 0))
    return c[:max(0, int(limit))]


# --------------------------------------------------------------------------- rules
def dead_reason(row: Optional[dict], c: dict) -> str:
    if not row:
        return ""
    liq, mc = row.get("liq"), row.get("mc")
    if liq is not None and float(liq) < float(c.get("dead_liq_min", 3000)):
        return f"Liq{float(liq):.0f}<{c.get('dead_liq_min')}"
    if mc is not None and float(mc) < float(c.get("dead_mc_min", 10000)):
        return f"MC{float(mc):.0f}<{c.get('dead_mc_min')}"
    if mc is None and liq is None:
        return "无MC/Liq"
    return ""


def vol_spike(row: dict, mult: float = 3.0, vol_1h_min: float = 0) -> Tuple[bool, Optional[float]]:
    """h1 成交 > h24/24 × mult → (True, 倍数)。h24 缺失/0 → 不判。"""
    v1 = float(row.get("vol_1h") or 0)
    v24 = float(row.get("vol_24h") or 0)
    if v24 <= 0:
        return False, None
    ratio = v1 / (v24 / 24.0)
    return (ratio > float(mult) and v1 >= float(vol_1h_min or 0)), ratio


def ohlcv_url(pool: str, c: dict, token: str = "base") -> str:
    """token=CA：GT 有时把本币当 quote（如 wXMR/MEOWNERO），必须指定按本币计价。"""
    agg = max(1, int(c.get("ohlcv_aggregate") or 4))
    tf = str(c.get("ohlcv_timeframe") or "hour")
    hours_per = agg * (24 if tf == "day" else 1)
    limit = int(float(c.get("range_days") or 7) * 24 / hours_per) + 2
    return GT_OHLCV.format(pool=pool, tf=tf, agg=agg, limit=min(1000, limit), token=token or "base")


def candle_seconds(c: dict) -> int:
    agg = max(1, int(c.get("ohlcv_aggregate") or 4))
    tf = str(c.get("ohlcv_timeframe") or "hour")
    return agg * (86400 if tf == "day" else 3600 if tf == "hour" else 60)


def parse_ohlcv(data: Any) -> List[list]:
    try:
        lst = data["data"]["attributes"]["ohlcv_list"]
        return [r for r in lst if isinstance(r, (list, tuple)) and len(r) >= 5]
    except Exception:
        return []


def range_ceiling(ohlcv: Iterable[list], *, now: Optional[float] = None, days: float = 7,
                  candle_s: int = 14400, mode: str = "high") -> Tuple[Optional[float], int]:
    """近 days 天已收 K 的最高价（mode=high）或最高收盘（close）。排除当前未收 K。
    → (上沿, 参与 K 线数)。"""
    now = float(now if now is not None else time.time())
    lo = now - days * 86400
    cur_start = now - candle_s  # 开始时间晚于此 = 仍在走的当前 K
    idx = 2 if mode == "high" else 4
    vals = []
    for r in ohlcv or []:
        try:
            ts = float(r[0])
            if ts < lo or ts > cur_start:
                continue
            v = float(r[idx])
            if v > 0:
                vals.append(v)
        except Exception:
            continue
    if not vals:
        return None, 0
    return max(vals), len(vals)


def is_breakout(price: Any, ceiling: Optional[float], margin: float = 0.0) -> bool:
    try:
        p = float(price)
    except Exception:
        return False
    if ceiling is None or ceiling <= 0 or p <= 0:
        return False
    return p > float(ceiling) * (1.0 + float(margin or 0))


def can_push(entry: Optional[dict], *, now: Optional[float] = None, dedupe_h: float = 24,
             journal_rows: Optional[list] = None) -> bool:
    """同一 CA【突破重检】24h 内最多一次（名单记录 + alert_journal 双查）。"""
    now = float(now if now is not None else time.time())
    lim = dedupe_h * 3600
    if entry and now - float(entry.get("last_push_ts") or 0) < lim:
        return False
    for r in journal_rows or []:
        if r.get("track") != TRACK:
            continue
        try:
            if now - float(r.get("ts") or 0) < lim:
                return False
        except Exception:
            continue
    return True


def ceiling_cached(entry: dict, pool: str, now: float, ttl: float) -> Optional[Tuple[Optional[float], int]]:
    ce = entry.get("ceil") or {}
    if ce and ce.get("pool") == pool and now - float(ce.get("ts") or 0) < ttl:
        return ce.get("v"), int(ce.get("n") or 0)
    return None
