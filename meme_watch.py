"""【MEME盯盘】Robinhood Chain $MEME 仓位监控。零 Grok / 零 AI。

接入 scanner 5 分钟一轮：拉价/市值/AMC 主池流动性/买卖量/GoPlus/持有人/鲸鱼余额，
只在触发条件时：发 TG【MEME盯盘】+ 写 outbox/meme_watch_alert_<ts>.json + 打 ALERT 日志行。
不自动卖出。
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import callmeter

log = logging.getLogger("scan-bot.meme_watch")

BJ_TZ = timezone(timedelta(hours=8))
BASE_DIR = Path(__file__).resolve().parent
STATE_PATH = BASE_DIR / "state" / "meme_watch.json"
OUTBOX_DIR = BASE_DIR / "outbox"

MEME_CA = "0x385F4f8ae47651ce5F58F5265395a669f8281e18"
DS_TOKEN = "https://api.dexscreener.com/latest/dex/tokens/{}"
GOPLUS = "https://api.gopluslabs.io/api/v1/token_security/{chain_id}?contract_addresses={ca}"
GT_INFO = "https://api.geckoterminal.com/api/v2/networks/robinhood/tokens/{ca}/info"
RH_RPC_DEFAULT = "https://rpc.mainnet.chain.robinhood.com"
BALANCEOF_SEL = "0x70a08231"

# GoPlus 返回的 transfer_pausable=1 表示「合约具备暂停转账能力」，不是「当前已暂停」。
# 本币基线即为 1；默认只在「从 0→1 翻转」或其他异常标志变化时告警（见 config）。


def _bj(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(ts or time.time(), BJ_TZ).strftime("%F %T")


def _bj_dt(ts: Optional[float] = None) -> datetime:
    return datetime.fromtimestamp(ts or time.time(), BJ_TZ)


def _f(x: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        if x is None:
            return default
        return float(x)
    except Exception:
        return default


def _load_state(path: Path = STATE_PATH) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8")) or {}
    except Exception as e:
        log.warning("meme_watch: state load failed: %s", e)
        return {}


def _save_state(st: dict, path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _cfg(root: dict) -> dict:
    return (root or {}).get("meme_watch") or {}


def fmt_usd(n: Optional[float]) -> str:
    if n is None:
        return "N/A"
    n = float(n)
    if abs(n) >= 1_000_000:
        return f"${n/1_000_000:.2f}M"
    if abs(n) >= 1_000:
        return f"${n/1_000:.1f}k"
    if abs(n) >= 1:
        return f"${n:.4f}"
    return f"${n:.6f}"


def fmt_tok(n: Optional[float]) -> str:
    if n is None:
        return "N/A"
    n = float(n)
    if abs(n) >= 1_000_000:
        return f"{n/1_000_000:.2f}M"
    if abs(n) >= 1_000:
        return f"{n/1_000:.1f}k"
    return f"{n:.0f}"


# ---------- fetchers (via scanner Http → callmeter) ----------

def fetch_dex_snapshot(http, ca: str) -> dict:
    """DexScreener：MEME 价/市值（优先 MEME/USDG 最大流动性）、AMC/MEME 主池流动性、1h 买卖量。"""
    data = http.get(DS_TOKEN.format(ca))
    pairs = [p for p in (data.get("pairs") or []) if (p.get("chainId") or "").lower() == "robinhood"] if isinstance(data, dict) else []
    out: Dict[str, Any] = {
        "chain": "robinhood", "price": None, "mc": None, "fdv": None,
        "amc_liq": None, "amc_pair": None, "amc_pair_url": None,
        "price_pair": None, "price_pair_url": None, "quote_sym": None,
        "vol_1h": 0.0, "vol_buys_1h": 0.0, "vol_sells_1h": 0.0,
        "tx_buys_1h": 0, "tx_sells_1h": 0, "usdg_liq": 0.0, "weth_liq": 0.0,
        "pairs_n": len(pairs),
    }
    ca_l = ca.lower()
    amc_best = None
    price_best = None

    def liq(p):
        return float((p.get("liquidity") or {}).get("usd") or 0)

    for p in pairs:
        base = (p.get("baseToken") or {})
        quote = (p.get("quoteToken") or {})
        b_a, q_a = (base.get("address") or "").lower(), (quote.get("address") or "").lower()
        b_s, q_s = (base.get("symbol") or "").upper(), (quote.get("symbol") or "").upper()
        # AMC/MEME 主池：一边是 AMC、一边是本 MEME
        is_amc = ({b_s, q_s} == {"AMC", "MEME"}) or (
            ca_l in (b_a, q_a) and ("AMC" in b_s or "AMC" in q_s or "AMC" in (base.get("name") or "").upper()
                                    or "AMC" in (quote.get("name") or "").upper())
        )
        if is_amc and (amc_best is None or liq(p) > liq(amc_best)):
            amc_best = p
        # MEME 定价对：base=MEME
        if b_a == ca_l:
            if q_s == "USDG":
                out["usdg_liq"] = max(out["usdg_liq"], liq(p))
            if q_s == "WETH":
                out["weth_liq"] = max(out["weth_liq"], liq(p))
            if price_best is None or liq(p) > liq(price_best):
                price_best = p
            # 累加 1h 买卖量（所有 MEME-as-base 池）
            vol = p.get("volume") or {}
            tx = (p.get("txns") or {}).get("h1") or {}
            v1 = float(vol.get("h1") or 0)
            buys, sells = int(tx.get("buys") or 0), int(tx.get("sells") or 0)
            tot = buys + sells
            out["vol_1h"] += v1
            out["tx_buys_1h"] += buys
            out["tx_sells_1h"] += sells
            if tot > 0:
                out["vol_buys_1h"] += v1 * buys / tot
                out["vol_sells_1h"] += v1 * sells / tot

    if amc_best:
        out["amc_liq"] = liq(amc_best)
        out["amc_pair"] = amc_best.get("pairAddress")
        out["amc_pair_url"] = amc_best.get("url")
    if price_best:
        out["price"] = _f(price_best.get("priceUsd"))
        out["mc"] = _f(price_best.get("marketCap")) or _f(price_best.get("fdv"))
        out["fdv"] = _f(price_best.get("fdv"))
        out["price_pair"] = price_best.get("pairAddress")
        out["price_pair_url"] = price_best.get("url")
        out["quote_sym"] = ((price_best.get("quoteToken") or {}).get("symbol"))
    return out


def fetch_goplus(http, ca: str, chain_id: int = 4663) -> dict:
    data = http.get(GOPLUS.format(chain_id=chain_id, ca=ca))
    out = {"ok": False, "transfer_pausable": None, "is_honeypot": None, "is_blacklisted": None,
           "buy_tax": None, "sell_tax": None, "holder_count": None, "total_supply": None,
           "can_take_back_ownership": None, "owner_change_balance": None, "flags": []}
    if not isinstance(data, dict) or data.get("code") not in (1, "1"):
        return out
    raw = (data.get("result") or {}).get(ca.lower()) or (data.get("result") or {}).get(ca)
    if not isinstance(raw, dict):
        # try any key
        res = data.get("result") or {}
        if isinstance(res, dict) and res:
            raw = next(iter(res.values()))
    if not isinstance(raw, dict):
        return out
    out["ok"] = True
    for k in ("transfer_pausable", "is_honeypot", "is_blacklisted", "can_take_back_ownership",
              "owner_change_balance", "hidden_owner", "is_proxy", "is_mintable"):
        v = raw.get(k)
        if v is not None:
            out[k] = str(v)
            if str(v) in ("1", "true", "True") and k != "transfer_pausable":
                out["flags"].append(k)
    out["buy_tax"] = raw.get("buy_tax")
    out["sell_tax"] = raw.get("sell_tax")
    out["holder_count"] = _f(raw.get("holder_count"))
    out["total_supply"] = _f(raw.get("total_supply"))
    # tax spike as anomaly
    try:
        if float(raw.get("buy_tax") or 0) > 0 or float(raw.get("sell_tax") or 0) > 0:
            out["flags"].append(f"tax(buy={raw.get('buy_tax')},sell={raw.get('sell_tax')})")
    except Exception:
        pass
    return out


def fetch_gt_holders(http, ca: str) -> Optional[int]:
    data = http.get(GT_INFO.format(ca=ca.lower()))
    try:
        h = (((data or {}).get("data") or {}).get("attributes") or {}).get("holders") or {}
        return int(h.get("count")) if h.get("count") is not None else None
    except Exception:
        return None


def _pad_addr(addr: str) -> str:
    a = addr.lower().replace("0x", "")
    return a.rjust(64, "0")


def rpc_balance_of(http, rpc: str, token: str, wallet: str, decimals: int = 18) -> Optional[float]:
    payload = {
        "jsonrpc": "2.0", "id": 1, "method": "eth_call",
        "params": [{"to": token, "data": BALANCEOF_SEL + _pad_addr(wallet)}, "latest"],
    }
    data = http.post_json(rpc, payload)
    if not isinstance(data, dict) or "result" not in data or data.get("result") in (None, "0x"):
        return None
    try:
        return int(data["result"], 16) / (10 ** decimals)
    except Exception:
        return None


# ---------- triggers ----------

def evaluate_triggers(snap: dict, st: dict, cfg: dict, now: Optional[float] = None) -> List[dict]:
    """Return list of {id, severity, detail}. Pure function for tests."""
    now = now or time.time()
    fires: List[dict] = []
    mc = snap.get("mc")
    price = snap.get("price")
    amc_liq = snap.get("amc_liq")
    supply = float(cfg.get("supply") or snap.get("total_supply") or 1_000_000_000)

    hard_mc = float(cfg.get("hard_sl_mc") or 5_500_000)
    if mc is not None and mc < hard_mc:
        fires.append({"id": "hard_sl", "severity": 3,
                      "detail": f"硬止损：MC {fmt_usd(mc)} < {fmt_usd(hard_mc)}（价 {fmt_usd(price)}）"})

    amc_min = float(cfg.get("amc_liq_min") or 700_000)
    if amc_liq is not None and amc_liq < amc_min:
        fires.append({"id": "amc_liq", "severity": 3,
                      "detail": f"AMC主池流动性 {fmt_usd(amc_liq)} < {fmt_usd(amc_min)}"})

    # transfer / anomaly
    gp = snap.get("goplus") or {}
    prev_gp = (st.get("last_goplus") or {})
    alert_cap = bool(cfg.get("alert_transfer_pausable_capability", False))
    tp = str(gp.get("transfer_pausable") or "")
    prev_tp = str(prev_gp.get("transfer_pausable") or "")
    if alert_cap and tp in ("1", "true", "True"):
        fires.append({"id": "transfer_pausable", "severity": 2,
                      "detail": "GoPlus transfer_pausable=1（合约具备暂停能力）"})
    elif tp in ("1", "true", "True") and prev_tp in ("0", "false", "False", ""):
        # 仅在从无/0 翻转到 1 时告警（首次播种 prev 为空且基线为 1 时：用 seed 跳过）
        if st.get("seeded_goplus"):
            fires.append({"id": "transfer_pausable_flip", "severity": 3,
                          "detail": "GoPlus transfer_pausable 0→1（暂停能力新出现）"})
    for fl in gp.get("flags") or []:
        prev_flags = set(prev_gp.get("flags") or [])
        if fl not in prev_flags:
            fires.append({"id": f"anomaly:{fl}", "severity": 3,
                          "detail": f"转账/安全异常新出现：{fl}"})

    # whale deltas
    w = snap.get("whales") or {}
    prev_w = st.get("whale_balances") or {}
    hist = st.get("whale_history") or []  # [{ts, balances:{addr:amt}}]
    sell_1 = float(cfg.get("whale_net_sell_tokens") or 1_000_000)
    # primary whale (0x0c17…)
    primary = (cfg.get("whale_primary") or "").lower()
    if primary and primary in w and primary in prev_w and w[primary] is not None and prev_w[primary] is not None:
        delta = float(prev_w[primary]) - float(w[primary])
        if delta > sell_1:
            fires.append({"id": "whale_primary_sell", "severity": 3,
                          "detail": f"主鲸 {primary[:8]}… 本轮净卖 {fmt_tok(delta)}（>{fmt_tok(sell_1)}）"})

    # combined 24h sell > 2% supply
    pct = float(cfg.get("whale_24h_sell_pct_supply") or 0.02)
    addrs = [a.lower() for a in (cfg.get("whale_addresses") or [])]
    if addrs and hist:
        cut = now - 86400
        # oldest sample within 24h
        old = None
        for h in hist:
            if float(h.get("ts") or 0) >= cut:
                old = h
                break
        if old is None and hist:
            old = hist[0] if float(hist[0].get("ts") or 0) >= cut - 3600 else None
        if old:
            sold = 0.0
            for a in addrs:
                po = (old.get("balances") or {}).get(a)
                cu = w.get(a)
                if po is not None and cu is not None and float(po) > float(cu):
                    sold += float(po) - float(cu)
            if supply > 0 and sold / supply >= pct:
                fires.append({"id": "whale_24h_sell", "severity": 3,
                              "detail": f"两鲸合计24h净卖 {fmt_tok(sold)} = {sold/supply*100:.2f}% 供应（阈值 {pct*100:.1f}%）"})

    # trailing SL from peak
    peak_mc = float(st.get("peak_mc") or cfg.get("seed_peak_mc") or 8_100_000)
    peak_px = float(st.get("peak_price") or cfg.get("seed_peak_price") or 0.0081)
    dd = float(cfg.get("trailing_drawdown") or 0.25)
    if mc is not None and peak_mc > 0 and mc <= peak_mc * (1 - dd):
        fires.append({"id": "trailing_sl", "severity": 3,
                      "detail": f"移动止损：MC {fmt_usd(mc)} 距峰值 {fmt_usd(peak_mc)} 回撤 ≥{dd*100:.0f}%（价 {fmt_usd(price)} / 峰价 {fmt_usd(peak_px)}）"})

    # take-profit reference levels (alert only)
    for lvl in (cfg.get("tp_mc_levels") or [12_000_000, 18_000_000, 20_000_000, 25_000_000]):
        lvl = float(lvl)
        hit = st.get("tp_hit") or {}
        if mc is not None and mc >= lvl and not hit.get(str(int(lvl))):
            fires.append({"id": f"tp_{int(lvl)}", "severity": 1,
                          "detail": f"止盈参考位：MC {fmt_usd(mc)} ≥ {fmt_usd(lvl)}（仅提醒，不建议自动卖）"})

    # earnings window 30m drop
    ew = cfg.get("earnings_window") or {}
    if ew.get("enabled", True):
        start_s = ew.get("start_bj") or "2026-10-28 04:30"
        end_s = ew.get("end_bj") or "2026-10-28 06:30"
        try:
            start = datetime.strptime(start_s, "%Y-%m-%d %H:%M").replace(tzinfo=BJ_TZ)
            end = datetime.strptime(end_s, "%Y-%m-%d %H:%M").replace(tzinfo=BJ_TZ)
            cur = _bj_dt(now)
            if start <= cur <= end and price is not None:
                drop_pct = float(ew.get("drop_pct_30m") or 0.20)
                # find price ~30m ago from history
                ph = st.get("price_history") or []
                target = now - 30 * 60
                old_p = None
                best = None
                for h in ph:
                    t = float(h.get("ts") or 0)
                    if t <= target and (best is None or t > best):
                        best = t
                        old_p = _f(h.get("price"))
                if old_p and old_p > 0 and (old_p - price) / old_p >= drop_pct:
                    fires.append({"id": "earnings_drop", "severity": 3,
                                  "detail": f"财报窗口30分钟跌幅 {(old_p-price)/old_p*100:.1f}%（{fmt_usd(old_p)}→{fmt_usd(price)}，阈值 {drop_pct*100:.0f}%）"})
        except Exception as e:
            log.warning("meme_watch: earnings window parse: %s", e)
        # news half: skipped (needs AI / no free reliable source wired)
    return fires


def apply_cooldown(fires: List[dict], st: dict, cfg: dict, now: Optional[float] = None) -> List[dict]:
    now = now or time.time()
    cd_m = float(cfg.get("cooldown_minutes") or 30)
    last = st.get("last_alert") or {}  # id -> {ts, severity}
    out = []
    for f in fires:
        prev = last.get(f["id"]) or {}
        pts = float(prev.get("ts") or 0)
        psev = int(prev.get("severity") or 0)
        if pts and now - pts < cd_m * 60 and int(f.get("severity") or 0) <= psev:
            continue  # same or weaker within cooldown
        out.append(f)
    return out


def update_peaks_and_history(st: dict, snap: dict, cfg: dict, now: Optional[float] = None) -> None:
    now = now or time.time()
    mc, price = snap.get("mc"), snap.get("price")
    st.setdefault("peak_mc", float(cfg.get("seed_peak_mc") or 8_100_000))
    st.setdefault("peak_price", float(cfg.get("seed_peak_price") or 0.0081))
    if mc is not None and mc > float(st["peak_mc"]):
        st["peak_mc"] = mc
    if price is not None and price > float(st["peak_price"]):
        st["peak_price"] = price
    # price history (keep 6h)
    ph = st.setdefault("price_history", [])
    ph.append({"ts": now, "price": price, "mc": mc})
    cut = now - 6 * 3600
    st["price_history"] = [h for h in ph if float(h.get("ts") or 0) >= cut][-80:]
    # whale history
    bal = snap.get("whales") or {}
    wh = st.setdefault("whale_history", [])
    wh.append({"ts": now, "balances": {k: v for k, v in bal.items() if v is not None}})
    cut24 = now - 86400
    st["whale_history"] = [h for h in wh if float(h.get("ts") or 0) >= cut24][-300:]
    st["whale_balances"] = {k: v for k, v in bal.items()}
    # tp hits
    hit = st.setdefault("tp_hit", {})
    for lvl in (cfg.get("tp_mc_levels") or []):
        if mc is not None and mc >= float(lvl):
            hit[str(int(float(lvl)))] = True
    if snap.get("goplus"):
        if not st.get("seeded_goplus"):
            st["seeded_goplus"] = True  # first successful goplus = baseline, no flip alert
        st["last_goplus"] = {
            "transfer_pausable": snap["goplus"].get("transfer_pausable"),
            "flags": list(snap["goplus"].get("flags") or []),
        }


def build_alert_payload(snap: dict, fires: List[dict], st: dict, cfg: dict, now: Optional[float] = None) -> dict:
    now = now or time.time()
    whales = snap.get("whales") or {}
    prev = st.get("whale_balances") or {}
    deltas = {}
    for a, v in whales.items():
        if v is None:
            continue
        p = prev.get(a)
        deltas[a] = None if p is None else float(v) - float(p)
    tape = (
        f"买1h {fmt_usd(snap.get('vol_buys_1h'))}/{snap.get('tx_buys_1h')}笔 · "
        f"卖1h {fmt_usd(snap.get('vol_sells_1h'))}/{snap.get('tx_sells_1h')}笔 · "
        f"USDG池 {fmt_usd(snap.get('usdg_liq'))} · WETH池 {fmt_usd(snap.get('weth_liq'))}"
    )
    return {
        "type": "meme_watch_alert",
        "track": "MEME盯盘",
        "ts": now,
        "bj": _bj(now),
        "ca": cfg.get("ca") or MEME_CA,
        "chain": "robinhood",
        "chain_id": 4663,
        "price": snap.get("price"),
        "mc": snap.get("mc"),
        "amc_liq": snap.get("amc_liq"),
        "amc_pair": snap.get("amc_pair"),
        "holders": snap.get("holders"),
        "peak_mc": st.get("peak_mc"),
        "peak_price": st.get("peak_price"),
        "triggers": fires,
        "trigger_ids": [f["id"] for f in fires],
        "whale_balances": whales,
        "whale_deltas": deltas,
        "goplus": {
            "transfer_pausable": (snap.get("goplus") or {}).get("transfer_pausable"),
            "flags": (snap.get("goplus") or {}).get("flags"),
            "note": "transfer_pausable=1 表示具备暂停能力，非当前已暂停",
        },
        "tape": tape,
        "position": cfg.get("position") or {},
        "links": {
            "dex": snap.get("price_pair_url"),
            "amc_pool": snap.get("amc_pair_url"),
        },
        "forward_to": {
            "agent_id": "668B6B06-2BAA-4E9B-B900-45464152C283",
            "name": "memeboss",
            "priority": True,
        },
    }


def format_tg(payload: dict) -> str:
    fires = payload.get("triggers") or []
    lines = [
        f"【MEME盯盘】{payload.get('bj')}（北京）",
        f"价 {fmt_usd(payload.get('price'))} · MC {fmt_usd(payload.get('mc'))} · AMC池Liq {fmt_usd(payload.get('amc_liq'))}",
        "触发：" + "；".join(f.get("detail") or f.get("id") for f in fires),
    ]
    deltas = payload.get("whale_deltas") or {}
    if deltas:
        parts = []
        for a, d in deltas.items():
            bal = (payload.get("whale_balances") or {}).get(a)
            parts.append(f"{a[:6]}… Δ{fmt_tok(d) if d is not None else '?'}（持仓 {fmt_tok(bal)}）")
        lines.append("鲸鱼：" + " | ".join(parts))
    if payload.get("tape"):
        lines.append(str(payload["tape"]))
    gp = payload.get("goplus") or {}
    lines.append(f"GoPlus pausable={gp.get('transfer_pausable')} flags={gp.get('flags') or '-'}")
    return "\n".join(lines)


def write_outbox(payload: dict, outbox_dir: Path = OUTBOX_DIR) -> Path:
    outbox_dir.mkdir(parents=True, exist_ok=True)
    ts = int(payload.get("ts") or time.time())
    path = outbox_dir / f"meme_watch_alert_{ts}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    # also append to a live pointer
    latest = outbox_dir / "meme_watch_latest.json"
    latest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def post_webhook(http, cfg: dict, payload: dict) -> bool:
    """Optional forward: POST outbox JSON to meme_watch.webhook_url. Never raises to caller path.
    Short timeout, 1 retry. Returns True on success.
    """
    url = str(cfg.get("webhook_url") or "").strip()
    if not url:
        return False
    secret = str(cfg.get("webhook_secret") or "").strip()
    headers = {}
    if secret:
        # 支持完整 Authorization 头值，或裸 secret → Bearer
        if secret.lower().startswith("bearer ") or secret.lower().startswith("basic "):
            headers["Authorization"] = secret
        else:
            headers["Authorization"] = f"Bearer {secret}"
    timeout = float(cfg.get("webhook_timeout_s") or 8.0)
    last_err = ""
    for attempt in (1, 2):
        try:
            # use Http.post_json → callmeter；extra_headers if x_heat style, else headers=
            try:
                resp = http.post_json(url, payload, timeout=timeout, extra_headers=headers or None)
            except TypeError:
                resp = http.post_json(url, payload, headers=headers or None, timeout=timeout)
            if resp is not None:
                if attempt > 1:
                    log.info("meme_watch: webhook ok on attempt %d", attempt)
                else:
                    log.info("meme_watch: webhook posted")
                return True
            last_err = "empty/non-2xx"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        if attempt < 2:
            time.sleep(1.5)
    log.warning("meme_watch: webhook FAILED after 2 attempts (%s) — TG/outbox 不受影响", last_err)
    return False


def run_once(http, root_cfg: dict, *, dry: bool = False,
             send_tg=None, token: str = "", chat_id: int = 0) -> dict:
    """One watch cycle. Returns stats dict."""
    cfg = _cfg(root_cfg)
    stats = {"enabled": bool(cfg.get("enabled", True)), "alerted": False, "triggers": [], "skipped": False}
    if not cfg.get("enabled", True):
        log.info("meme_watch: disabled")
        stats["skipped"] = True
        return stats

    ca = cfg.get("ca") or MEME_CA
    rpc = cfg.get("rpc") or RH_RPC_DEFAULT
    whales = [a for a in (cfg.get("whale_addresses") or []) if a]
    now = time.time()
    st = _load_state()

    snap: Dict[str, Any] = {}
    try:
        snap = fetch_dex_snapshot(http, ca)
    except Exception as e:
        log.warning("meme_watch: dex fetch failed: %s", e)
        snap = {}

    try:
        gp = fetch_goplus(http, ca, int(cfg.get("goplus_chain_id") or 4663))
        snap["goplus"] = gp
        if gp.get("holder_count") is not None:
            snap["holders"] = int(gp["holder_count"])
        if gp.get("total_supply") is not None:
            snap["total_supply"] = gp["total_supply"]
    except Exception as e:
        log.warning("meme_watch: goplus failed: %s", e)
        snap["goplus"] = {"ok": False}

    if snap.get("holders") is None:
        try:
            h = fetch_gt_holders(http, ca)
            if h is not None:
                snap["holders"] = h
        except Exception as e:
            log.warning("meme_watch: gt holders failed: %s", e)

    bal_map: Dict[str, Optional[float]] = {}
    for w in whales:
        try:
            bal_map[w.lower()] = rpc_balance_of(http, rpc, ca, w, int(cfg.get("decimals") or 18))
        except Exception as e:
            log.warning("meme_watch: balance %s failed: %s", w[:8], e)
            bal_map[w.lower()] = None
    snap["whales"] = bal_map

    # evaluate against PREVIOUS whale balances / peaks before updating history
    fires = evaluate_triggers(snap, st, cfg, now=now)
    fires = apply_cooldown(fires, st, cfg, now=now)

    # quiet log every round
    log.info(
        "meme_watch: quiet price=%s mc=%s amc_liq=%s holders=%s whales=%s peak_mc=%s triggers_raw=%d",
        fmt_usd(snap.get("price")), fmt_usd(snap.get("mc")), fmt_usd(snap.get("amc_liq")),
        snap.get("holders"), {k[:6]: (fmt_tok(v) if v is not None else None) for k, v in bal_map.items()},
        fmt_usd(st.get("peak_mc") or cfg.get("seed_peak_mc")),
        len(fires),
    )

    if fires:
        payload = build_alert_payload(snap, fires, st, cfg, now=now)
        stats["alerted"] = True
        stats["triggers"] = [f["id"] for f in fires]
        path = write_outbox(payload)
        log.warning(
            "ALERT 【MEME盯盘】 triggers=%s price=%s mc=%s amc_liq=%s outbox=%s",
            stats["triggers"], fmt_usd(payload.get("price")), fmt_usd(payload.get("mc")),
            fmt_usd(payload.get("amc_liq")), path.name,
        )
        # mark cooldown
        la = st.setdefault("last_alert", {})
        for f in fires:
            la[f["id"]] = {"ts": now, "severity": int(f.get("severity") or 0)}
        if not dry:
            text = format_tg(payload)
            if send_tg and token and chat_id:
                try:
                    ok = send_tg(http, token, chat_id, text)
                    stats["tg_ok"] = bool(ok)
                    log.info("meme_watch: TG sent ok=%s", ok)
                except Exception as e:
                    log.warning("meme_watch: TG failed: %s", e)
                    stats["tg_ok"] = False
            else:
                stats["tg_ok"] = False
            # optional webhook（失败不影响 TG/outbox）
            try:
                stats["webhook_ok"] = post_webhook(http, cfg, payload)
            except Exception as e:
                log.warning("meme_watch: webhook unexpected error: %s", e)
                stats["webhook_ok"] = False
        stats["outbox"] = str(path)
        stats["payload"] = payload

    # update state AFTER alert so deltas use previous balances
    update_peaks_and_history(st, snap, cfg, now=now)
    st["last_snap"] = {
        "ts": now, "bj": _bj(now), "price": snap.get("price"), "mc": snap.get("mc"),
        "amc_liq": snap.get("amc_liq"), "holders": snap.get("holders"),
        "vol_1h": snap.get("vol_1h"), "tx_buys_1h": snap.get("tx_buys_1h"),
        "tx_sells_1h": snap.get("tx_sells_1h"),
    }
    st["last_bj"] = _bj(now)
    if not dry or True:  # always persist so peaks/history advance even in dry
        _save_state(st)
    stats["price"] = snap.get("price")
    stats["mc"] = snap.get("mc")
    return stats
