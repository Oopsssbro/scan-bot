"""72h evolution helpers (2026-11-01 Kyxos 全部批准).

Zero Grok / no paid APIs. Pure helpers + small stateful queues so scanner /
rh_scan / x_heat can share: symbol normalize, near-miss log, GoPlus defer queue,
RH RPC self-check, X-heat CA author gate.
"""
from __future__ import annotations

import json
import logging
import random
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
STATE_DIR = BASE_DIR / "state"
GOPLUS_PENDING = STATE_DIR / "goplus_pending.json"
NEAR_MISS_LOG = STATE_DIR / "near_miss.jsonl"
log = logging.getLogger("evolve72h")

# Dangerous / privilege selectors commonly abused on EVM meme tokens (4-byte).
# Used only when GoPlus has not indexed the token — bytecode presence alone is a soft
# signal; combined with owner-not-renounced → fail. If owner is renounced and Sourcify
# has verified source without these mutators, we can pass.
DANGEROUS_SELECTORS = {
    "40c10f19",  # mint(address,uint256)
    "a0712d68",  # mint(uint256)
    "f9f92be4",  # blacklist
    "0ecb93c0",  # addBlackList
    "e4997dc5",  # removeBlackList
    "8f32d59b",  # isOwner-like patterns often co-located — skipped
    "7d1db4a5",  # setFee / variants
    "8a8c523c",  # enableTrading-ish
    "5c975abb",  # paused()
    "8456cb59",  # pause()
    "3f4ba83a",  # unpause()
    "c45a0155",  # factory()
}
OWNER_SEL = "8da5cb5b"  # owner()
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

RH_RPC_DEFAULT = "https://rpc.mainnet.chain.robinhood.com"
SOURCIFY_CHECK = "https://sourcify.dev/server/check-by-addresses"


# --------------------------------------------------------------------------- symbol
_SYM_RE = re.compile(r"[^A-Z0-9]")


def norm_sym(sym: Any) -> str:
    """Lowercase-equivalent normalize: upper, strip $ / spaces / punctuation.

    So ``GTA VI``, ``GTA-VI``, ``gtavi`` all collide as ``GTAVI``.
    """
    s = str(sym or "").strip().lstrip("$").upper()
    return _SYM_RE.sub("", s)


# --------------------------------------------------------------------------- near-miss
def near_miss_enabled(cfg: dict) -> bool:
    nm = (cfg or {}).get("near_miss") or {}
    return bool(nm.get("enabled", True))


def record_near_miss(
    *,
    track: str,
    symbol: Any,
    mint: str,
    gate: str,
    value: Any,
    threshold: Any,
    detail: str = "",
    cfg: Optional[dict] = None,
    path: Optional[Path] = None,
) -> None:
    """Shadow log: candidate failed a gate — how close. Never pushes."""
    if cfg is not None and not near_miss_enabled(cfg):
        return
    try:
        p = path or NEAR_MISS_LOG
        p.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "ts": time.time(),
            "track": track,
            "symbol": str(symbol or ""),
            "mint": mint,
            "gate": gate,
            "value": value,
            "threshold": threshold,
            "detail": detail[:200],
        }
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as e:
        log.debug("near_miss write failed: %s", e)


def maybe_near_miss_numeric(
    *,
    track: str,
    symbol: Any,
    mint: str,
    gate: str,
    value: Optional[float],
    threshold: Optional[float],
    mode: str = "below",  # below = need value>=thr; above = need value<=thr
    slack: float = 0.15,
    cfg: Optional[dict] = None,
) -> None:
    """If value misses threshold by ≤ slack (relative), log as 差一点."""
    if value is None or threshold is None:
        return
    try:
        v, thr = float(value), float(threshold)
    except Exception:
        return
    if thr == 0:
        return
    if mode == "below":
        # failed because v < thr; near if v >= thr*(1-slack)
        if v >= thr:
            return
        if v >= thr * (1.0 - slack):
            record_near_miss(
                track=track, symbol=symbol, mint=mint, gate=gate,
                value=v, threshold=thr,
                detail=f"{v:.4g} < {thr:.4g} (within {slack:.0%})",
                cfg=cfg,
            )
    else:
        if v <= thr:
            return
        if v <= thr * (1.0 + slack):
            record_near_miss(
                track=track, symbol=symbol, mint=mint, gate=gate,
                value=v, threshold=thr,
                detail=f"{v:.4g} > {thr:.4g} (within {slack:.0%})",
                cfg=cfg,
            )


