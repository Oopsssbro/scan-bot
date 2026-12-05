"""Append-only alert journal for scan-bot Telegram pushes. Zero Grok, zero TG spam."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

BJ_TZ = timezone(timedelta(hours=8))
BASE_DIR = Path(__file__).resolve().parent
JOURNAL_DIR = BASE_DIR / "alert_journal"


def _bj_now() -> str:
    return datetime.now(BJ_TZ).strftime("%F %T")


def _bj_day() -> str:
    return datetime.now(BJ_TZ).strftime("%F")


def append_alert(
    *,
    track: str,
    symbol: Any = None,
    mint: Any = None,
    mc: Any = None,
    liq: Any = None,
    vol_1h: Any = None,
    holders: Any = None,
    price: Any = None,
    reason: Any = "",
    tg_ok: bool = True,
    extra: Optional[dict] = None,
) -> None:
    """Write one JSONL line to alerts.jsonl and YYYY-MM-DD.jsonl."""
    try:
        JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
        reason_s = str(reason or "").replace("\n", " ").strip()
        if len(reason_s) > 240:
            reason_s = reason_s[:237] + "..."
        row = {
            "ts_bj": _bj_now(),
            "ts": round(datetime.now(BJ_TZ).timestamp(), 1),
            "track": str(track or "?"),
            "symbol": (str(symbol).lstrip("$") if symbol is not None else None),
            "mint": str(mint) if mint else None,
            "mc": mc,
            "liq": liq,
            "vol_1h": vol_1h,
            "holders": holders,
            "price": price,
            "reason": reason_s,
            "tg_ok": bool(tg_ok),
        }
        if extra:
            for k, v in extra.items():
                if k not in row:
                    row[k] = v
        line = json.dumps(row, ensure_ascii=False) + "\n"
        for name in ("alerts.jsonl", f"{_bj_day()}.jsonl"):
            with open(JOURNAL_DIR / name, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        # never break the scan path
        pass
    else:
        # Muse/Lux read-only feed: after journal write only. Never break scan path.
        try:
            import lux_feed
            lux_feed.record_from_alert(
                track=track, symbol=symbol, mint=mint, mc=mc, liq=liq,
                reason=reason_s, extra=extra,
            )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 重复预警标注（2026-10-27）：同一 CA 多次推送时，标「第 N 次预警」+ 较上次变化 + 趋势。
# 只读 alerts.jsonl（增量索引，内存缓存），零额外 API / Grok 调用；不改任何去重/冷却规则。
# ---------------------------------------------------------------------------
import html as _html
import os as _os

_IDX: dict = {}          # mint -> [row, ...]（按写入顺序）
_IDX_OFF = 0             # 已读到 alerts.jsonl 的字节偏移
_IDX_INO = None


def _refresh_index() -> None:
    global _IDX, _IDX_OFF, _IDX_INO
    path = JOURNAL_DIR / "alerts.jsonl"
    try:
        st = _os.stat(path)
    except OSError:
        return
    if _IDX_INO != st.st_ino or st.st_size < _IDX_OFF:
        _IDX, _IDX_OFF, _IDX_INO = {}, 0, st.st_ino
    if st.st_size == _IDX_OFF:
        return
    try:
        with open(path, "rb") as f:
            f.seek(_IDX_OFF)
            chunk = f.read()
    except OSError:
        return
    end = chunk.rfind(b"\n")
    if end < 0:
        return
    for raw in chunk[: end + 1].splitlines():
        try:
            r = json.loads(raw.decode("utf-8"))
        except Exception:
            continue
        m = r.get("mint")
        if m and r.get("tg_ok", True):
            _IDX.setdefault(str(m), []).append(r)
    _IDX_OFF += end + 1


def prior_alerts(mint: Any) -> list:
    """该 CA 之前所有成功推送的日志行（旧→新）。"""
    if not mint:
        return []
    try:
        _refresh_index()
    except Exception:
        return []
    return list(_IDX.get(str(mint), []))


def _num(v: Any) -> Optional[float]:
    try:
        if v is None or v == "":
            return None
        f = float(v)
        return f if f == f else None
    except Exception:
        return None


def _wan(n: Optional[float], usd: bool = True) -> str:
    if n is None:
        return "n/a"
    p = "$" if usd else ""
    a = abs(n)
    s = "-" if n < 0 else ""
    if a >= 1e8:
        return f"{s}{p}{a/1e8:.2f}亿"
    if a >= 1e4:
        return f"{s}{p}{a/1e4:.1f}万"
    return f"{s}{p}{a:,.0f}"


def _price(n: Optional[float]) -> str:
    if n is None:
        return "n/a"
    if n >= 1:
        return f"${n:,.4f}"
    return f"${n:.3g}" if n >= 0.001 else f"${n:.4g}"


def _ts_of(r: dict) -> Optional[float]:
    t = _num(r.get("ts"))
    if t:
        return t
    s = r.get("ts_bj")
    if not s:
        return None
    try:
        return datetime.strptime(str(s), "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ_TZ).timestamp()
    except Exception:
        return None


def _ago(sec: Optional[float]) -> str:
    if sec is None:
        return "n/a"
    sec = max(0.0, sec)
    if sec < 3600:
        return f"{sec/60:.0f}分钟"
    if sec < 86400:
        return f"{sec/3600:.1f}小时"
    return f"{sec/86400:.1f}天"


def _delta(name: str, prev: Optional[float], cur: Optional[float], kind: str = "usd") -> Optional[str]:
    if prev is None or cur is None:
        return None
    fmt = {"usd": _wan, "int": lambda x: _wan(x, usd=False), "price": _price}.get(kind, _wan)
    d = cur - prev
    if prev:
        pct = d / abs(prev) * 100
        pct_s = f"{pct:+.1f}%"
    else:
        pct = 0.0
        pct_s = "n/a"
    arrow = "↑" if d > 0 else ("↓" if d < 0 else "→")
    if kind == "price":
        d_s = ""
    elif kind == "int":
        d_s = f"{'+' if d >= 0 else ''}{d:,.0f} "
    else:
        d_s = f"{'+' if d >= 0 else '-'}{_wan(abs(d))} "
    return f"{name} {fmt(prev)}→{fmt(cur)} {arrow}{d_s}({pct_s})"


def _trend_word(vals: list, kind: str) -> str:
    v = [x for x in vals if x is not None]
    if len(v) < 2:
        return ""
    first, last, hi, lo = v[0], v[-1], max(v), min(v)
    inc = all(b >= a for a, b in zip(v, v[1:]))
    dec = all(b <= a for a, b in zip(v, v[1:]))
    ch = (last - first) / abs(first) if first else 0.0
    if kind == "liq":
        if dec and ch <= -0.1:
            return "流动性在撤"
        if inc and ch >= 0.1:
            return "流动性在加"
        if last < hi * 0.8:
            return "流动性回撤"
        return "流动性稳定"
    if kind == "holders":
        if ch >= 0.05:
            return "持有人增长"
        if ch <= -0.05:
            return "持有人流失"
        return "持有人持平"
    # mc
    if abs(ch) < 0.05 and len(v) == 2:
        return "基本持平"
    if inc:
        return "持续走强" if len(v) >= 3 else "走强"
    if dec:
        return "持续走弱" if len(v) >= 3 else "走弱"
    if hi > max(first, last) * 1.1 and last < hi * 0.85:
        return "冲高回落"
    if lo < min(first, last) * 0.9 and last > lo * 1.15:
        return "探底回升"
    return "震荡" + ("偏强" if ch > 0 else "偏弱")


def _series(vals: list, fmt, max_pts: int = 6) -> str:
    v = [x for x in vals if x is not None]
    if len(v) > max_pts:
        v = v[:1] + ["…"] + v[-(max_pts - 2):]
    return "→".join(x if isinstance(x, str) else fmt(x) for x in v)


def repeat_block(mint: Any, cur: dict, seen_entry: Optional[dict] = None, now: Optional[float] = None) -> str:
    """返回插入 TG 消息的重复预警块（HTML 安全，纯文本回退也可读）。

    cur: {mc, liq, holders, vol_1h, price, track, heat, smart_n}
    seen_entry: scanner seen.json 的条目（日志建立前推过的 CA 兜底首推时间/上次 MC）。
    """
    try:
        now = now or datetime.now(BJ_TZ).timestamp()
        prior = prior_alerts(mint)
        if not prior:
            se = seen_entry or {}
            if se.get("first_ts"):
                ft = datetime.fromtimestamp(float(se["first_ts"]), BJ_TZ).strftime("%m-%d %H:%M")
                lt = _num(se.get("last_ts"))
                parts = [f"🔁 再次预警（日志建立前已推过）· 首次 {ft}（北京）· 距上次 {_ago(now - lt if lt else None)}"]
                d = _delta("MC", _num(se.get("last_mc")), _num(cur.get("mc")))
                if d:
                    parts.append("较上次: " + d + " | 其他指标 n/a")
                return "\n".join(_html.escape(p, quote=False) for p in parts)
            return "🆕 首次预警"
        n = len(prior) + 1
        last = prior[-1]
        t_first, t_last = _ts_of(prior[0]), _ts_of(last)
        first_s = datetime.fromtimestamp(t_first, BJ_TZ).strftime("%m-%d %H:%M") if t_first else str(prior[0].get("ts_bj") or "?")
        tracks = [str(r.get("track") or "?") for r in prior]
        head = (f"🔁 第 {n} 次预警 · 首次 {first_s}（北京）· 距上次 {_ago(now - t_last if t_last else None)}"
                f"（上次: {tracks[-1]}）")
        lines = [head]
        metrics = [
            ("市值", "mc", "usd"), ("流动性", "liq", "usd"), ("持有人", "holders", "int"),
            ("1h量", "vol_1h", "usd"), ("价格", "price", "price"),
            ("X热度", "heat", "int"), ("聪明钱", "smart_n", "int"),
        ]
        dl, na = [], []
        for label, k, kind in metrics:
            d = _delta(label, _num(last.get(k)), _num(cur.get(k)), kind)
            if d:
                dl.append(d)
            elif k in ("mc", "liq", "holders"):
                na.append(label)
        lines.append("较上次:")
        lines += ["· " + d for d in dl]
        if na:
            lines.append("· " + " / ".join(na) + " n/a（上次或本次无数据）")
        # 趋势（全部历史 + 本次）
        tr = []
        mcs = [_num(r.get("mc")) for r in prior] + [_num(cur.get("mc"))]
        liqs = [_num(r.get("liq")) for r in prior] + [_num(cur.get("liq"))]
        hds = [_num(r.get("holders")) for r in prior] + [_num(cur.get("holders"))]
        if len([x for x in mcs if x is not None]) >= 2:
            tr.append(f"MC {_series(mcs, _wan)} {_trend_word(mcs, 'mc')}")
        if len([x for x in liqs if x is not None]) >= 2:
            tr.append(f"Liq {_series(liqs, _wan)} {_trend_word(liqs, 'liq')}")
        if len([x for x in hds if x is not None]) >= 2:
            tr.append(f"持有人 {_series(hds, lambda x: _wan(x, usd=False))} {_trend_word(hds, 'holders')}")
        if tr:
            lines.append("趋势: " + "；".join(tr))
        if len(set(tracks + [str(cur.get('track') or '?')])) > 1:
            lines.append("轨道: " + "→".join(tracks + [str(cur.get("track") or "?")]))
        return "\n".join(_html.escape(x, quote=False) for x in lines)
    except Exception:
        return ""


def annotate(msg: str, block: str) -> str:
    """把块插到标题行之后。"""
    if not block:
        return msg
    head, sep, rest = msg.partition("\n")
    return f"{head}\n{block}{sep}{rest}" if sep else f"{msg}\n{block}"
