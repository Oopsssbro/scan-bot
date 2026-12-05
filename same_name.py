"""Cross-chain same-name (ticker) peers for Telegram CA alerts.

When a qualifying alert is about to push, look up DexScreener search for the
same symbol on other chains. Peers that clear min MC / Liq are annotated on the
TG message with chain label + <code>CA</code> + brief MC/Liq. Dust peers are
omitted. Zero AI / zero GMGN; free DexScreener only. Failures skip quietly.

Config: config.yaml → same_name_peers
"""
from __future__ import annotations

import html
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

log = logging.getLogger("scan-bot.same_name")

DS_SEARCH = "https://api.dexscreener.com/latest/dex/search?q={}"

DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "min_mc_usd": 50000,       # omit dust; ~tighten hotlist floor intuition
    "min_liq_usd": 10000,      # omit dust; below typical meme tradeable liq
    "max_peers": 5,
    "exclude_same_mint": True,
    "exclude_same_chain": True,
    # DexScreener chainId values of interest (meme homes + RH)
    "chains": ["solana", "base", "ethereum", "bsc", "arbitrum", "robinhood"],
    "cache_ttl_s": 600,        # symbol→peers; DS search also has quota.cache ds_search TTL
    "max_lookups_per_round": 8,
    "min_symbol_len": 2,       # skip 1-char noise
    "header": "⚠️ 同名他链",
}

CHAIN_LABEL = {
    "solana": "Sol",
    "base": "Base",
    "ethereum": "ETH",
    "eth": "ETH",
    "bsc": "BSC",
    "bnb": "BSC",
    "arbitrum": "Arb",
    "arb": "Arb",
    "robinhood": "RH",
    "rh": "RH",
    "polygon": "Poly",
    "avalanche": "Avax",
    "optimism": "Op",
}

_SYM_RE = re.compile(r"[^A-Z0-9]")

# Per-process round budget + in-memory cache (symbol → (ts, peers))
_lookups_this_round = 0
_cache: Dict[str, Tuple[float, List[dict]]] = {}


def cfg_of(root: Optional[dict]) -> dict:
    out = dict(DEFAULTS)
    out.update((root or {}).get("same_name_peers") or {})
    return out


def enabled(root: Optional[dict]) -> bool:
    return bool(cfg_of(root).get("enabled"))


def begin_round() -> None:
    """Reset per-round DexScreener search budget (call at scanner / x_heat round start)."""
    global _lookups_this_round
    _lookups_this_round = 0


def norm_sym(sym: Any) -> str:
    try:
        import evolve72h
        return evolve72h.norm_sym(sym)
    except Exception:
        s = str(sym or "").strip().lstrip("$").upper()
        return _SYM_RE.sub("", s)


def chain_label(chain: Any) -> str:
    c = str(chain or "").strip().lower()
    return CHAIN_LABEL.get(c) or (c[:8].title() if c else "?")


def _f(v: Any) -> float:
    try:
        x = float(v)
        return x if x == x else 0.0
    except Exception:
        return 0.0


def fmt_usd_short(n: Optional[float]) -> str:
    """Compact USD for annotation lines (MC$120k / Liq$12.5k)."""
    if n is None:
        return "?"
    try:
        x = float(n)
    except Exception:
        return "?"
    if x != x or x < 0:
        return "?"
    if x >= 1_000_000_000:
        return "$" + f"{x / 1_000_000_000:.2f}".rstrip("0").rstrip(".") + "B"
    if x >= 1_000_000:
        return "$" + f"{x / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M"
    if x >= 1_000:
        return "$" + f"{x / 1_000:.1f}".rstrip("0").rstrip(".") + "k"
    return f"${x:.0f}"


def _addr_eq(a: Any, b: Any) -> bool:
    sa, sb = str(a or "").strip(), str(b or "").strip()
    if not sa or not sb:
        return False
    # EVM case-insensitive; Solana base58 case-sensitive but lower never hurts for eq of hex
    if sa.startswith("0x") or sb.startswith("0x"):
        return sa.lower() == sb.lower()
    return sa == sb