# --------------------------------------------------------------------------- GoPlus pending queue
def _gp_cfg(cfg: dict) -> dict:
    rh = (cfg or {}).get("rh") or {}
    return rh.get("goplus_defer") or (cfg or {}).get("goplus_defer") or {}


def load_goplus_pending(path: Optional[Path] = None) -> dict:
    p = path or GOPLUS_PENDING
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_goplus_pending(st: dict, path: Optional[Path] = None) -> None:
    p = path or GOPLUS_PENDING
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def goplus_defer_should_wait(ca: str, cfg: dict, now: Optional[float] = None,
                             st: Optional[dict] = None) -> Tuple[bool, dict]:
    """Return (still_waiting, entry).

    First miss → enqueue, wait. After interval, caller should recheck GoPlus.
    After max_tries still missing → still_waiting=False and entry['exhausted']=True
    so caller can run RPC fallback.
    """
    now = time.time() if now is None else now
    g = _gp_cfg(cfg)
    if not g.get("enabled", True):
        return False, {"exhausted": True, "tries": 0}
    interval = float(g.get("recheck_minutes") or 12) * 60.0
    max_tries = int(g.get("max_tries") or 3)
    own = st is not None
    st = st if own else load_goplus_pending()
    key = (ca or "").lower()
    ent = dict(st.get(key) or {})
    if not ent:
        ent = {"first_ts": now, "last_ts": now, "tries": 1, "exhausted": False}
        st[key] = ent
        if not own:
            save_goplus_pending(st)
        return True, ent
    # already exhausted → don't wait
    if ent.get("exhausted"):
        return False, ent
    # not enough time since last try → keep waiting
    if now - float(ent.get("last_ts") or 0) < interval:
        return True, ent
    # time for another recheck attempt — caller will bump tries after fetch
    if int(ent.get("tries") or 0) >= max_tries:
        ent["exhausted"] = True
        st[key] = ent
        if not own:
            save_goplus_pending(st)
        return False, ent
    return False, ent  # ready for recheck (not waiting)


def goplus_defer_mark_try(ca: str, ok: bool, cfg: dict, st: Optional[dict] = None) -> dict:
    """After a GoPlus recheck: if ok, drop from queue; else bump tries / maybe exhaust."""
    g = _gp_cfg(cfg)
    max_tries = int(g.get("max_tries") or 3)
    own = st is not None
    st = st if own else load_goplus_pending()
    key = (ca or "").lower()
    if ok:
        st.pop(key, None)
        if not own:
            save_goplus_pending(st)
        return {}
    ent = dict(st.get(key) or {"first_ts": time.time(), "tries": 0})
    ent["last_ts"] = time.time()
    ent["tries"] = int(ent.get("tries") or 0) + 1
    if ent["tries"] >= max_tries:
        ent["exhausted"] = True
    st[key] = ent
    if not own:
        save_goplus_pending(st)
    return ent


def goplus_defer_clear(ca: str, st: Optional[dict] = None) -> None:
    own = st is not None
    st = st if own else load_goplus_pending()
    st.pop((ca or "").lower(), None)
    if not own:
        save_goplus_pending(st)


# --------------------------------------------------------------------------- RH RPC self-check
def _rpc(http, rpc: str, method: str, params: list) -> Any:
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    data = http.post_json(rpc, payload)
    if not isinstance(data, dict):
        return None
    if data.get("error"):
        return None
    return data.get("result")


def _pad_addr(addr: str) -> str:
    a = (addr or "").lower().replace("0x", "")
    return a.rjust(64, "0")


def rh_owner_renounced(http, ca: str, rpc: str) -> Optional[bool]:
    """True if owner() returns 0x0; False if non-zero; None if call failed / no owner()."""
    data = "0x" + OWNER_SEL
    res = _rpc(http, rpc, "eth_call", [{"to": ca, "data": data}, "latest"])
    if not isinstance(res, str) or not res.startswith("0x"):
        return None
    try:
        val = int(res, 16)
    except Exception:
        return None
    # empty / revert-like short result → unknown
    if len(res) < 66 and val == 0:
        # could be renounced OR no owner() — treat zero as renounced when 32-byte
        return True if len(res) >= 66 else None
    return val == 0


