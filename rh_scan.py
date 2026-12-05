"""Robinhood Chain (RH) scan track → Telegram 【RH】 alerts.

Free APIs only (DexScreener / GeckoTerminal / GoPlus). Skips Solana-only
checks (RugCheck, Solana RPC authorities, smart_money hardgate). Seen keys
are prefixed ``rh:<ca_lower>`` so 0x addresses never collide with Solana mints.
Does not POST Susie unless ``rh.push_susie`` is true AND webhook is non-empty.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple

import liqsum  # 2026-11-04 全池流动性合计
import same_name  # 2026-11-03 同名他链 CA 标注

log = logging.getLogger("scan-bot")

RH_CHAIN = "robinhood"
SEEN_PREFIX = "rh:"

DS_TOKENS = "https://api.dexscreener.com/latest/dex/tokens/{}"
DS_PROFILES = "https://api.dexscreener.com/token-profiles/latest/v1"
DS_BOOSTS = "https://api.dexscreener.com/token-boosts/top/v1"
DS_BOOSTS_LATEST = "https://api.dexscreener.com/token-boosts/latest/v1"
GT_NEW = "https://api.geckoterminal.com/api/v2/networks/robinhood/new_pools"
GT_TREND = "https://api.geckoterminal.com/api/v2/networks/robinhood/trending_pools"
GOPLUS = "https://api.gopluslabs.io/api/v1/token_security/{chain_id}?contract_addresses={ca}"

# Common RH quote / native wrappers (skip when they appear as the scanned base)
DEFAULT_IGNORE = [
    "0x0bd7d308f8e1639fab988df18a8011f41eacad73",  # WETH
    "0x5fc5360d0400a0fd4f2af552add042d716f1d168",  # USDG
    "0x0000000000000000000000000000000000000000",  # ETH native
]

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def _has_cjk(text: Optional[str]) -> bool:
    return bool(text and _CJK_RE.search(str(text)))


def _is_normal_english_ticker(symbol: Optional[str]) -> bool:
    """ASCII-ish ticker: letters/digits (optional ._-), length 1–16, no CJK."""
    if not symbol:
        return False
    s = str(symbol).strip().lstrip("$")
    if not s or _has_cjk(s):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,15}", s))


def _looks_like_chinese_person_name(name: Optional[str]) -> bool:
    """Pure / mostly-CJK short name (2–6 chars), e.g. 小小徐."""
    if not name:
        return False
    compact = re.sub(r"\s+", "", str(name).strip())
    if not compact:
        return False
    if _CJK_RE.fullmatch(compact) and 2 <= len(compact) <= 6:
        return True
    cjk_n = len(_CJK_RE.findall(compact))
    if 2 <= len(compact) <= 8 and cjk_n >= 2 and cjk_n / len(compact) >= 0.8:
        return True
    return False


DEFAULT_PERSON_WORDS = [
    "elon", "musk", "nathalia", "natalia", "john", "james", "michael", "david", "robert", "william",
    "maria", "anna", "emma", "olivia", "sophia", "jessica", "sarah", "jennifer", "taylor", "swift",
    "kanye", "drake", "satoshi", "vitalik", "cz", "saylor", "barron", "andrew", "tate", "mr", "mrs",
]


def rh_person_name_warning(row: dict, cfg: dict) -> str:
    """2026-11-04 72h：英文人名叙事 → 只返回警告文案（不拦）。''=无警告。"""
    pw = _cfg(cfg).get("person_name_warn") or {}
    if not pw.get("enabled", True):
        return ""
    name = str(row.get("name") or "").strip()
    sym = str(row.get("symbol") or "").strip().lstrip("$")
    if not name or _has_cjk(name):
        return ""
    words = re.findall(r"[A-Za-z]+", name)
    hints = {str(w).lower() for w in (pw.get("words") or DEFAULT_PERSON_WORDS)}
    low = [w.lower() for w in words] + ([sym.lower()] if sym else [])
    hit = next((w for w in low if w in hints), "")
    titled = (2 <= len(words) <= 3 and re.fullmatch(r"[A-Za-z]+(?:[ .'-]+[A-Za-z]+){1,2}", name)
              and all(w[:1].isupper() and (len(w) == 1 or w[1:].islower()) for w in words))
    if hit or titled:
        return f"⚠️ 疑似英文人名叙事「{name}」— 仅提示未拦，注意名人/人名盘风险"
    return ""


def rh_narrative_blocked(row: dict, cfg: dict) -> Tuple[bool, str]:
    """Hard-block CJK symbol / Chinese person-name narrative (RH only)."""
    rh = _cfg(cfg)
    sym = str(row.get("symbol") or "")
    name = str(row.get("name") or "")
    if rh.get("block_cjk_symbol", True) and _has_cjk(sym):
        return True, f"symbol含中文「{sym}」"
    if rh.get("block_chinese_person_name", True):
        if _looks_like_chinese_person_name(name) and not _is_normal_english_ticker(sym):
            return True, f"中文人名叙事「{name}」且无英文ticker"
    return False, ""




def _cfg(root: dict) -> dict:
    return (root or {}).get("rh") or (root or {}).get("robinhood") or {}


def enabled(root: dict) -> bool:
    return bool(_cfg(root).get("enabled"))


def seen_key(ca: str) -> str:
    return f"{SEEN_PREFIX}{(ca or '').lower()}"


def _is_rh_ca(addr: Optional[str]) -> bool:
    if not addr or not isinstance(addr, str):
        return False
    a = addr.strip()
    if not a.startswith("0x") and not a.startswith("0X"):
        return False
    return len(a) == 42


def _norm_ca(addr: str) -> str:
    return addr.strip().lower()


def collect_rh_cas(http, cfg: dict, stats: Optional[dict] = None) -> List[str]:
    """Discover RH token CAs from DexScreener lists (+ optional GT new/trend)."""
    rh = _cfg(cfg)
    ignore: Set[str] = {_norm_ca(x) for x in (rh.get("ignore_addresses") or DEFAULT_IGNORE)}
    # also honor global ignore_mints if any 0x slipped in
    for x in (cfg.get("ignore_mints") or []):
        if _is_rh_ca(str(x)):
            ignore.add(_norm_ca(str(x)))

    out: List[str] = []
    seen: Set[str] = set()
    failed: List[str] = []

    def add(raw: Optional[str]) -> None:
        if not _is_rh_ca(raw):
            return
        ca = _norm_ca(raw)  # type: ignore[arg-type]
        if ca in seen or ca in ignore:
            return
        seen.add(ca)
        out.append(ca)

    def fail(src: str) -> None:
        if src not in failed:
            failed.append(src)

    # DexScreener profiles / boosts (same URLs Solana track uses → TTL cache hits)
    for url, src in (
        (DS_PROFILES, "DexScreener"),
        (DS_BOOSTS, "DexScreener"),
        (DS_BOOSTS_LATEST, "DexScreener"),
    ):
        data = http.get(url)
        if not isinstance(data, list):
            fail(src)
            continue
        for item in data:
            if (item.get("chainId") or "").lower() != RH_CHAIN:
                continue
            add(item.get("tokenAddress"))

    if rh.get("use_gt", True):
        for url, src in (
            (f"{GT_NEW}?page=1", "GeckoTerminal"),
            (f"{GT_TREND}?duration=5m", "GeckoTerminal"),
        ):
            data = http.get(url)
            if not data:
                fail(src)
                continue
            for item in data.get("data") or []:
                try:
                    bid = item["relationships"]["base_token"]["data"]["id"]
                    # id like robinhood_0xabc...
                    mint = bid.split("_", 1)[-1] if "_" in bid else bid.replace("robinhood_", "")
                    add(mint)
                except Exception:
                    continue

    max_c = int(rh.get("max_candidates_per_round", 20))
    log.info("rh: collected %d CAs (cap %d) failed=%s", len(out), max_c, failed or "-")
    if stats is not None:
        stats["rh_collected"] = len(out)
        stats.setdefault("failed_sources", [])
        for s in failed:
            if s not in stats["failed_sources"]:
                stats["failed_sources"].append(s)
    return out[:max_c]


def enrich_rh(http, ca: str) -> Optional[dict]:
    """DexScreener enrich for robinhood chain; pick highest-liq pair where base==ca."""
    data = http.get(DS_TOKENS.format(ca))
    if not data:
        return None
    pairs = [p for p in (data.get("pairs") or []) if (p.get("chainId") or "").lower() == RH_CHAIN]
    if not pairs:
        return None

    def liq_usd(p: dict) -> float:
        return float((p.get("liquidity") or {}).get("usd") or 0)

    # 只使用 baseToken==CA 的池。没有任何计价池时返回 None，禁止拿对手币数据做门槛。
    base_pairs = [p for p in pairs if ((p.get("baseToken") or {}).get("address") or "").lower() == ca.lower()]
    if not base_pairs:
        return None
    p = max(base_pairs, key=liq_usd)
    base = p.get("baseToken") or {}

    created = p.get("pairCreatedAt")
    age_h = None
    if created:
        try:
            import time as _t
            age_h = max(0.0, (_t.time() * 1000 - float(created)) / 3600000.0)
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
        "mint": ca.lower(),
        "ca": ca.lower(),
        "chain": RH_CHAIN,
        "symbol": base.get("symbol") or "?",
        "name": base.get("name") or "?",
        "dexId": dex_id,
        "platform": dex_id or "rh",
        "pair_url": p.get("url") or f"https://dexscreener.com/robinhood/{ca}",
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
    # 2026-11-04：流动性 = 同链 base==CA 全部 pair 合计（liquidity.sum_all_pools；主池仍定价/成交）
    return liqsum.apply(row, pairs, ca, RH_CHAIN)


def fetch_goplus(http, ca: str, chain_id: int = 4663) -> dict:
    data = http.get(GOPLUS.format(chain_id=chain_id, ca=ca))
    out: Dict[str, Any] = {
        "ok": False,
        "is_honeypot": None,
        "is_blacklisted": None,
        "transfer_pausable": None,
        "buy_tax": None,
        "sell_tax": None,
        "holder_count": None,
        "honeypot_with_same_creator": None,
        "is_mintable": None,
        "owner_change_balance": None,
        "can_take_back_ownership": None,
        "flags": [],
    }
    if not isinstance(data, dict) or data.get("code") not in (1, "1"):
        return out
    res = data.get("result") or {}
    raw = res.get(ca.lower()) or res.get(ca)
    if not isinstance(raw, dict) and isinstance(res, dict) and res:
        raw = next(iter(res.values()))
    if not isinstance(raw, dict):
        return out
    out["ok"] = True
    for k in (
        "is_honeypot", "is_blacklisted", "transfer_pausable", "is_mintable",
        "owner_change_balance", "can_take_back_ownership", "is_proxy", "hidden_owner",
    ):
        v = raw.get(k)
        if v is not None:
            out[k] = str(v)
            if str(v) in ("1", "true", "True") and k != "transfer_pausable":
                out["flags"].append(k)
    # 2026-11-05 rhlplock：LP 锁硬拦需要 lp_holders / creator
    out["lp_holders"] = raw.get("lp_holders") if isinstance(raw.get("lp_holders"), list) else None
    out["creator_address"] = str(raw.get("creator_address") or "").lower() or None
    out["buy_tax"] = raw.get("buy_tax")
    out["sell_tax"] = raw.get("sell_tax")
    try:
        hc = raw.get("holder_count")
        out["holder_count"] = float(hc) if hc is not None and str(hc) != "" else None
    except Exception:
        out["holder_count"] = None
    try:
        hsc = raw.get("honeypot_with_same_creator")
        out["honeypot_with_same_creator"] = (
            float(hsc) if hsc is not None and str(hsc).strip() != "" else None
        )
    except Exception:
        out["honeypot_with_same_creator"] = None
    try:
        if float(raw.get("buy_tax") or 0) > 0 or float(raw.get("sell_tax") or 0) > 0:
            out["flags"].append(f"tax(buy={raw.get('buy_tax')},sell={raw.get('sell_tax')})")
    except Exception:
        pass
    return out


def passes_rh(row: dict, cfg: dict, gp: Optional[dict] = None) -> Tuple[bool, str]:
    """Liquidity / MC / vol / age gates for RH. GoPlus honeypot etc. applied by caller."""
    blocked, why_n = rh_narrative_blocked(row, cfg)
    if blocked:
        return False, why_n
    # 2026-11-04 72h：与 Solana 轨对齐，RH 也走主流币/美股撞名拦截
    try:
        import reliab
        nc_why = reliab.name_collision(row.get("symbol"), row.get("name"), cfg)
        if nc_why:
            return False, f"撞名 {nc_why}"
    except Exception:
        pass
    rh = _cfg(cfg)
    age = row.get("age_h")
    mc = row.get("mc")
    liq = row.get("liq")
    vol1 = float(row.get("vol_1h") or 0)
    bs = float(row.get("buys_sells") or 0)

    amin = float(rh.get("age_hours_min", 0.25))
    amax = float(rh.get("age_hours_max", 168))
    if age is not None:
        if age < amin:
            return False, f"年龄{age:.2f}h < {amin}"
        if age > amax:
            return False, f"年龄{age:.1f}h > {amax}"

    mc_min = float(rh.get("mc_min", 30000))
    mc_max = float(rh.get("mc_max", 8000000))
    if mc is None:
        return False, "无市值"
    if mc < mc_min:
        return False, f"MC {mc:.0f} < {mc_min:.0f}"
    if mc > mc_max:
        return False, f"MC {mc:.0f} > {mc_max:.0f}"

    liq_min = float(rh.get("liq_min", 10000))
    if liq is None or liq < liq_min:
        return False, f"Liq {liq} < {liq_min}"

    vol_min = float(rh.get("vol_1h_min", 15000))
    if vol1 < vol_min:
        return False, f"v1h {vol1:.0f} < {vol_min:.0f}"

    bs_min = float(rh.get("buys_sells_min", 0.9))
    bs_max = float(rh.get("buys_sells_max", 8.0))
    if bs < bs_min:
        return False, f"买卖比 {bs:.2f} < {bs_min}"
    if bs > bs_max:
        return False, f"买卖比 {bs:.2f} > {bs_max}"

    # soft liq/mc ratio (approximate; no Solana hardgate)
    min_ratio = float(rh.get("liq_mc_min_ratio", 0.05))
    if mc > 0 and liq is not None and (liq / mc) < min_ratio:
        return False, f"Liq/MC {liq/mc:.3f} < {min_ratio}"

    # vol/liq overheat (2026-10-30 RH tighten)
    vol_liq_max = rh.get("vol1h_liq_max")
    if vol_liq_max is not None and liq is not None and float(liq) > 0:
        vl = vol1 / float(liq)
        if vl > float(vol_liq_max):
            return False, f"量池比 {vl:.1f} > {float(vol_liq_max):.0f}"

    holders_min = rh.get("holders_min")
    if holders_min is not None and gp and gp.get("holder_count") is not None:
        if float(gp["holder_count"]) < float(holders_min):
            return False, f"持有人 {gp['holder_count']} < {holders_min}"

    if (gp or {}).get("rpc_self_check"):
        gp_label = "GoPlus未收录·RPC自检"
    elif (gp or {}).get("ok"):
        gp_label = "GoPlusOK"
    else:
        gp_label = "GoPlus跳过"
    why = (
        f"RH新盘·年龄{_fmt_age(age)}·MC{_fmt_usd(mc)}·Liq{_fmt_usd(liq)}"
        f"·v1h{_fmt_usd(vol1)}·{gp_label}"
    )
    return True, why


# ---------------------------------------------------------------------------
# 2026-11-05 rhlplock（Kyxos 批准）：RH 轨 LP 未锁硬拦。零 AI；只读 GoPlus + RH RPC。
_BURN = {"0x0000000000000000000000000000000000000000", "0x000000000000000000000000000000000000dead"}
_DEFAULT_PMS = [
    "0x58daec3116aae6d93017baaea7749052e8a04fa7",  # Uniswap v4 PositionManager (RH 4663)
    "0x73991a25c818bf1f1128deaab1492d45638de0d3",  # Uniswap v3 NonfungiblePositionManager (RH 4663)
]


def _lp_gate_cfg(cfg: dict) -> dict:
    return (_cfg(cfg).get("lp_lock_gate") or {})


def _rpc_call(http, rpc: str, method: str, params: list) -> Any:
    data = http.post_json(rpc, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if not isinstance(data, dict) or data.get("error"):
        return None
    return data.get("result")


def _nft_owner(http, rpc: str, pms: List[str], token_id: Any) -> Optional[str]:
    try:
        tid = int(str(token_id))
    except Exception:
        return None
    for pm in pms:
        try:
            r = _rpc_call(http, rpc, "eth_call", [{"to": pm, "data": "0x6352211e" + f"{tid:064x}"}, "latest"])
        except Exception:
            r = None
        if isinstance(r, str) and len(r) >= 66:
            return "0x" + r[-40:].lower()
    return None


def _is_eoa(http, rpc: str, addr: str) -> Optional[bool]:
    try:
        code = _rpc_call(http, rpc, "eth_getCode", [addr, "latest"])
    except Exception:
        return None
    if not isinstance(code, str):
        return None
    return code in ("0x", "0x0", "")


def _f(v: Any) -> float:
    try:
        return float(v)
    except Exception:
        return 0.0


def lp_lock_check(http, gp: Optional[dict], cfg: dict) -> dict:
    """Return {"verified": bool, "ratio": float|None, "locked_w", "unlocked_w", "unknown_w", "notes": [...]}

    Weight = GoPlus lp_holders value (USD-ish, 跨池合计) → fallback percent。
    NFT 仓位（UniV3/V4）：逐个 ownerOf(tokenId) 读 PositionManager，以链上持有者为准。
    锁定 = 销毁地址 / is_locked=1 / 配置的 locker 合约；未锁 = 创建者 / EOA；其他合约 / 查询失败 = 未核实。
    """
    g = _lp_gate_cfg(cfg)
    rpc = str(g.get("rpc") or ((_cfg(cfg).get("rpc_self_check") or {}).get("rpc")) or
              "https://rpc.mainnet.chain.robinhood.com")
    pms = [str(x).lower() for x in (g.get("position_managers") or _DEFAULT_PMS)]
    lockers = {str(x).lower() for x in (g.get("locker_addresses") or [])}
    out = {"verified": False, "ratio": None, "locked_w": 0.0, "unlocked_w": 0.0, "unknown_w": 0.0, "notes": []}
    gp = gp or {}
    holders = gp.get("lp_holders")
    if not gp.get("ok") or not isinstance(holders, list) or not holders:
        out["notes"].append("无lp_holders")
        out["unknown_w"] = 1.0
        return out
    creator = str(gp.get("creator_address") or "").lower()
    eoa_cache: Dict[str, Optional[bool]] = {}

    def classify(addr: str, is_locked: bool) -> str:
        a = (addr or "").lower()
        if a in _BURN:
            return "locked"
        if a in lockers or is_locked:
            return "locked"
        if creator and a == creator:
            return "unlocked"
        if a not in eoa_cache:
            eoa_cache[a] = _is_eoa(http, rpc, a)
        e = eoa_cache[a]
        if e is True:
            return "unlocked"
        return "unknown"  # 未知合约或 getCode 失败

    for h in holders:
        if not isinstance(h, dict):
            continue
        addr = str(h.get("address") or "").lower()
        locked_flag = str(h.get("is_locked")) in ("1", "true", "True")
        nfts = h.get("NFT_list") or []
        if nfts:
            for n in nfts:
                w = _f(n.get("value")) or _f(n.get("NFT_percentage"))
                owner = _nft_owner(http, rpc, pms, n.get("NFT_id"))
                if owner is None:
                    out["unknown_w"] += w
                    out["notes"].append(f"NFT{n.get('NFT_id')}:ownerOf失败")
                    continue
                k = classify(owner, locked_flag and owner == addr)
                out[k + "_w"] += w
                out["notes"].append(f"NFT{n.get('NFT_id')}:{owner[:8]}:{k}")
        else:
            w = _f(h.get("value")) or _f(h.get("percent"))
            k = classify(addr, locked_flag)
            out[k + "_w"] += w
            out["notes"].append(f"{addr[:8]}:{k}")
    total = out["locked_w"] + out["unlocked_w"] + out["unknown_w"]
    if total <= 0:
        out["notes"].append("权重为0")
        out["unknown_w"] = 1.0
        return out
    out["ratio"] = out["locked_w"] / total
    out["unlocked_ratio"] = out["unlocked_w"] / total
    out["verified"] = out["unknown_w"] <= 0
    return out


def _unlocked_exceeds_min(chk: dict, cfg: dict) -> bool:
    """已确认未锁份额已超过 1-min_locked_ratio（即便其余仓位未核实）。"""
    min_r = float(_lp_gate_cfg(cfg).get("min_locked_ratio", 0.9))
    r = chk.get("ratio")
    return r is not None and float(chk.get("unlocked_ratio") or 0) > (1.0 - min_r) + 1e-9


def lp_is_unverified_veto(chk: dict, cfg: dict) -> bool:
    """查询失败 / 锁仓无法核实（2026-11-11 起由 warn 放行改为否决），不含已确认未锁超标。"""
    return (not chk.get("verified")) and not _unlocked_exceeds_min(chk, cfg)


# 同一 CA 24h 内 lp_unverified near_miss 只记一次（进程内；与爆火名 _nm_peers2 同窗）。
_NM_LP_UNVERIFIED: Dict[str, float] = {}
_NM_LP_UNVERIFIED_HOURS = 24.0


def _record_lp_unverified_near_miss(row: dict, ca: str, chk: dict, cfg: dict) -> None:
    """Shadow-log 被「LP 未核实」拦下的币，供下轮 72h 评审。同 CA 24h 去重。"""
    import time as _t
    key = (ca or "").lower()
    now = _t.time()
    prev = _NM_LP_UNVERIFIED.get(key)
    if prev is not None and now - prev < _NM_LP_UNVERIFIED_HOURS * 3600.0:
        return
    notes = ";".join(str(x) for x in (chk.get("notes") or [])[:8])
    mc, liq = row.get("mc"), row.get("liq")
    detail = f"reason=lp_unverified mc={mc} liq={liq}"
    if notes:
        detail = detail + " " + notes
    try:
        import evolve72h as _e72
        _e72.record_near_miss(
            track="RH",
            symbol=row.get("symbol"),
            mint=ca,
            gate="lp_unverified",
            value=chk.get("ratio"),
            threshold=float(_lp_gate_cfg(cfg).get("min_locked_ratio", 0.9)),
            detail=detail[:200],
            cfg=cfg,
        )
        _NM_LP_UNVERIFIED[key] = now
    except Exception:
        pass


def lp_lock_decision(chk: dict, cfg: dict) -> Tuple[str, str]:
    """→ ("veto"|"ok", label)。确认未锁份额已 > 1-min → 否决；查询失败/未核实 → 否决（不再标红放行）。"""
    min_r = float(_lp_gate_cfg(cfg).get("min_locked_ratio", 0.9))
    r = chk.get("ratio")
    pct = f"LP锁{(r or 0) * 100:.0f}%" if r is not None else "LP锁?"
    if _unlocked_exceeds_min(chk, cfg):
        return "veto", pct
    if not chk.get("verified"):
        return "veto", (pct + "(未核实)") if r is not None else "LP锁未核实"
    if r is not None and r < min_r:
        return "veto", pct
    return "ok", pct


def _fmt_usd(n: Optional[float]) -> str:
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


def _fmt_age(hours: Optional[float]) -> str:
    if hours is None:
        return "N/A"
    if hours < 1:
        return f"{hours*60:.0f}m"
    if hours < 48:
        return f"{hours:.1f}h"
    return f"{hours/24:.1f}d"


def build_rh_message(row: dict, reason: str, gp: Optional[dict] = None,
                     _tg_esc=None, _tg_code=None, _tg_a=None, warn: str = "",
                     lp_label: str = "", lp_unverified: bool = False) -> str:
    """Build Telegram HTML. Helpers injected from scanner to keep one escape path."""
    if _tg_esc is None:
        import html as _html
        _tg_esc = lambda s: _html.escape(str(s), quote=False)
        _tg_code = lambda s: f"<code>{_html.escape(str(s), quote=False)}</code>"
        _tg_a = lambda url, label: (
            f'<a href="{_html.escape(str(url or ""), quote=True)}">{_tg_esc(label)}</a>'
            if url else _tg_esc(label)
        )

    gp = gp or {}
    flags = gp.get("flags") or []
    gp_bits = []
    if gp.get("ok"):
        hp = gp.get("is_honeypot")
        gp_bits.append("蜜罐" if str(hp) in ("1", "true", "True") else "非蜜罐")
        if str(gp.get("transfer_pausable")) in ("1", "true", "True"):
            gp_bits.append("可暂停")
        if flags:
            gp_bits.append("旗标:" + ",".join(flags[:3]))
        if gp.get("holder_count") is not None:
            gp_bits.append(f"持有人{int(gp['holder_count'])}")
    elif gp.get("rpc_self_check"):
        gp_bits.append("【GoPlus未收录·RPC自检】")
        hn = gp.get("rpc_holders_n") or gp.get("holder_count")
        if hn is not None:
            gp_bits.append(f"链上持仓样本{int(hn)}")
    else:
        gp_bits.append("GoPlus未取到")

    if lp_label:
        gp_bits.append(lp_label)

    tag = "【RH·GoPlus未收录·RPC自检】" if gp.get("rpc_self_check") else "【RH】"
    title = (
        f"{tag}${_tg_esc(row.get('symbol'))} | MC {_fmt_usd(row.get('mc'))} | "
        f"Liq {_fmt_usd(row.get('liq'))}{liqsum.pools_suffix(row)} | 年龄 {_fmt_age(row.get('age_h'))}"
    )
    lines = [
        title,
        "",
        f"CA: {_tg_code(row.get('mint') or row.get('ca'))}",
        f"链: Robinhood(RH) | 平台: {_tg_esc(row.get('platform'))}/{_tg_esc(row.get('dexId'))}",
        (
            f"市值 {_fmt_usd(row.get('mc'))} / 流动性 {_fmt_usd(row.get('liq'))}{liqsum.pools_suffix(row)} / "
            f"1h成交 {_fmt_usd(row.get('vol_1h'))} / 5m成交 {_fmt_usd(row.get('vol_5m'))} / "
            f"1h买卖 {int(row.get('buys_1h') or 0)}/{int(row.get('sells_1h') or 0)}"
        ),
        f"安全: {' · '.join(gp_bits)} | 未跑 RugCheck / Solana权限 / 聪明钱",
        f"链接: {_tg_a(row.get('pair_url'), 'Dex')}",
        f"初筛理由: {_tg_esc(reason)}",
        "注: RH轨·Solana专用门槛已跳过；不推 Susie",
    ]
    if warn:
        lines.insert(2, _tg_esc(warn))
    if lp_unverified:
        lines.insert(0, "🔴⚠️ LP 锁未核实")
    return "\n".join(lines)



def _norm_rh_sym(symbol: str) -> str:
    """Strip spaces/symbols so GTA VI ≡ GTAVI (shared with Solana cooldown)."""
    try:
        import evolve72h
        return evolve72h.norm_sym(symbol)
    except Exception:
        return re.sub(r"[^A-Z0-9]", "", str(symbol or "").strip().lstrip("$").upper())


def _rh_symbol_on_cooldown(seen: dict, symbol: str, ca: str, hours: float) -> bool:
    """True if another RH CA with same normalized symbol was pushed within ``hours``."""
    if not hours or hours <= 0 or not symbol:
        return False
    import time as _t
    now = _t.time()
    needle = _norm_rh_sym(symbol)
    if not needle:
        return False
    ca_l = (ca or "").lower()
    window = float(hours) * 3600.0
    for k, meta in (seen or {}).items():
        if not isinstance(meta, dict):
            continue
        if meta.get("track") != "RH" and not str(k).startswith(SEEN_PREFIX):
            continue
        if _norm_rh_sym(meta.get("symbol") or "") != needle:
            continue
        other = str(k)[len(SEEN_PREFIX):] if str(k).startswith(SEEN_PREFIX) else str(meta.get("ca") or "")
        if other.lower() == ca_l:
            continue
        last = float(meta.get("last_ts") or meta.get("first_ts") or 0)
        if last and (now - last) < window:
            return True
    return False


def process_rh_round(
    cfg: dict,
    http,
    seen: dict,
    token: str,
    chat_id: YOUR_TELEGRAM_CHAT_ID
    *,
    send_tg,
    dry_run: bool = False,
    stats: Optional[dict] = None,
    post_susie=None,
    webhook: str = "",
    tg_helpers: Optional[dict] = None,
) -> int:
    """Scan RH candidates and push 【RH】 Telegram alerts. Returns push count."""
    if stats is None:
        stats = {}
    stats.setdefault("tracks", {})
    stats["tracks"].setdefault("RH", 0)

    if not enabled(cfg):
        stats["rh_disabled"] = True
        return 0

    rh = _cfg(cfg)
    max_push = int(rh.get("max_pushes_per_round", 2))
    pushed = 0
    evaluated = 0
    skipped_seen = 0

    try:
        cas = collect_rh_cas(http, cfg, stats)
    except Exception as e:
        log.warning("rh: collect failed: %s", e)
        stats["rh_error"] = str(e)
        return 0

    helpers = tg_helpers or {}
    use_gp = bool(rh.get("use_goplus", True))
    block_hp = bool(rh.get("block_honeypot", True))
    block_bl = bool(rh.get("block_blacklist", True))
    chain_id = int(rh.get("goplus_chain_id") or rh.get("chain_id") or 4663)
    push_susie = bool(rh.get("push_susie", False)) and bool((webhook or "").strip())

    for ca in cas:
        if pushed >= max_push:
            break
        sk = seen_key(ca)
        if sk in seen or ca in seen:
            # also skip bare ca key if somehow present
            skipped_seen += 1
            continue
        try:
            row = enrich_rh(http, ca)
            if not row:
                continue
            evaluated += 1

            blocked_n, why_n = rh_narrative_blocked(row, cfg)
            if blocked_n:
                log.info("rh: narrative skip $%s %s: %s", row.get("symbol"), ca[:12], why_n)
                stats["rh_reject_narrative"] = stats.get("rh_reject_narrative", 0) + 1
                continue

            try:
                import reliab
                nc_why = reliab.name_collision(row.get("symbol"), row.get("name"), cfg)
            except Exception:
                nc_why = ""
            if nc_why:
                log.info("rh: name_collision skip $%s %s: %s", row.get("symbol"), ca[:12], nc_why)
                stats["name_collision_skip"] = stats.get("name_collision_skip", 0) + 1
                stats.setdefault("name_collision_syms", []).append(str(row.get("symbol") or ""))
                continue

            cool_h = float(rh.get("symbol_cooldown_hours") or 0)
            if cool_h > 0 and _rh_symbol_on_cooldown(seen, row.get("symbol") or "", ca, cool_h):
                log.info("rh: symbol cooldown skip $%s %s (%.0fh)", row.get("symbol"), ca[:12], cool_h)
                stats["rh_symbol_cooldown"] = stats.get("rh_symbol_cooldown", 0) + 1
                continue

            # soft prefilter before GoPlus
            mc = row.get("mc")
            liq = row.get("liq")
            if mc is None or mc < float(rh.get("mc_min", 30000)) * 0.5:
                continue
            if liq is not None and liq < float(rh.get("liq_min", 10000)) * 0.5:
                continue

            gp: dict = {}
            rpc_tag = False
            if use_gp:
                try:
                    gp = fetch_goplus(http, ca, chain_id)
                except Exception as e:
                    log.warning("rh: goplus fail %s: %s", ca[:10], e)
                    gp = {"ok": False}

                # 2026-11-01：GoPlus 未收录 → 排队复查；耗尽后走 RH RPC 自检；缺数据永不算过
                if not gp.get("ok"):
                    try:
                        import evolve72h as _e72
                        waiting, ent = _e72.goplus_defer_should_wait(ca, cfg)
                        if waiting:
                            log.info(
                                "rh: goplus miss defer $%s %s tries=%s",
                                row.get("symbol"), ca[:12], ent.get("tries"),
                            )
                            stats["rh_goplus_defer"] = stats.get("rh_goplus_defer", 0) + 1
                            continue
                        # ready to recheck or exhausted
                        if not ent.get("exhausted"):
                            try:
                                gp2 = fetch_goplus(http, ca, chain_id)
                            except Exception as e:
                                log.warning("rh: goplus recheck fail %s: %s", ca[:10], e)
                                gp2 = {"ok": False}
                            _e72.goplus_defer_mark_try(ca, bool(gp2.get("ok")), cfg)
                            if gp2.get("ok"):
                                gp = gp2
                                _e72.goplus_defer_clear(ca)
                            else:
                                waiting2, ent2 = _e72.goplus_defer_should_wait(ca, cfg)
                                if waiting2 or not ent2.get("exhausted"):
                                    stats["rh_goplus_defer"] = stats.get("rh_goplus_defer", 0) + 1
                                    continue
                        # exhausted → RPC self-check
                        if bool(rh.get("require_goplus_or_rpc", True)):
                            ok_rpc, why_rpc, detail = _e72.rh_rpc_self_check(http, ca, cfg)
                            stats["rh_rpc_self_check"] = stats.get("rh_rpc_self_check", 0) + 1
                            if not ok_rpc:
                                log.info("rh: rpc self-check fail $%s %s: %s", row.get("symbol"), ca[:12], why_rpc)
                                stats["rh_reject_rpc_self"] = stats.get("rh_reject_rpc_self", 0) + 1
                                continue
                            rpc_tag = True
                            # 保留 RPC 自检 fallback：它只证明窗口内有转账样本，不提供 lp_holders。
                            # 后面 LP 门仍按「未核实不推」否决；不要把这段删掉当成废弃。
                            gp = {
                                "ok": False,
                                "rpc_self_check": True,
                                # holders_n is windowed Transfer sample — do NOT feed holders_min gate
                                "holder_count": None,
                                "rpc_holders_n": detail.get("holders_n"),
                                "flags": [],
                                "rpc_detail": detail,
                            }
                            stats["rh_rpc_self_check_pass"] = stats.get("rh_rpc_self_check_pass", 0) + 1
                            log.info("rh: rpc self-check PASS $%s %s", row.get("symbol"), ca[:12])
                        else:
                            log.info("rh: goplus miss skip $%s %s (no rpc fallback)", row.get("symbol"), ca[:12])
                            stats["rh_reject_goplus_miss"] = stats.get("rh_reject_goplus_miss", 0) + 1
                            continue
                    except Exception as e:
                        log.warning("rh: goplus defer/rpc error %s: %s", ca[:12], e)
                        stats["rh_reject_goplus_miss"] = stats.get("rh_reject_goplus_miss", 0) + 1
                        continue

            if block_hp and str(gp.get("is_honeypot")) in ("1", "true", "True"):
                log.info("rh: honeypot skip $%s %s", row.get("symbol"), ca[:12])
                stats["rh_reject_honeypot"] = stats.get("rh_reject_honeypot", 0) + 1
                continue
            # same-creator honeypot history (GoPlus); ≥ N → reject (default N=1)
            hsc_min = rh.get("block_honeypot_same_creator_min")
            if hsc_min is not None and gp.get("honeypot_with_same_creator") is not None:
                try:
                    hsc_val = float(gp["honeypot_with_same_creator"])
                except Exception:
                    hsc_val = None
                if hsc_val is not None and hsc_val >= float(hsc_min):
                    log.info(
                        "rh: same-creator honeypot skip $%s %s (count=%.0f≥%.0f)",
                        row.get("symbol"), ca[:12], hsc_val, float(hsc_min),
                    )
                    stats["rh_reject_same_creator_hp"] = stats.get("rh_reject_same_creator_hp", 0) + 1
                    continue
            if block_bl and str(gp.get("is_blacklisted")) in ("1", "true", "True"):
                log.info("rh: blacklist skip $%s %s", row.get("symbol"), ca[:12])
                stats["rh_reject_blacklist"] = stats.get("rh_reject_blacklist", 0) + 1
                continue
            # optional hard flags
            hard_flags = set(rh.get("block_goplus_flags") or ["owner_change_balance", "can_take_back_ownership"])
            bad = [f for f in (gp.get("flags") or []) if f.split("(")[0] in hard_flags]
            if bad and rh.get("block_risky_flags", True):
                log.info("rh: risky flags skip $%s %s: %s", row.get("symbol"), ca[:12], bad)
                stats["rh_reject_flags"] = stats.get("rh_reject_flags", 0) + 1
                continue

            ok, why = passes_rh(row, cfg, gp)
            if not ok:
                log.debug("rh: gate fail $%s %s: %s", row.get("symbol"), ca[:12], why)
                continue

            if gp.get("holder_count") is not None:
                row["holders"] = int(gp["holder_count"])

            # 2026-11-05 rhlplock；2026-11-11：查询失败/未核实也否决（不再标红放行），记 near_miss reason=lp_unverified
            lp_label, lp_unv = "", False
            if bool(_lp_gate_cfg(cfg).get("enabled", False)):
                try:
                    chk = lp_lock_check(http, gp, cfg)
                except Exception as e:
                    log.warning("rh: lp lock check error %s: %s", ca[:12], e)
                    chk = {"verified": False, "ratio": None, "notes": [f"err:{e}"]}
                dec, lp_label = lp_lock_decision(chk, cfg)
                row["lp_lock"] = {"decision": dec, "ratio": chk.get("ratio"), "notes": (chk.get("notes") or [])[:8]}
                if dec == "veto":
                    unverified = lp_is_unverified_veto(chk, cfg)
                    tag = "lp_unverified" if unverified else "lp_unlocked"
                    log.info("rh: %s veto $%s %s %s %s", tag, row.get("symbol"), ca[:12], lp_label,
                             (chk.get("notes") or [])[:4])
                    stats_key = "rh_reject_lp_unverified" if unverified else "rh_reject_lp_unlocked"
                    stats[stats_key] = stats.get(stats_key, 0) + 1
                    try:
                        import candidate_trace as _ct
                        if not dry_run:
                            _ct.append_rows([{
                                "ts": __import__("time").time(), "mint": ca, "sym": row.get("symbol"),
                                "src": ["rh"], "o": f"gate:RH:{tag}", "lp_ratio": chk.get("ratio"),
                            }])
                    except Exception:
                        pass
                    if rpc_tag and unverified:
                        stats["rh_reject_lp_unverified_after_rpc"] = stats.get("rh_reject_lp_unverified_after_rpc", 0) + 1
                        log.info(
                            "rh: rpc self-check PASS but LP unverified $%s %s %s %s — veto (未核实不推)",
                            row.get("symbol"), ca[:12], lp_label, (chk.get("notes") or [])[:4],
                        )
                    if unverified:
                        _record_lp_unverified_near_miss(row, ca, chk, cfg)
                    else:
                        try:
                            import evolve72h as _e72
                            _e72.maybe_near_miss_numeric(
                                track="RH", symbol=row.get("symbol"), mint=ca, gate="lp_locked_ratio",
                                value=chk.get("ratio"), threshold=float(_lp_gate_cfg(cfg).get("min_locked_ratio", 0.9)),
                                mode="below", cfg=cfg,
                            )
                        except Exception:
                            pass
                    continue
                why = why.replace("GoPlusOK", f"GoPlusOK·{lp_label}") if "GoPlusOK" in why else f"{why}·{lp_label}"

            msg = build_rh_message(
                row, why, gp,
                _tg_esc=helpers.get("esc"),
                _tg_code=helpers.get("code"),
                _tg_a=helpers.get("a"),
                warn=rh_person_name_warning(row, cfg),
                lp_label=lp_label, lp_unverified=lp_unv,
            )
            try:
                msg = same_name.annotate_message(
                    msg, http, symbol=row.get("symbol"), mint=ca,
                    chain=RH_CHAIN, cfg=cfg,
                )
            except Exception as _sn_e:
                log.debug("rh: same_name annotate skip: %s", _sn_e)
            track = "RH"

            if dry_run:
                log.info("DRY-RUN would push [RH] $%s %s", row.get("symbol"), ca)
                pushed += 1
                stats["tracks"]["RH"] = stats["tracks"].get("RH", 0) + 1
                continue

            if send_tg(http, token, chat_id, msg, mint=sk, track=track, kind="alert"):
                pushed += 1
                stats["tracks"]["RH"] = stats["tracks"].get("RH", 0) + 1
                susie_ok = False
                if push_susie and post_susie is not None:
                    payload = {
                        "track": "RH",
                        "symbol": row.get("symbol"),
                        "ca": ca,
                        "chain": RH_CHAIN,
                        "metrics": {
                            "mc": row.get("mc"), "liq": row.get("liq"),
                            "vol_1h": row.get("vol_1h"), "age_h": row.get("age_h"),
                            "holders": row.get("holders"),
                        },
                        "links": {"dexscreener": row.get("pair_url")},
                        "reason": why,
                    }
                    try:
                        susie_ok = bool(post_susie(http, webhook, payload))
                    except Exception as e:
                        log.warning("rh: susie post failed: %s", e)
                seen[sk] = {
                    "first_ts": __import__("time").time(),
                    "last_ts": __import__("time").time(),
                    "last_mc": row.get("mc"),
                    "track": "RH",
                    "symbol": row.get("symbol"),
                    "chain": RH_CHAIN,
                    "susie_ok": susie_ok,
                }
                try:
                    # persist via caller's save if available; process_round saves after
                    pass
                except Exception:
                    pass
                log.info("pushed [RH] $%s %s susie_ok=%s", row.get("symbol"), ca[:12], susie_ok)
                try:
                    import alert_journal as _aj
                    _aj.append_alert(
                        track="RH",
                        symbol=row.get("symbol"),
                        mint=ca,
                        mc=row.get("mc"),
                        liq=row.get("liq"),
                        vol_1h=row.get("vol_1h"),
                        holders=row.get("holders"),
                        price=row.get("price_usd"),
                        reason=why,
                        tg_ok=True,
                        extra={"chain": RH_CHAIN, "susie_ok": susie_ok, "age_h": row.get("age_h")},
                    )
                except Exception:
                    pass
        except Exception as e:
            log.warning("rh: ca %s error: %s", ca[:12], e)
            continue

    stats["rh_evaluated"] = evaluated
    stats["rh_seen_skip"] = skipped_seen
    stats["rh_pushed"] = pushed
    log.info(
        "rh: evaluated=%d pushed=%d seen_skip=%d rpc_self_check=%s pass=%s "
        "lp_unverified=%s lp_unverified_after_rpc=%s lp_unlocked=%s",
        evaluated, pushed, skipped_seen,
        stats.get("rh_rpc_self_check", 0),
        stats.get("rh_rpc_self_check_pass", 0),
        stats.get("rh_reject_lp_unverified", 0),
        stats.get("rh_reject_lp_unverified_after_rpc", 0),
        stats.get("rh_reject_lp_unlocked", 0),
    )
    return pushed