def _chain_eq(a: Any, b: Any) -> bool:
    return str(a or "").strip().lower() == str(b or "").strip().lower()


def parse_search_pairs(
    data: Any,
    *,
    needle: str,
    exclude_mint: str = "",
    exclude_chain: str = "",
    chains: Optional[List[str]] = None,
    min_mc: float = 50000,
    min_liq: float = 10000,
    max_peers: int = 5,
    exclude_same_mint: bool = True,
    exclude_same_chain: bool = True,
) -> List[dict]:
    """Pure parse of DexScreener search JSON → peer dicts (no I/O).

    Peer: {chain, mint, symbol, mc, liq, pair_url, dexId}
    One entry per (chain, mint); keeps highest-liq pair. Sorted by liq desc.
    """
    if not needle or not isinstance(data, dict):
        return []
    allow = {str(c).lower() for c in (chains or DEFAULTS["chains"])}
    best: Dict[Tuple[str, str], dict] = {}
    for p in data.get("pairs") or []:
        if not isinstance(p, dict):
            continue
        ch = str(p.get("chainId") or "").lower()
        if allow and ch not in allow:
            continue
        base = p.get("baseToken") or {}
        sym = norm_sym(base.get("symbol"))
        if sym != needle:
            continue
        mint = str(base.get("address") or "").strip()
        if not mint:
            continue
        if exclude_same_mint and exclude_mint and _addr_eq(mint, exclude_mint):
            continue
        if exclude_same_chain and exclude_chain and _chain_eq(ch, exclude_chain):
            continue
        mc = _f(p.get("marketCap") or p.get("fdv"))
        liq = _f((p.get("liquidity") or {}).get("usd"))
        if mc < float(min_mc) or liq < float(min_liq):
            continue
        key = (ch, mint.lower() if mint.startswith("0x") else mint)
        prev = best.get(key)
        if prev is None or liq > float(prev.get("liq") or 0):
            best[key] = {
                "chain": ch,
                "mint": mint,
                "symbol": base.get("symbol") or needle,
                "mc": mc,
                "liq": liq,
                "pair_url": p.get("url") or "",
                "dexId": p.get("dexId") or "",
            }
    peers = sorted(best.values(), key=lambda r: float(r.get("liq") or 0), reverse=True)
    try:
        cap = int(max_peers)
    except Exception:
        cap = 5
    if cap > 0:
        peers = peers[:cap]
    return peers


def format_peers_block(peers: List[dict], *, header: str = "") -> str:
    """Telegram HTML block. Empty peers → ''."""
    if not peers:
        return ""
    hdr = header or DEFAULTS["header"]
    bits = []
    for r in peers:
        ca = html.escape(str(r.get("mint") or ""), quote=False)
        label = chain_label(r.get("chain"))
        bits.append(
            f"{html.escape(label, quote=False)} <code>{ca}</code> "
            f"MC{fmt_usd_short(r.get('mc'))} Liq{fmt_usd_short(r.get('liq'))}"
        )
    if len(bits) == 1:
        return f"{hdr}：{bits[0]}"
    return hdr + "：\n" + "\n".join("· " + b for b in bits)