def rh_bytecode_hex(http, ca: str, rpc: str) -> Optional[str]:
    res = _rpc(http, rpc, "eth_getCode", [ca, "latest"])
    if not isinstance(res, str) or not res.startswith("0x"):
        return None
    return res[2:].lower()


def rh_dangerous_selectors(code_hex: str) -> List[str]:
    hits = []
    for sel in DANGEROUS_SELECTORS:
        if sel in (code_hex or ""):
            hits.append(sel)
    return hits


def rh_sourcify_verified(http, ca: str, chain_id: int = 4663) -> Optional[bool]:
    """True if Sourcify knows the address; False if 404-ish; None on transport fail."""
    try:
        url = f"{SOURCIFY_CHECK}?addresses={ca}&chainIds={chain_id}"
        data = http.get(url)
    except Exception:
        return None
    if data is None:
        return None
    if isinstance(data, list):
        for row in data:
            if isinstance(row, dict) and str(row.get("address") or "").lower() == ca.lower():
                st = str(row.get("status") or "").lower()
                if st in ("perfect", "partial"):
                    return True
                if st in ("false", "not found", "nonmatching"):
                    return False
        return False
    return None


def rh_top_holders_from_transfers(
    http, ca: str, rpc: str, *, max_blocks: int = 5000, top_n: int = 20
) -> Optional[List[dict]]:
    """Best-effort top holders from recent Transfer logs.

    Returns None if logs unobtainable (ALWAYS block per policy). Returns list of
    {address, amount} (raw uint) sorted desc when OK — amount may be incomplete
    (windowed), but presence of ≥1 distinct non-zero recipients is enough to
    prove we could read holders; caller still requires non-empty.
    """
    latest = _rpc(http, rpc, "eth_blockNumber", [])
    if not isinstance(latest, str):
        return None
    try:
        latest_n = int(latest, 16)
    except Exception:
        return None
    frm = max(0, latest_n - max_blocks)
    logs = _rpc(
        http, rpc, "eth_getLogs",
        [{
            "address": ca,
            "fromBlock": hex(frm),
            "toBlock": "latest",
            "topics": [TRANSFER_TOPIC],
        }],
    )
    if not isinstance(logs, list):
        return None
    bal: Dict[str, int] = {}
    for lg in logs:
        if not isinstance(lg, dict):
            continue
        topics = lg.get("topics") or []
        if len(topics) < 3:
            continue
        try:
            to_addr = "0x" + topics[2][-40:]
            amt = int(lg.get("data") or "0x0", 16)
        except Exception:
            continue
        if to_addr == "0x" + "0" * 40:
            continue
        bal[to_addr.lower()] = bal.get(to_addr.lower(), 0) + amt
        # subtract from sender if present
        try:
            fr = "0x" + topics[1][-40:]
            if fr != "0x" + "0" * 40:
                bal[fr.lower()] = bal.get(fr.lower(), 0) - amt
        except Exception:
            pass
    ranked = sorted(
        ({"address": a, "amount": v} for a, v in bal.items() if v > 0),
        key=lambda x: -x["amount"],
    )
    return ranked[:top_n]


