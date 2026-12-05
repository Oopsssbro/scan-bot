"""2026-11-04 全池流动性（Kyxos 批准）：同链上以该 token 为 baseToken 的全部 DexScreener pair
liquidity.usd 求和（缺失按 0；pairAddress 去重）。主池仍用于价格/成交/MC 等其它字段。
零 Grok / 零额外外呼（只用已拉到的 pairs）。config: liquidity.sum_all_pools（false = 回退主池）。"""
from __future__ import annotations

from typing import Any, Iterable, Optional, Tuple

_ENABLED = True


def configure(cfg: Optional[dict]) -> bool:
    global _ENABLED
    _ENABLED = bool(((cfg or {}).get("liquidity") or {}).get("sum_all_pools", True))
    return _ENABLED


def enabled() -> bool:
    return _ENABLED


def _f(v: Any) -> float:
    try:
        x = float(v)
        return x if x == x else 0.0  # NaN → 0
    except Exception:
        return 0.0


def sum_pools(pairs: Iterable[dict], token: str, chain: str) -> Tuple[Optional[float], int]:
    """→ (合计 USD, 池数)。无匹配 pair → (None, 0)。EVM 地址大小写不敏感。"""
    tok = (token or "").lower()
    ch = (chain or "").lower()
    seen = set()
    total, n = 0.0, 0
    for p in pairs or []:
        if not isinstance(p, dict) or (p.get("chainId") or "").lower() != ch:
            continue
        if ((p.get("baseToken") or {}).get("address") or "").lower() != tok:
            continue
        key = (p.get("pairAddress") or "").lower() or f"_noaddr{id(p)}"
        if key in seen:
            continue
        seen.add(key)
        total += _f((p.get("liquidity") or {}).get("usd"))
        n += 1
    if n == 0:
        return None, 0
    return total, n


def apply(row: dict, pairs: Iterable[dict], token: str, chain: str) -> dict:
    """row['liq'] 主池 → 合计（开关开时）；保留 row['liq_main']、row['liq_pools']。"""
    if row is None:
        return row
    row["liq_main"] = row.get("liq")
    total, n = sum_pools(pairs, token, chain)
    row["liq_pools"] = n
    if _ENABLED and total is not None:
        row["liq"] = float(total)
    return row


def pools_suffix(row: Optional[dict]) -> str:
    """TG 展示：合计且 >1 池时附「(N池)」。"""
    if not _ENABLED or not row:
        return ""
    try:
        n = int(row.get("liq_pools") or 0)
    except Exception:
        n = 0
    return f"({n}池)" if n > 1 else ""