def find_peers(
    http: Any,
    symbol: Any,
    *,
    exclude_mint: str = "",
    exclude_chain: str = "",
    cfg: Optional[dict] = None,
) -> List[dict]:
    """Lookup peers via DexScreener search. Budget/cache/fail → [] (quiet)."""
    global _lookups_this_round
    c = cfg_of(cfg)
    if not c.get("enabled", True):
        return []
    needle = norm_sym(symbol)
    min_len = int(c.get("min_symbol_len") or 2)
    if len(needle) < min_len:
        return []

    cache_key = needle
    ttl = float(c.get("cache_ttl_s") or 0)
    now = time.time()
    if ttl > 0 and cache_key in _cache:
        ts, cached = _cache[cache_key]
        if now - ts <= ttl:
            # Re-filter exclude against this alert's mint/chain (cache stores raw peers
            # without exclude — store unfiltered then filter here).
            return _filter_cached(
                cached, exclude_mint=exclude_mint, exclude_chain=exclude_chain, c=c
            )

    max_look = int(c.get("max_lookups_per_round") or 0)
    if max_look > 0 and _lookups_this_round >= max_look:
        log.debug("same_name: round lookup budget exhausted (%d)", max_look)
        return []

    if http is None or not hasattr(http, "get"):
        return []

    url = DS_SEARCH.format(quote(str(symbol or "").strip().lstrip("$")))
    try:
        _lookups_this_round += 1
        data = http.get(url)
    except Exception as e:
        log.info("same_name: DS search fail $%s: %s", needle, e)
        return []
    if not data:
        return []

    # Cache unfiltered (only symbol-matched, thresholded) then exclude per-alert
    try:
        raw = parse_search_pairs(
            data,
            needle=needle,
            exclude_mint="",
            exclude_chain="",
            chains=list(c.get("chains") or DEFAULTS["chains"]),
            min_mc=float(c.get("min_mc_usd") or 0),
            min_liq=float(c.get("min_liq_usd") or 0),
            max_peers=int(c.get("max_peers") or 5) + 8,  # keep extras for per-alert exclude
            exclude_same_mint=False,
            exclude_same_chain=False,
        )
    except Exception as e:
        log.info("same_name: parse fail $%s: %s", needle, e)
        return []

    if ttl > 0:
        _cache[cache_key] = (now, raw)
        # soft bound cache size
        if len(_cache) > 500:
            oldest = sorted(_cache.items(), key=lambda kv: kv[1][0])[:100]
            for k, _ in oldest:
                _cache.pop(k, None)

    return _filter_cached(raw, exclude_mint=exclude_mint, exclude_chain=exclude_chain, c=c)


def _filter_cached(
    raw: List[dict],
    *,
    exclude_mint: str,
    exclude_chain: str,
    c: dict,
) -> List[dict]:
    out = []
    ex_mint = bool(c.get("exclude_same_mint", True))
    ex_chain = bool(c.get("exclude_same_chain", True))
    for r in raw or []:
        if ex_mint and exclude_mint and _addr_eq(r.get("mint"), exclude_mint):
            continue
        if ex_chain and exclude_chain and _chain_eq(r.get("chain"), exclude_chain):
            continue
        out.append(r)
    try:
        cap = int(c.get("max_peers") or 5)
    except Exception:
        cap = 5
    return out[:cap] if cap > 0 else out


def peers_block(
    http: Any,
    symbol: Any,
    *,
    exclude_mint: str = "",
    exclude_chain: str = "",
    cfg: Optional[dict] = None,
) -> str:
    """Convenience: find + format. Never raises; '' on miss/fail/disabled."""
    try:
        c = cfg_of(cfg)
        if not c.get("enabled", True):
            return ""
        peers = find_peers(
            http, symbol,
            exclude_mint=exclude_mint,
            exclude_chain=exclude_chain,
            cfg=cfg,
        )
        return format_peers_block(peers, header=str(c.get("header") or DEFAULTS["header"]))
    except Exception as e:
        log.info("same_name: peers_block skip: %s", e)
        return ""


def annotate_message(
    msg: str,
    http: Any,
    *,
    symbol: Any,
    mint: Any = "",
    chain: str = "solana",
    cfg: Optional[dict] = None,
) -> str:
    """Append same-name peer block to an alert message. Quiet no-op if none."""
    if not msg:
        return msg
    block = peers_block(
        http, symbol,
        exclude_mint=str(mint or ""),
        exclude_chain=str(chain or ""),
        cfg=cfg,
    )
    if not block:
        return msg
    # Prefer insert before 交接 / 注: lines; else append.
    lines = msg.split("\n")
    insert_at = len(lines)
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("交接:") or s.startswith("注:") or s.startswith("⚠️ 仅") or s.startswith("⚠️ 热度") or s.startswith("⚠️ 付费"):
            insert_at = i
            break
    lines.insert(insert_at, block)
    return "\n".join(lines)


# Test helpers
def _reset_for_tests() -> None:
    global _lookups_this_round, _cache
    _lookups_this_round = 0
    _cache = {}