def rh_rpc_self_check(http, ca: str, cfg: dict) -> Tuple[bool, str, dict]:
    """GoPlus-missing fallback for RH.

    Pass ONLY if every obtainable check passes:
      - owner renounced (owner()==0)
      - either Sourcify verified OR bytecode has no dangerous mint/blacklist/fee selectors
      - top holders from Transfer logs obtainable and non-empty
    Missing holder data ALWAYS blocks. Any unobtainable required check → block.
    """
    rh = (cfg or {}).get("rh") or {}
    g = rh.get("rpc_self_check") or {}
    if not g.get("enabled", True):
        return False, "RPC自检未启用", {}
    rpc = str(g.get("rpc") or rh.get("rpc") or RH_RPC_DEFAULT)
    chain_id = int(rh.get("goplus_chain_id") or rh.get("chain_id") or 4663)
    detail: Dict[str, Any] = {"rpc": rpc}

    owner_ok = rh_owner_renounced(http, ca, rpc)
    detail["owner_renounced"] = owner_ok
    if owner_ok is None:
        return False, "RPC自检失败:owner不可得", detail
    if owner_ok is False:
        return False, "RPC自检失败:owner未放弃", detail

    code = rh_bytecode_hex(http, ca, rpc)
    detail["has_code"] = bool(code)
    if not code:
        return False, "RPC自检失败:无bytecode", detail

    sourcify = rh_sourcify_verified(http, ca, chain_id)
    detail["sourcify"] = sourcify
    danger = rh_dangerous_selectors(code)
    detail["dangerous_selectors"] = danger
    if sourcify is True:
        bytecode_ok = True
    elif danger:
        bytecode_ok = False
    else:
        # no sourcify + no known dangerous selectors → accept
        bytecode_ok = True
    if not bytecode_ok:
        return False, f"RPC自检失败:危险选择器{','.join(danger[:4])}", detail

    holders = rh_top_holders_from_transfers(
        http, ca, rpc,
        max_blocks=int(g.get("holder_lookback_blocks") or 8000),
        top_n=int(g.get("top_holders") or 20),
    )
    detail["holders_n"] = None if holders is None else len(holders)
    if holders is None:
        return False, "RPC自检失败:持仓不可得", detail
    if len(holders) < int(g.get("min_holders") or 3):
        return False, f"RPC自检失败:持仓样本{len(holders)}", detail

    return True, "GoPlus未收录·RPC自检通过", detail


# --------------------------------------------------------------------------- Solana RugCheck fallback note
def rugcheck_fallback_ok(rc: Optional[dict], cfg: dict) -> Tuple[bool, str]:
    """After wait, Solana path: RugCheck must show mint/freeze renounced, LP≥90% locked, insiders 0.

    ``rc`` is the dict from scanner.rugcheck_report (or None). Missing → fail.
    """
    g = ((cfg or {}).get("rugcheck_fallback") or {})
    if not g.get("enabled", True):
        return False, "RugCheck兜底未启用"
    if not isinstance(rc, dict):
        return False, "RugCheck缺失"
    if rc.get("mintAuthority") is not None:
        return False, "mint未放弃"
    if rc.get("freezeAuthority") is not None:
        return False, "freeze未放弃"
    lp_min = float(g.get("lp_locked_min") or 90)
    lp = rc.get("lp_locked_pct")
    if lp is None:
        return False, "LP锁仓不可得"
    if float(lp) < lp_min:
        return False, f"LP锁仓{lp}<{lp_min}"
    ins = rc.get("raw", {}).get("graphInsidersDetected") if isinstance(rc.get("raw"), dict) else None
    if ins is None:
        # try top-level
        ins = rc.get("graphInsidersDetected")
    if ins is None:
        return False, "insiders不可得"
    if int(ins) > int(g.get("insiders_max") or 0):
        return False, f"insiders{ins}"
    return True, "RugCheck兜底通过"


# --------------------------------------------------------------------------- X-heat CA author gate
def _parse_ts(v: Any) -> Optional[float]:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s:
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def ca_mention_authors(
    signals: List[dict],
    mint: str,
    *,
    window_h: float = 2.0,
    now: Optional[float] = None,
    symbol: Optional[str] = None,
    kol_window_h: Optional[float] = None,
) -> List[dict]:
    """Distinct authors (by handle) who mentioned ``mint`` in window. One row per handle.

    2026-11-07：KOL inbox 帖几乎只带 ``$TICKER`` cashtag、很少贴 CA。可选 ``symbol``
    时，对 ``source in ("kol_inbox","inbox")`` 的信号，若 cashtags（去 $、大小写不敏感）
    含该 symbol，且 ``sg.mint`` 为空/None 或与目标 mint 相等，也计作者。
    dex_boost/keyword 等不靠 symbol 蒙混；若 ``cas`` 已有其它 mint 则不因 cashtag 计入。

    2026-11-11：KOL 起源帖（``source in ("kol_inbox","inbox")``，来自 KOL 灌 inbox）
    在传入 ``kol_window_h``（默认由 inbox_max_age_hours=18 提供）时，即使超过
    ``window_h``（2h）仍计作者，但不超过该留存窗口。非 KOL 来源仍只用 ``window_h``。
    """
    now = time.time() if now is None else now
    mint_l = (mint or "").lower()
    if not mint_l:
        return []
    sym_u = (str(symbol).upper().lstrip("$").strip() if symbol else "")
    by: Dict[str, dict] = {}
    for sg in signals or []:
        ts = sg.get("ts")
        if ts is not None:
            src = (sg.get("source") or "").strip()
            cap_h = window_h
            if src in ("kol_inbox", "inbox") and kol_window_h is not None:
                cap_h = float(kol_window_h)
            if now - float(ts) > cap_h * 3600:
                continue
        cas = [str(x).lower() for x in (sg.get("cas") or []) if x]
        # also scan text/mint field
        sg_mint = sg.get("mint")
        if sg_mint:
            cas.append(str(sg_mint).lower())
        matched = mint_l in cas
        if not matched and sym_u:
            src = (sg.get("source") or "").strip()
            if src in ("kol_inbox", "inbox"):
                # cas 已有其它 mint → 不因 cashtag 错配计入
                other_cas = [c for c in cas if c and c != mint_l]
                if other_cas:
                    matched = False
                else:
                    sg_mint_l = str(sg_mint).lower() if sg_mint else ""
                    mint_ok = (not sg_mint_l) or (sg_mint_l == mint_l)
                    if mint_ok:
                        tags = {
                            str(t).upper().lstrip("$").strip()
                            for t in (sg.get("cashtags") or [])
                            if t
                        }
                        if sym_u in tags:
                            matched = True
        if not matched:
            continue
        for h in sg.get("handles") or []:
            if not h:
                continue
            key = str(h).lower().lstrip("@")
            prev = by.get(key)
            age = sg.get("author_created_at") or sg.get("account_created_at") or sg.get("user_created_at")
            row = {
                "handle": key,
                "ts": float(ts) if ts is not None else None,
                "author_created_at": age,
            }
            if prev is None or (row["ts"] or 0) >= (prev.get("ts") or 0):
                by[key] = row
    return list(by.values())


def author_age_days(author_created_at: Any, now: Optional[float] = None) -> Optional[float]:
    ts = _parse_ts(author_created_at)
    if ts is None:
        return None
    now = time.time() if now is None else now
    return max(0.0, (now - ts) / 86400.0)


def xheat_author_gate(
    mint: str,
    signals: List[dict],
    cfg: dict,
    *,
    now: Optional[float] = None,
    source: Optional[str] = None,
    symbol: Optional[str] = None,
    has_keyword_inbox_input: Optional[bool] = None,
) -> Tuple[bool, str, dict]:
    """Require ≥min_authors distinct CA mentions in window, and ≥min_aged after dropping <min_age_days.

    2026-11-04 72h：``author_gate.per_source.<source>`` 可覆盖阈值（如 kol_inbox）；
    未配置的来源（dex_boost/dex_profile/keyword/inbox）沿用顶层阈值。
    2026-11-16 72h：kol_inbox 3/5；顶层 keyword/dex 作者数 15→8（成熟作者门槛仍 10）。
    Dex-only keyword 且作者为 0、且确认无 keyword inbox 输入时，记 ``keyword_no_input``
    （跳过，不当 author_gate VETO）。``has_keyword_inbox_input is None`` 时保持旧否决口径。

    2026-11-11：KOL 起源帖按 ``inbox_max_age_hours``（默认 18h）计作者，作者门槛不变。

    Accounts with unknown age are kept (count toward aged) so missing metadata doesn't
    over-block; young accounts with known age are removed.
    """
    xh = (cfg or {}).get("x_heat") or {}
    g = xh.get("author_gate") or {}
    if not g.get("enabled", True):
        return True, "author_gate off", {}
    ov = ((g.get("per_source") or {}).get(source or "") or {}) if source else {}
    if ov:
        g = {**g, **ov}
    now = time.time() if now is None else now
    window_h = float(g.get("window_h") or 2)
    min_authors = int(g.get("min_authors") or 8)
    min_aged = int(g.get("min_aged_authors") or 10)
    min_age_days = float(g.get("min_account_age_days") or 30)
    # KOL 起源帖窗口跟 inbox 留存走；不改作者门槛，也不放宽非 KOL 来源的 2h
    kol_window_h = float(xh.get("inbox_max_age_hours") or 18)
    if g.get("kol_window_h") is not None:
        kol_window_h = float(g["kol_window_h"])
    authors = ca_mention_authors(
        signals, mint, window_h=window_h, now=now, symbol=symbol,
        kol_window_h=kol_window_h,
    )
    aged = []
    young = 0
    for a in authors:
        d = author_age_days(a.get("author_created_at"), now=now)
        if d is not None and d < min_age_days:
            young += 1
            continue
        aged.append(a)
    info = {
        "authors": len(authors),
        "aged": len(aged),
        "young": young,
        "window_h": window_h,
        "kol_window_h": kol_window_h,
        "source": source,
    }
    if (
        (source or "") == "keyword"
        and has_keyword_inbox_input is False
        and len(authors) == 0
    ):
        info["no_input"] = True
        return False, "keyword_no_input", info
    if len(authors) < min_authors:
        return False, f"CA作者{len(authors)}<{min_authors}(/ {window_h:g}h, KOL起源{kol_window_h:g}h)", info
    if len(aged) < min_aged:
        return False, f"CA成熟作者{len(aged)}<{min_aged}(剔除<{min_age_days:g}d账号{young})", info
    return True, f"CA作者{len(authors)}/成熟{len(aged)}", info


# --------------------------------------------------------------------------- GT retry helper
def gt_retry_sleeps(cfg: dict) -> List[float]:
    """Backoff 2/4/8s + jitter, max 3 retries (from quota.rate_limits.geckoterminal)."""
    rl = ((cfg or {}).get("quota") or {}).get("rate_limits") or {}
    gt = rl.get("geckoterminal") or {}
    base = list(gt.get("retry_backoff_s") or [2, 4, 8])
    jitter = float(gt.get("retry_jitter_s") or 0.5)
    out = []
    for b in base[: int(gt.get("max_retries") or 3)]:
        out.append(float(b) + random.uniform(0, jitter))
    return out


# --------------------------------------------------------------------------- aggressive short-window confirm (2026-11-13; tightened 2026-11-16)
# Only the aggressive track, and only when pool age < confirm_under_hours (default 2h).
# 2026-11-16 (Susie): confirmation must satisfy BOTH (a) holders still growing vs last
# obs (first sighting does not qualify) AND (b) 5m buy pressure >= sell pressure.
# Second volume burst is recorded in info but is no longer a standalone pass.
# age_hours_min stays 0.5; window stays 2h (not 4h).

def _aggressive_confirm_cfg(cfg: dict) -> dict:
    a = (cfg or {}).get("aggressive") or {}
    return {
        "under_hours": float(a.get("confirm_under_hours", 2)),
        "vol_burst_mult": float(a.get("confirm_vol_burst_mult", 1.5)),
        "keep_hours": float(a.get("confirm_keep_hours", 6)),
        "state_file": a.get("confirm_state_file") or "state/aggressive_confirm.json",
    }


def _aggressive_confirm_path(cfg: Optional[dict] = None, path: Optional[Path] = None) -> Path:
    if path is not None:
        return Path(path)
    rel = _aggressive_confirm_cfg(cfg or {}).get("state_file") or "state/aggressive_confirm.json"
    p = Path(str(rel))
    return p if p.is_absolute() else BASE_DIR / p


def load_aggressive_confirm(cfg: Optional[dict] = None, path: Optional[Path] = None) -> dict:
    p = _aggressive_confirm_path(cfg, path)
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
        return st if isinstance(st, dict) else {}
    except Exception:
        return {}


def save_aggressive_confirm(st: dict, cfg: Optional[dict] = None, path: Optional[Path] = None) -> None:
    p = _aggressive_confirm_path(cfg, path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def _confirm_obs_from_row(row: dict, now: float) -> dict:
    def _num(key: str) -> Optional[float]:
        v = row.get(key)
        if v is None:
            return None
        try:
            return float(v)
        except Exception:
            return None

    holders = row.get("holders")
    try:
        holders = int(holders) if holders is not None else None
    except Exception:
        holders = None
    return {
        "ts": now,
        "holders": holders,
        "vol_1h": _num("vol_1h"),
        "vol_5m": _num("vol_5m"),
        "buys_5m": _num("buys_5m"),
        "sells_5m": _num("sells_5m"),
    }


def prune_aggressive_confirm(st: dict, *, now: Optional[float] = None, keep_hours: float = 6) -> dict:
    now = time.time() if now is None else now
    cut = now - float(keep_hours) * 3600.0
    out: Dict[str, dict] = {}
    for mint, ent in (st or {}).items():
        if not isinstance(ent, dict):
            continue
        obs = [o for o in (ent.get("obs") or []) if isinstance(o, dict) and float(o.get("ts") or 0) >= cut]
        if obs:
            out[mint] = {"obs": obs}
    st.clear()
    st.update(out)
    return st


def record_aggressive_confirm_obs(
    st: dict,
    mint: str,
    row: dict,
    *,
    now: Optional[float] = None,
    keep_hours: float = 6,
) -> dict:
    """Append current short-window observation and prune. Returns the mint entry."""
    now = time.time() if now is None else now
    prune_aggressive_confirm(st, now=now, keep_hours=keep_hours)
    ent = st.setdefault(mint, {"obs": []})
    if not isinstance(ent.get("obs"), list):
        ent["obs"] = []
    ent["obs"].append(_confirm_obs_from_row(row, now))
    return ent


def _vol_burst(cur: Optional[float], base: Optional[float], mult: float) -> bool:
    if cur is None or base is None:
        return False
    try:
        c, b = float(cur), float(base)
    except Exception:
        return False
    return b > 0 and c >= b * float(mult)


def aggressive_confirm_ok(
    row: dict,
    cfg: dict,
    st: dict,
    *,
    now: Optional[float] = None,
) -> Tuple[bool, str, dict]:
    """Short-window confirmation for the aggressive track when age < 2h.

    Returns (ok, reason, info). ``ok=True`` and reason ``confirm_skip_age`` if the
    gate does not apply (age missing or >= confirm_under_hours). When the gate
    applies, the current observation is recorded after the check.

    2026-11-16: pass requires BOTH holder growth vs a prior observation AND
    5m buy >= sell. First sighting never passes (even if buy>=sell already).
    Second volume burst alone does not pass.

    Reason names on block: confirm_pending / no_holder_growth / sell_pressure.
    On pass: holder_growth_buy_pressure.
    """
    now = time.time() if now is None else now
    c = _aggressive_confirm_cfg(cfg)
    under = float(c["under_hours"])
    mult = float(c["vol_burst_mult"])
    keep = float(c["keep_hours"])
    age = row.get("age_h")
    info: Dict[str, Any] = {"under_hours": under, "vol_burst_mult": mult}
    try:
        age_f = float(age) if age is not None else None
    except Exception:
        age_f = None
    info["age_h"] = age_f
    if age_f is None or age_f >= under:
        return True, "confirm_skip_age", info

    prune_aggressive_confirm(st, now=now, keep_hours=keep)
    mint = str(row.get("mint") or "")
    prior = list(((st.get(mint) or {}).get("obs") or [])) if mint else []
    cur = _confirm_obs_from_row(row, now)

    # (a) holders still growing vs last observation — first sighting does not qualify
    prev_h = prior[-1].get("holders") if prior else None
    cur_h = cur.get("holders")
    holder_growth = (
        prev_h is not None and cur_h is not None and int(cur_h) > int(prev_h)
    )
    # (b) short-window buy pressure >= sell pressure (5m; zeros do not count)
    buys5, sells5 = cur.get("buys_5m"), cur.get("sells_5m")
    buy_pressure = (
        buys5 is not None and sells5 is not None
        and float(buys5) > 0
        and float(buys5) >= float(sells5)
    )
    # (c) second volume burst vs first-seen or immediately prior short window
    second_volume = False
    if prior:
        bases = [prior[0], prior[-1]]
        for base in bases:
            if _vol_burst(cur.get("vol_5m"), base.get("vol_5m"), mult) or _vol_burst(
                cur.get("vol_1h"), base.get("vol_1h"), mult
            ):
                second_volume = True
                break

    info.update({
        "n_prior": len(prior),
        "holder_growth": holder_growth,
        "buy_pressure": buy_pressure,
        "second_volume": second_volume,
        "prev_holders": prev_h,
        "holders": cur_h,
        "buys_5m": buys5,
        "sells_5m": sells5,
    })

    if mint:
        record_aggressive_confirm_obs(st, mint, row, now=now, keep_hours=keep)

    if holder_growth and buy_pressure:
        return True, "holder_growth_buy_pressure", info

    if not prior:
        why = "confirm_pending"
    elif not holder_growth:
        # missing prior/current holder counts also fail — growth was not observed
        why = "no_holder_growth"
    else:
        why = "sell_pressure"
    return False, why, info
