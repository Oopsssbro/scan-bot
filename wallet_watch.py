"""【聪明钱】白名单钱包买入监控（独立轻量进程 scan-bot-walletwatch.service）。

Kyxos 批准（memeboss 转达，2026-11-03）：盯白名单钱包买入新币 → 只推 Telegram【聪明钱】；
永不推 Susie。链：solana | base | rh（小写枚举；RH 与 Base 都是 0x，只靠 chain 字段区分，永不标 eth）。

数据源：只用免费公共 RPC（无 key）+ DexScreener 免费接口（价格/符号/同名盘）。零 AI、零 GMGN。
  Solana : getSignaturesForAddress(until=游标) → 新签名 getTransaction(jsonParsed, v0)
           买入 = 该钱包某 mint 余额增加 且 同笔花出 SOL/wSOL/USDC/USDT
  Base/RH: eth_getLogs Transfer，topic2 = 白名单地址（转入），记最后区块；
           只认 tx.from == 钱包本人（排除空投/别人转入），花费 = tx.value + 回执里该钱包转出的主流币
首次运行：只把游标设到最新，不推历史。
规则：白名单 <5 个 → 单钱包买入即推；≥5 个 → 窗口内（默认 6h）≥2 个不同白名单钱包买同一币才推。
去重：同链同 CA 推过后 dedupe_hours 内不再推。

与 smart_money.py（主扫推送时加分打标、不触发推送）是两回事。
"""
from __future__ import annotations

import argparse
import fcntl
import html
import json
import logging
import os
import signal
import sys
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

log = logging.getLogger("scan-bot.wallet_watch")

BASE_DIR = Path(__file__).resolve().parent
BJ_TZ = timezone(timedelta(hours=8))
TRACK = "聪明钱"
TRACK_TAG = "【聪明钱】"
TRACK_TAG_RESONANCE = "【聪明钱·共振】"
TEST_TAG = "【聪明钱·测试】"

CHAINS = ("solana", "base", "rh")
CHAIN_ALIASES = {
    "solana": "solana", "sol": "solana", "solana-mainnet": "solana", "mainnet-beta": "solana",
    "base": "base", "base-mainnet": "base", "basechain": "base",
    "rh": "rh", "robinhood": "rh", "robinhood-chain": "rh", "robinhood_chain": "rh", "rh-chain": "rh",
}
CHAIN_LABEL = {"solana": "Solana", "base": "Base", "rh": "RH"}
DEX_PATH = {"solana": "solana", "base": "base", "rh": "robinhood"}  # DexScreener chainId

WSOL = "So11111111111111111111111111111111111111112"
SOL_STABLES = {
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USDC",
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": "USDT",
}
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
LAMPORTS = 1_000_000_000

DEFAULT_MAJORS = {
    "solana": [
        WSOL,
        "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
        "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
        "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So",   # mSOL
        "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn",  # JitoSOL
        "bSo13r4TkiE4KumL71LsHTPpL2euBYLFx6h9HP3piy1",   # bSOL
        "jupSoLaHXQiZZTSfEWMTRRgpnyFm8f6sZdosWBjx93v",   # JupSOL
        "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh",  # WBTC (wormhole)
        "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij",   # cbBTC
        "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN",   # JUP
        "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs",  # WETH (wormhole)
    ],
    "base": [
        "0x4200000000000000000000000000000000000006",  # WETH
        "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",  # USDC
        "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca",  # USDbC
        "0xfde4c96c8593536e31f229ea8f37b2ada2699bb2",  # USDT
        "0x50c5725949a6f0c72e6c4a641f24049a917db0cb",  # DAI
        "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf",  # cbBTC
        "0x2ae3f1ec7f1f5012cfeab0185bfc7aa3cf0dec22",  # cbETH
        "0xc1cba3fcea344f92d9239c08c0568f6f2f0ee452",  # wstETH
        "0x0555e30da8f98308edb960aa94c0db47230d2b9c",  # WBTC
        "0x0000000000000000000000000000000000000000",
    ],
    "rh": [
        "0x0bd7d308f8e1639fab988df18a8011f41eacad73",  # WETH
        "0x5fc5360d0400a0fd4f2af552add042d716f1d168",  # USDG
        "0x0000000000000000000000000000000000000000",
    ],
}
# EVM "spend" assets (outgoing from wallet in the same tx counts as paying)
DEFAULT_EVM_SPEND = {
    "base": {
        "0x4200000000000000000000000000000000000006": ("WETH", 18),
        "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": ("USDC", 6),
        "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca": ("USDbC", 6),
        "0xfde4c96c8593536e31f229ea8f37b2ada2699bb2": ("USDT", 6),
    },
    "rh": {
        "0x0bd7d308f8e1639fab988df18a8011f41eacad73": ("WETH", 18),
        "0x5fc5360d0400a0fd4f2af552add042d716f1d168": ("USDG", 6),
    },
}

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "whitelist_path": "state/smart_whitelist.json",
    "seen_path": "state/wallet_watch_state.json",
    "stats_path": "state/wallet_watch_stats.json",
    "heartbeat_path": "wallet_watch_heartbeat",
    "solana_interval_s": 60,
    "evm_interval_s": 15,
    "rpc_min_interval_s": 1.2,        # ≤0.83 req/s（实测公共 Solana getTransaction ~2 req/s 即 429）
    "rpc_max_retries": 4,
    "max_sigs_per_wallet": 25,        # 每钱包每轮最多取新签名
    "max_tx_per_wallet": 12,          # 每钱包每轮最多 getTransaction
    "max_tx_version": 1,              # Solana getTransaction maxSupportedTransactionVersion（链上已有 v1 交易）
    "evm_max_block_range": 1500,
    "evm_max_catchup_blocks": 3000,   # 掉线太久：只回看这么多块
    "min_sol_spent": 0.01,
    "min_stable_spent": 1.0,
    "dedupe_hours": 720,              # 同 CA 30 天不重推
    "multi_wallet_min_whitelist": 5,  # 名单 ≥ 此数 → 需多钱包共振
    "multi_wallet_min_buyers": 2,
    "multi_wallet_window_h": 6,
    "push_susie": False,
    "same_name_peers": True,
    "max_pushes_per_hour": 20,
    "solana_rpc": "",
    "base_rpc": "https://base-rpc.publicnode.com",
    "rh_rpc": "https://rpc.mainnet.chain.robinhood.com",
    "majors": {},                     # extra per-chain excludes, merged with DEFAULT_MAJORS
    # --- 自动候选 / 晋升（默认只写候选文件，不进生产白名单）---
    "auto_refresh_hours": 12,         # 多久从 smart_wallets.json 刷新一次候选
    "auto_path": "state/smart_whitelist.auto.json",
    "auto_min_hits": 3,
    "auto_min_score": 3.0,
    "auto_max_candidates": 50,
    "auto_prefer_clusters": True,     # 每 winners 簇只取 1 个最高分
    "auto_promote_enabled": False,    # True 才把新地址追加进 whitelist_path
    # --- Telegram 远程指令（挂在本进程，省内存）---
    "tg_commands": True,
    "tg_poll_s": 4,
}


# ---------------------------------------------------------------- config / whitelist

def cfg_of(root: Optional[dict]) -> dict:
    out = dict(DEFAULTS)
    out.update((root or {}).get("wallet_watch") or {})
    return out


def enabled(root: Optional[dict]) -> bool:
    return bool(cfg_of(root).get("enabled"))


def normalize_chain(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if not s or s in ("eth", "ethereum", "mainnet", "evm"):
        return None
    return CHAIN_ALIASES.get(s)


def _resolve(p: str) -> Path:
    path = Path(p)
    return path if path.is_absolute() else BASE_DIR / path


def _is_evm(addr: str) -> bool:
    return len(addr) == 42 and addr[:2].lower() == "0x" and all(c in "0123456789abcdefABCDEF" for c in addr[2:])


def load_whitelist(path: Path) -> List[dict]:
    """[{address, chain, label, winrate?, trades?, notes?}] or {wallets:[...]}."""
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning("wallet_watch: whitelist load failed %s: %s", path, e)
        return []
    items = (raw.get("wallets") or raw.get("whitelist") or raw.get("addresses") or []) if isinstance(raw, dict) \
        else raw if isinstance(raw, list) else []
    out: List[dict] = []
    keys: Set[str] = set()
    for i, row in enumerate(items):
        if not isinstance(row, dict):
            continue
        addr = str(row.get("address") or row.get("wallet") or "").strip()
        chain = normalize_chain(row.get("chain"))
        if not addr or not chain:
            log.warning("wallet_watch: skip row#%s invalid address/chain=%r", i, row.get("chain"))
            continue
        if chain in ("base", "rh"):
            if not addr.lower().startswith("0x"):
                addr = "0x" + addr
            if not _is_evm(addr):
                log.warning("wallet_watch: skip row#%s bad EVM address for %s", i, chain)
                continue
            addr = addr.lower()
        elif not (32 <= len(addr) <= 44):
            log.warning("wallet_watch: skip row#%s bad Solana address", i)
            continue
        key = f"{chain}:{addr}"
        if key in keys:
            continue
        keys.add(key)
        e = {"address": addr, "chain": chain,
             "label": str(row.get("label") or row.get("name") or "").strip() or addr[:8]}
        for k, conv in (("winrate", float), ("trades", int)):
            if row.get(k) is not None:
                try:
                    e[k] = conv(row[k])
                except Exception:
                    pass
        notes = row.get("notes") or row.get("note") or row.get("remark")
        if notes:
            e["notes"] = str(notes).strip()
        out.append(e)
    return out


def majors_for(cfg: dict, chain: str) -> Set[str]:
    extra = ((cfg.get("majors") or {}).get(chain)) or []
    vals = list(DEFAULT_MAJORS.get(chain, [])) + list(extra)
    return {v if chain == "solana" else v.lower() for v in vals}


# ---------------------------------------------------------------- state / dedupe / threshold

def load_state(path: Path) -> dict:
    st: dict = {}
    if path.exists():
        try:
            st = json.loads(path.read_text(encoding="utf-8")) or {}
        except Exception as e:
            log.warning("wallet_watch: state load failed: %s", e)
    for k in ("alerts", "buys", "sol_cursor", "evm_block"):
        if not isinstance(st.get(k), dict):
            st[k] = {}
    return st


def save_state(st: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def token_key(chain: str, ca: str) -> str:
    c = (ca or "").strip()
    if chain in ("base", "rh"):
        c = c.lower()
    return f"{chain}:{c}"


def already_alerted(st: dict, chain: str, ca: str, *, now: float, dedupe_hours: float) -> bool:
    ts = float((st.get("alerts") or {}).get(token_key(chain, ca)) or 0)
    if ts <= 0:
        return False
    if dedupe_hours <= 0:
        return True
    return now - ts < dedupe_hours * 3600.0


def mark_alerted(st: dict, chain: str, ca: str, *, now: float) -> None:
    st.setdefault("alerts", {})[token_key(chain, ca)] = float(now)


def record_buy(st: dict, chain: str, ca: str, wallet: str, buy: dict, *, now: float, window_h: float) -> List[dict]:
    """Record a whitelist buy; return distinct buyers within window (newest buy per wallet)."""
    k = token_key(chain, ca)
    rec = st.setdefault("buys", {}).setdefault(k, {})
    rec[wallet] = {kk: buy.get(kk) for kk in ("ts", "tx", "amount", "sol_spent", "stable_spent",
                                                 "eth_spent", "spend_sym") if buy.get(kk) is not None}
    rec[wallet]["seen"] = now
    cutoff = now - window_h * 3600.0
    for w in [w for w, v in rec.items() if float((v or {}).get("seen") or 0) < cutoff]:
        rec.pop(w, None)
    return [dict(v, wallet=w) for w, v in rec.items()]


def required_buyers(wl_size: int, cfg: dict) -> int:
    if wl_size >= int(cfg.get("multi_wallet_min_whitelist") or 5):
        return max(1, int(cfg.get("multi_wallet_min_buyers") or 2))
    return 1


def prune_state(st: dict, *, now: float, cfg: dict) -> None:
    keep_alert = max(float(cfg.get("dedupe_hours") or 720), 24.0) * 3600.0
    st["alerts"] = {k: v for k, v in (st.get("alerts") or {}).items() if now - float(v or 0) < keep_alert}
    keep_buy = float(cfg.get("multi_wallet_window_h") or 6) * 3600.0
    buys = {}
    for k, rec in (st.get("buys") or {}).items():
        rec2 = {w: v for w, v in (rec or {}).items() if now - float((v or {}).get("seen") or 0) < keep_buy}
        if rec2:
            buys[k] = rec2
    st["buys"] = buys


# ---------------------------------------------------------------- RPC client (rate limited, 429 backoff)

class RpcError(Exception):
    pass


class RpcClient:
    """JSON-RPC over requests with a global min interval and 429/5xx backoff. Counts calls for stats."""

    def __init__(self, session: Any = None, *, min_interval: float = 0.4, max_retries: int = 4,
                 timeout: float = 20.0, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time):
        if session is None:
            import requests
            session = requests.Session()
            session.headers.update({"User-Agent": "scan-bot-walletwatch/1.0", "Content-Type": "application/json"})
        self.s = session
        self.min_interval = float(min_interval)
        self.max_retries = int(max_retries)
        self.timeout = timeout
        self.sleep = sleep
        self.clock = clock
        self._last = 0.0
        self.calls: deque = deque()     # timestamps of HTTP attempts
        self.n429 = 0
        self.errors = 0
        self._id = 0

    def _pace(self) -> None:
        wait = self._last + self.min_interval - self.clock()
        if wait > 0:
            self.sleep(wait)
        self._last = self.clock()
        self.calls.append(self._last)
        cutoff = self._last - 3600
        while self.calls and self.calls[0] < cutoff:
            self.calls.popleft()

    def rate(self, window_s: float = 600.0) -> int:
        cutoff = self.clock() - window_s
        return sum(1 for t in self.calls if t >= cutoff)

    def call(self, url: str, method: str, params: list) -> Any:
        backoff = 2.0
        last = ""
        for attempt in range(self.max_retries + 1):
            self._pace()
            self._id += 1
            try:
                r = self.s.post(url, json={"jsonrpc": "2.0", "id": self._id, "method": method, "params": params},
                                timeout=self.timeout)
            except Exception as e:
                last = f"net {type(e).__name__}"
                self.errors += 1
                self.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            if r.status_code == 429:
                self.n429 += 1
                ra = r.headers.get("Retry-After") if getattr(r, "headers", None) else None
                try:
                    wait = float(ra) if ra else backoff
                except Exception:
                    wait = backoff
                last = "429"
                log.warning("wallet_watch rpc 429 %s %s — sleep %.0fs", method, url.split("/")[2], wait)
                self.sleep(min(max(wait, 1.0), 60.0))
                backoff = min(backoff * 2, 60)
                continue
            if r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                self.errors += 1
                self.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            try:
                body = r.json()
            except Exception:
                raise RpcError(f"bad json HTTP {r.status_code}")
            if isinstance(body, dict) and body.get("error"):
                err = body["error"]
                msg = str(err.get("message") if isinstance(err, dict) else err)
                code = err.get("code") if isinstance(err, dict) else None
                if code in (-32005, 429) or "rate" in msg.lower() or "too many" in msg.lower():
                    self.n429 += 1
                    last = f"rpc rate {code}"
                    self.sleep(backoff)
                    backoff = min(backoff * 2, 60)
                    continue
                raise RpcError(f"{method}: {msg[:160]}")
            if r.status_code >= 400:
                raise RpcError(f"{method}: HTTP {r.status_code}")
            return (body or {}).get("result")
        self.errors += 1
        raise RpcError(f"{method}: retries exhausted ({last})")


# ---------------------------------------------------------------- Solana

def _ui(tb: dict) -> float:
    ta = (tb or {}).get("uiTokenAmount") or {}
    try:
        if ta.get("uiAmountString") is not None:
            return float(ta["uiAmountString"])
        if ta.get("uiAmount") is not None:
            return float(ta["uiAmount"])
        return int(ta.get("amount") or 0) / (10 ** int(ta.get("decimals") or 0))
    except Exception:
        return 0.0


def _account_keys(tx: dict) -> List[str]:
    msg = ((tx or {}).get("transaction") or {}).get("message") or {}
    keys = []
    for k in msg.get("accountKeys") or []:
        keys.append(k.get("pubkey") if isinstance(k, dict) else k)
    loaded = ((tx or {}).get("meta") or {}).get("loadedAddresses") or {}
    keys += list(loaded.get("writable") or []) + list(loaded.get("readonly") or [])
    return [str(k) for k in keys]


def parse_solana_buys(tx: dict, wallet: str, majors: Set[str], *, min_sol: float = 0.01,
                      min_stable: float = 1.0) -> List[dict]:
    """Return buys: wallet's non-major token balance up while it spends SOL/wSOL/USDC/USDT."""
    if not tx:
        return []
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return []
    deltas: Dict[str, float] = {}
    for side, sign in (("preTokenBalances", -1.0), ("postTokenBalances", 1.0)):
        for tb in meta.get(side) or []:
            if (tb or {}).get("owner") != wallet:
                continue
            m = tb.get("mint")
            if m:
                deltas[m] = deltas.get(m, 0.0) + sign * _ui(tb)
    sol_spent = 0.0
    keys = _account_keys(tx)
    if wallet in keys:
        i = keys.index(wallet)
        pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
        if i < len(pre) and i < len(post):
            sol_spent += (float(pre[i]) - float(post[i])) / LAMPORTS
    sol_spent += -deltas.get(WSOL, 0.0)  # wSOL decrease also counts
    stable_spent, stable_sym = 0.0, None
    for m, sym in SOL_STABLES.items():
        d = -deltas.get(m, 0.0)
        if d > stable_spent:
            stable_spent, stable_sym = d, sym
    paid = sol_spent >= min_sol or stable_spent >= min_stable
    if not paid:
        return []
    out = []
    for m, d in deltas.items():
        if d <= 0 or m in majors:
            continue
        out.append({
            "ca": m, "amount": d,
            "sol_spent": round(max(sol_spent, 0.0), 6),
            "stable_spent": round(stable_spent, 4) if stable_spent >= min_stable else 0.0,
            "spend_sym": "SOL" if sol_spent >= min_sol else stable_sym,
            "ts": tx.get("blockTime"),
        })
    return out


_TXV_RE = __import__("re").compile(r"version \((\d+)\) is not supported")


def get_solana_tx(rpc: "RpcClient", url: str, sig: str, cfg: dict, stats: dict) -> Optional[dict]:
    """getTransaction jsonParsed; auto-raise maxSupportedTransactionVersion if the RPC names a newer one."""
    ver = int(cfg.get("max_tx_version", 1))
    for _ in range(3):
        try:
            stats["rpc_sol"] = stats.get("rpc_sol", 0) + 1
            return rpc.call(url, "getTransaction", [sig, {
                "encoding": "jsonParsed", "maxSupportedTransactionVersion": ver, "commitment": "confirmed"}])
        except RpcError as e:
            m = _TXV_RE.search(str(e))
            if m and int(m.group(1)) > ver:
                ver = int(m.group(1))
                cfg["max_tx_version"] = ver
                continue
            log.warning("wallet_watch: getTransaction %s failed: %s", sig[:12], e)
            return None
    return None


def solana_poll_wallet(rpc: RpcClient, url: str, wallet: dict, st: dict, cfg: dict,
                       majors: Set[str], stats: dict) -> List[dict]:
    addr = wallet["address"]
    cursors = st.setdefault("sol_cursor", {})
    cur = cursors.get(addr)
    if not cur:
        res = rpc.call(url, "getSignaturesForAddress", [addr, {"limit": 1, "commitment": "confirmed"}]) or []
        stats["rpc_sol"] = stats.get("rpc_sol", 0) + 1
        cursors[addr] = res[0]["signature"] if res else "__none__"
        stats["cursor_init"] = stats.get("cursor_init", 0) + 1
        log.info("wallet_watch: init cursor %s %s → %s", wallet.get("label"), addr[:8],
                 (cursors[addr] or "")[:12])
        return []
    opts: dict = {"limit": int(cfg.get("max_sigs_per_wallet") or 25), "commitment": "confirmed"}
    if cur != "__none__":
        opts["until"] = cur
    sigs = rpc.call(url, "getSignaturesForAddress", [addr, opts]) or []
    stats["rpc_sol"] = stats.get("rpc_sol", 0) + 1
    if not sigs:
        return []
    cursors[addr] = sigs[0]["signature"]  # newest first
    good = [s for s in sigs if s.get("err") is None]
    stats["new_sigs"] = stats.get("new_sigs", 0) + len(good)
    cap = int(cfg.get("max_tx_per_wallet") or 15)
    if len(good) > cap:
        stats["sig_overflow"] = stats.get("sig_overflow", 0) + len(good) - cap
        good = good[:cap]   # newest cap only
    buys: List[dict] = []
    for s in reversed(good):  # oldest → newest
        tx = get_solana_tx(rpc, url, s["signature"], cfg, stats)
        if tx is None:
            continue
        for b in parse_solana_buys(tx, addr, majors, min_sol=float(cfg.get("min_sol_spent") or 0.01),
                                   min_stable=float(cfg.get("min_stable_spent") or 1.0)):
            b["tx"] = s["signature"]
            b["ts"] = b.get("ts") or s.get("blockTime")
            buys.append(b)
    return buys


# ---------------------------------------------------------------- EVM (Base / RH)

def pad_topic(addr: str) -> str:
    return "0x" + "0" * 24 + addr.lower()[2:]


def topic_addr(topic: str) -> str:
    return "0x" + (topic or "")[-40:].lower()


def _hex_int(x: Any) -> int:
    try:
        return int(str(x), 16)
    except Exception:
        return 0


def evm_incoming_candidates(logs: List[dict], wallets: Set[str], majors: Set[str]) -> List[dict]:
    out = []
    for lg in logs or []:
        t = lg.get("topics") or []
        if len(t) < 3 or (t[0] or "").lower() != TRANSFER_TOPIC:
            continue
        to = topic_addr(t[2])
        token = (lg.get("address") or "").lower()
        if to not in wallets or token in majors:
            continue
        out.append({"wallet": to, "ca": token, "raw": _hex_int(lg.get("data")),
                    "tx": lg.get("transactionHash"), "block": _hex_int(lg.get("blockNumber"))})
    return out


def evm_spend(tx: dict, receipt: dict, wallet: str, spend_assets: Dict[str, Tuple[str, int]]) -> dict:
    """tx.value (native ETH) + outgoing transfers of spend assets from wallet in the receipt."""
    eth = _hex_int((tx or {}).get("value")) / 1e18
    best_sym, best_amt, weth = None, 0.0, 0.0
    for lg in (receipt or {}).get("logs") or []:
        t = lg.get("topics") or []
        if len(t) < 3 or (t[0] or "").lower() != TRANSFER_TOPIC:
            continue
        if topic_addr(t[1]) != wallet:
            continue
        a = (lg.get("address") or "").lower()
        if a not in spend_assets:
            continue
        sym, dec = spend_assets[a]
        amt = _hex_int(lg.get("data")) / (10 ** dec)
        if sym == "WETH":
            weth += amt
        elif amt > best_amt:
            best_sym, best_amt = sym, amt
    return {"eth_spent": round(eth + weth, 8), "stable_spent": round(best_amt, 4),
            "spend_sym": "ETH" if eth + weth > 0 else best_sym}


def evm_poll_chain(rpc: RpcClient, url: str, chain: str, wallets: List[dict], st: dict, cfg: dict,
                   majors: Set[str], stats: dict, *, decimals_cache: Optional[dict] = None) -> List[Tuple[str, dict]]:
    if not wallets:
        return []
    key = f"rpc_{chain}"
    latest = _hex_int(rpc.call(url, "eth_blockNumber", []))
    stats[key] = stats.get(key, 0) + 1
    blocks = st.setdefault("evm_block", {})
    last = int(blocks.get(chain) or 0)
    if last <= 0:
        blocks[chain] = latest
        stats["cursor_init"] = stats.get("cursor_init", 0) + 1
        log.info("wallet_watch: init %s block cursor → %d", chain, latest)
        return []
    if latest <= last:
        return []
    start = last + 1
    if latest - start > int(cfg.get("evm_max_catchup_blocks") or 3000):
        start = latest - int(cfg.get("evm_max_catchup_blocks") or 3000)
    end = min(latest, start + int(cfg.get("evm_max_block_range") or 1500) - 1)
    wset = {w["address"] for w in wallets}
    logs = rpc.call(url, "eth_getLogs", [{
        "fromBlock": hex(start), "toBlock": hex(end),
        "topics": [TRANSFER_TOPIC, None, [pad_topic(a) for a in sorted(wset)]],
    }]) or []
    stats[key] += 1
    blocks[chain] = end
    cands = evm_incoming_candidates(logs, wset, majors)
    spend_assets = DEFAULT_EVM_SPEND.get(chain, {})
    dc = decimals_cache if decimals_cache is not None else {}
    out: List[Tuple[str, dict]] = []
    seen_tx: Set[Tuple[str, str]] = set()
    for c in cands:
        if (c["tx"], c["ca"]) in seen_tx:
            continue
        seen_tx.add((c["tx"], c["ca"]))
        try:
            tx = rpc.call(url, "eth_getTransactionByHash", [c["tx"]]) or {}
            stats[key] += 1
            if (tx.get("from") or "").lower() != c["wallet"]:
                continue  # airdrop / someone else's transfer
            rc = rpc.call(url, "eth_getTransactionReceipt", [c["tx"]]) or {}
            stats[key] += 1
            if _hex_int(rc.get("status")) != 1:
                continue
            sp = evm_spend(tx, rc, c["wallet"], spend_assets)
            if sp["eth_spent"] <= 0 and sp["stable_spent"] < float(cfg.get("min_stable_spent") or 1.0):
                continue
            if c["ca"] not in dc:
                d = rpc.call(url, "eth_call", [{"to": c["ca"], "data": "0x313ce567"}, "latest"])
                stats[key] += 1
                dc[c["ca"]] = _hex_int(d) if d and d != "0x" else 18
            amt = c["raw"] / (10 ** min(int(dc[c["ca"]]), 36))
            out.append((c["wallet"], {"ca": c["ca"], "amount": amt, "tx": c["tx"], "ts": None, **sp}))
        except RpcError as e:
            log.warning("wallet_watch: %s tx %s failed: %s", chain, str(c["tx"])[:12], e)
    return out


# ---------------------------------------------------------------- DexScreener enrichment (free)

class DexInfo:
    def __init__(self, session: Any = None, *, ttl: float = 300.0, clock: Callable[[], float] = time.time):
        if session is None:
            import requests
            session = requests.Session()
            session.headers.update({"User-Agent": "scan-bot-walletwatch/1.0"})
        self.s = session
        self.ttl = ttl
        self.clock = clock
        self._cache: Dict[str, Tuple[float, Any]] = {}
        self.calls = 0

    def _get(self, url: str) -> Any:
        hit = self._cache.get(url)
        if hit and self.clock() - hit[0] < self.ttl:
            return hit[1]
        try:
            self.calls += 1
            r = self.s.get(url, timeout=12)
            data = r.json() if r.status_code == 200 else None
        except Exception:
            data = None
        self._cache[url] = (self.clock(), data)
        return data

    def token(self, chain: str, ca: str) -> dict:
        data = self._get(f"https://api.dexscreener.com/tokens/v1/{DEX_PATH[chain]}/{ca}")
        pairs = data if isinstance(data, list) else (data or {}).get("pairs") or []
        pairs = [p for p in pairs if ((p.get("baseToken") or {}).get("address") or "").lower() == ca.lower()]
        if not pairs:
            return {}
        p = max(pairs, key=lambda x: float((x.get("liquidity") or {}).get("usd") or 0))
        liq = sum(float((x.get("liquidity") or {}).get("usd") or 0) for x in pairs)
        bt = p.get("baseToken") or {}
        return {"symbol": bt.get("symbol"), "name": bt.get("name"),
                "price": float(p.get("priceUsd") or 0) or None,
                "mc": p.get("marketCap") or p.get("fdv"), "liq": liq or None,
                "url": p.get("url"), "created": p.get("pairCreatedAt")}

    def native_price(self, chain: str) -> Optional[float]:
        if chain == "solana":
            t = self.token("solana", WSOL)
        else:
            t = self.token("base", "0x4200000000000000000000000000000000000006")  # ETH price
        return t.get("price") if t else None

    def peers(self, chain: str, symbol: str, ca: str, limit: int = 3) -> List[dict]:
        if not symbol:
            return []
        import urllib.parse
        data = self._get("https://api.dexscreener.com/latest/dex/search?q=" + urllib.parse.quote(symbol))
        seen, out = set(), []
        for p in (data or {}).get("pairs") or []:
            if (p.get("chainId") or "") != DEX_PATH[chain]:
                continue
            bt = p.get("baseToken") or {}
            a = bt.get("address") or ""
            if a.lower() == ca.lower() or a.lower() in seen:
                continue
            if (bt.get("symbol") or "").lower() != symbol.lower():
                continue
            seen.add(a.lower())
            out.append({"ca": a, "liq": (p.get("liquidity") or {}).get("usd"), "mc": p.get("marketCap") or p.get("fdv")})
        out.sort(key=lambda x: -float(x.get("liq") or 0))
        return out[:limit]


# ---------------------------------------------------------------- message

def _esc(s: Any) -> str:
    return html.escape("" if s is None else str(s), quote=False)


def _code(s: Any) -> str:
    return f"<code>{_esc(s)}</code>"


def fmt_usd(n: Any) -> str:
    try:
        n = float(n)
    except Exception:
        return "?"
    if n >= 1e6:
        return f"${n/1e6:.2f}M"
    if n >= 1e3:
        return f"${n/1e3:.1f}k"
    return f"${n:.0f}" if n >= 10 else f"${n:.2f}"


def fmt_amt(n: Any) -> str:
    try:
        n = float(n)
    except Exception:
        return "?"
    for div, suf in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if n >= div:
            return f"{n/div:.2f}{suf}"
    return f"{n:.4g}"


def fmt_winrate(w: Any) -> str:
    try:
        w = float(w)
    except Exception:
        return str(w)
    return f"{w:.0f}%" if w > 1 else f"{w*100:.0f}%"


def bj_time(ts: Optional[float]) -> str:
    return datetime.fromtimestamp(float(ts or time.time()), BJ_TZ).strftime("%m-%d %H:%M:%S")


def dex_url(chain: str, ca: str) -> str:
    return f"https://dexscreener.com/{DEX_PATH.get(chain, chain)}/{ca}"


def buy_usd(b: dict, native_px: Optional[float], token_px: Optional[float]) -> Optional[float]:
    usd = 0.0
    if b.get("sol_spent") and native_px:
        usd += float(b["sol_spent"]) * native_px
    if b.get("eth_spent") and native_px:
        usd += float(b["eth_spent"]) * native_px
    if b.get("stable_spent"):
        usd += float(b["stable_spent"])
    if usd > 0:
        return usd
    if b.get("amount") and token_px:
        return float(b["amount"]) * token_px
    return None


def build_message(hit: dict) -> str:
    """hit: chain, ca, info{symbol,name,mc,liq}, buyers[{label, address, winrate, trades, notes, amount, usd, native, ts}], peers.
    买家 ≥2 → 标题【聪明钱·共振】并加粗提示行；单买家 →【聪明钱】。"""
    chain = hit["chain"]
    ca = hit["ca"]
    info = hit.get("info") or {}
    buyers = hit.get("buyers") or []
    n = len(buyers)
    tag = TRACK_TAG_RESONANCE if n >= 2 else TRACK_TAG
    head_label = " + ".join(_esc(b.get("label")) for b in buyers[:4]) or "白名单"
    lines = [f"{tag} {head_label} · {CHAIN_LABEL.get(chain, chain)}"]
    if n >= 2:
        lines.append(f"⚡ <b>{n} 个白名单钱包同窗口买入</b>")
    if info.get("symbol"):
        nm = f"（{_esc(info.get('name'))}）" if info.get("name") and info.get("name") != info.get("symbol") else ""
        lines.append(f"${_esc(info['symbol'])}{nm}")
    lines.append(f"CA {_code(ca)}")
    for b in buyers:
        amt = []
        if b.get("usd"):
            amt.append(f"≈{fmt_usd(b['usd'])}")
        if b.get("native"):
            amt.append(_esc(b["native"]))
        if b.get("amount"):
            amt.append(f"{fmt_amt(b['amount'])} 枚")
        meta = []
        if b.get("winrate") is not None:
            meta.append(f"胜率 {fmt_winrate(b['winrate'])}")
        if b.get("trades") is not None:
            meta.append(f"{b['trades']} 笔")
        if b.get("notes"):
            meta.append(_esc(b["notes"]))
        lines.append(f"• {_esc(b.get('label'))} 买入 {' / '.join(amt) or '?'} · {bj_time(b.get('ts'))}（北京时间）")
        if meta:
            lines.append("  " + " · ".join(meta))
        lines.append(f"  钱包 {_code(b.get('address'))}")
    mkt = []
    if info.get("mc"):
        mkt.append(f"MC {fmt_usd(info['mc'])}")
    if info.get("liq"):
        mkt.append(f"流动性 {fmt_usd(info['liq'])}")
    if mkt:
        lines.append(" | ".join(mkt))
    peers = hit.get("peers") or []
    if peers:
        lines.append(f"同链同名 {len(peers)} 个：")
        for p in peers:
            lines.append(f"  {_code(p['ca'])} 流动性 {fmt_usd(p.get('liq'))}")
    lines.append(f'<a href="{_esc(dex_url(chain, ca))}">DexScreener</a>')
    return "\n".join(lines)


def build_test_message(n_wallets: int, chains: Iterable[str]) -> str:
    now = bj_time(time.time())
    return "\n".join([
        f"{TEST_TAG} 链路测试，不是真实代币信号",
        f"白名单 {n_wallets} 个钱包 · 链 {'/'.join(CHAIN_LABEL.get(c, c) for c in chains) or '-'}",
        f"CA {_code('TEST-NOT-A-TOKEN')}",
        f"时间 {now}（北京时间）",
        "收到本条 = 【聪明钱】推送通道正常，之后白名单钱包买入新币会单独推送。",
    ])


# ---------------------------------------------------------------- whitelist mutate / auto candidates / TG cmds

def save_whitelist(rows: List[dict], path: Path) -> None:
    """Atomic write production/auto whitelist JSON (list of {address,chain,label,...})."""
    path.parent.mkdir(parents=True, exist_ok=True)
    slim = []
    for r in rows:
        e = {"address": r["address"], "chain": r["chain"], "label": r.get("label") or r["address"][:8]}
        for k in ("winrate", "trades", "notes"):
            if r.get(k) is not None:
                e[k] = r[k]
        slim.append(e)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(slim, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def whitelist_index(rows: List[dict]) -> Dict[str, int]:
    """address(lower for evm) → index; solana case-sensitive as stored."""
    out = {}
    for i, r in enumerate(rows):
        a = r["address"]
        key = a.lower() if r.get("chain") in ("base", "rh") else a
        out[key] = i
    return out


def add_to_whitelist(path: Path, *, address: str, chain: str, label: str = "",
                     notes: str = "") -> Tuple[bool, str, List[dict]]:
    chain_n = normalize_chain(chain)
    if not chain_n:
        return False, "链必须是 solana / base / rh（不要写 eth）", []
    addr = address.strip()
    if chain_n in ("base", "rh"):
        if not addr.lower().startswith("0x"):
            addr = "0x" + addr
        if not _is_evm(addr):
            return False, "EVM 地址格式不对", []
        addr = addr.lower()
    elif not (32 <= len(addr) <= 44):
        return False, "Solana 地址长度不对", []
    rows = load_whitelist(path)
    idx = whitelist_index(rows)
    key = addr.lower() if chain_n in ("base", "rh") else addr
    if key in idx:
        return False, f"已在白名单：{rows[idx[key]].get('label')}", rows
    rows.append({"address": addr, "chain": chain_n, "label": (label or addr[:8]).strip(),
                 **({"notes": notes} if notes else {})})
    save_whitelist(rows, path)
    return True, f"已加入 {rows[-1]['label']}（{chain_n}）", rows


def remove_from_whitelist(path: Path, address: str) -> Tuple[bool, str, List[dict]]:
    addr = address.strip()
    rows = load_whitelist(path)
    if not rows:
        return False, "白名单是空的", rows
    keep, removed = [], None
    for r in rows:
        a = r["address"]
        if a == addr or a.lower() == addr.lower():
            removed = r
            continue
        keep.append(r)
    if not removed:
        return False, "名单里没有这个地址", rows
    save_whitelist(keep, path)
    return True, f"已移除 {removed.get('label')}（{removed.get('chain')}）", keep


def build_auto_candidates(smart_wallets: dict, cfg: dict, *, now: Optional[float] = None) -> List[dict]:
    """从 smart_wallets.json 结构筛候选；每簇至多 1 个（auto_prefer_clusters）。"""
    now = now or time.time()
    min_hits = int(cfg.get("auto_min_hits") or 3)
    min_score = float(cfg.get("auto_min_score") or 3.0)
    prefer = bool(cfg.get("auto_prefer_clusters", True))
    lim = int(cfg.get("auto_max_candidates") or 50)
    # lazy import to keep module light if smart_money missing
    try:
        import smart_money as sm
        cluster_key = sm.cluster_key
    except Exception:
        def cluster_key(w):  # type: ignore
            return "|".join(sorted(w.get("winners") or []))

    ranked = []
    for addr, w in (smart_wallets or {}).items():
        if not isinstance(w, dict):
            continue
        hits = int(w.get("hits") or 0)
        losses = int(w.get("losses") or 0)
        score = float(w.get("score") or 0)
        if hits < min_hits or score < min_score:
            continue
        ranked.append((addr, w, hits, losses, score))
    ranked.sort(key=lambda x: (-x[4], -x[2], -float(x[1].get("last_hit_ts") or 0)))
    seen_ck, out = set(), []
    for addr, w, hits, losses, score in ranked:
        ck = cluster_key(w) or addr
        if prefer and ck in seen_ck:
            continue
        seen_ck.add(ck)
        tot = hits + losses
        wr = round(100.0 * hits / tot, 1) if tot else None
        winners = ",".join((w.get("winners") or [])[:5])
        out.append({
            "address": addr, "chain": "solana",
            "label": f"SW-h{hits}",
            "winrate": wr, "trades": tot or hits,
            "notes": f"auto; score={score}; hits={hits}/{losses}; winners={winners}; ck={ck[:40]}",
        })
        if len(out) >= lim:
            break
    return out


def refresh_auto_from_smart(cfg: dict, *, now: Optional[float] = None) -> dict:
    """读 smart_wallets.json → 写 auto_path；可选晋升进生产白名单。"""
    now = now or time.time()
    sw_path = BASE_DIR / "smart_wallets.json"
    auto_path = _resolve(str(cfg.get("auto_path") or DEFAULTS["auto_path"]))
    wl_path = _resolve(str(cfg.get("whitelist_path") or DEFAULTS["whitelist_path"]))
    if not sw_path.exists():
        return {"ok": False, "error": "no smart_wallets.json", "pending": 0, "promoted": 0}
    try:
        raw = json.loads(sw_path.read_text(encoding="utf-8")) or {}
    except Exception as e:
        return {"ok": False, "error": str(e)[:80], "pending": 0, "promoted": 0}
    cands = build_auto_candidates(raw if isinstance(raw, dict) else {}, cfg, now=now)
    save_whitelist(cands, auto_path)
    promoted = 0
    if cfg.get("auto_promote_enabled"):
        have = whitelist_index(load_whitelist(wl_path))
        rows = load_whitelist(wl_path)
        for c in cands:
            key = c["address"]
            if key in have:
                continue
            rows.append(c)
            have[key] = len(rows) - 1
            promoted += 1
        if promoted:
            save_whitelist(rows, wl_path)
            log.info("wallet_watch: auto_promote +%d → %s", promoted, wl_path.name)
    else:
        log.info("wallet_watch: auto candidates refreshed n=%d (promote=off)", len(cands))
    return {"ok": True, "pending": len(cands), "promoted": promoted, "path": str(auto_path)}


def parse_tg_command(text: str) -> Optional[Tuple[str, List[str]]]:
    """Return (cmd, args) for /status /wallets /watch /unwatch; else None."""
    if not text:
        return None
    t = text.strip()
    if t.startswith("/"):
        # drop @botname
        first, *rest = t.split()
        cmd = first[1:].split("@", 1)[0].lower()
        if cmd in ("status", "wallets", "watch", "unwatch", "help", "start"):
            return cmd, rest
    return None


def format_status_reply(cfg: dict, watcher: "Watcher") -> str:
    snap = watcher.stats_snapshot()
    started = float(snap.get("started") or time.time())
    up_m = int((time.time() - started) / 60)
    panel = {}
    try:
        panel = json.loads((_resolve("state/tg_ops_panel.json")).read_text(encoding="utf-8")) or {}
    except Exception:
        pass
    hdr = panel.get("header") or {}
    last = snap.get("last_push") or {}
    lines = [
        "【聪明钱·状态】",
        f"walletwatch 已运行 {up_m} 分 · 白名单 {snap.get('wallets', 0)} 个（门槛 ≥{snap.get('need_buyers', 1)}）",
        f"RPC 近10分 {snap.get('rpc_10m', 0)} 次 · 429 {snap.get('rpc_429', 0)} · 命中 {snap.get('hits', 0)} · 推送 {snap.get('pushed', 0)}",
        f"扫描累计 {hdr.get('total_rounds', '?')} 轮 · 今日推送 {hdr.get('push_today', '?')} 条（北京日）",
    ]
    if snap.get("pending_candidates") is not None:
        lines.append(f"候选待确认 {snap.get('pending_candidates')}（auto_promote={'开' if cfg.get('auto_promote_enabled') else '关'}）")
    if last:
        lines.append(f"最近买入推送 {CHAIN_LABEL.get(last.get('chain'), last.get('chain'))} {_code(last.get('ca'))}")
    else:
        lines.append("最近买入推送：暂无")
    # sibling services (best-effort, no secrets)
    for unit, label in (("scan-bot-scanner", "scanner"), ("scan-bot-xheat", "x_heat"),
                        ("scan-bot-walletwatch", "walletwatch")):
        try:
            import subprocess
            r = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=2)
            st = (r.stdout or "").strip() or "?"
        except Exception:
            st = "?"
        lines.append(f"· {label}: {st}")
    return "\n".join(lines)


def format_wallets_reply(rows: List[dict]) -> str:
    by = {c: [r for r in rows if r.get("chain") == c] for c in CHAINS}
    lines = [f"【聪明钱·名单】共 {len(rows)} 个"]
    for c in CHAINS:
        xs = by[c]
        lines.append(f"{CHAIN_LABEL[c]} {len(xs)}")
        for r in xs[:40]:
            lines.append(f"· {r.get('label')}  {_code(r.get('address'))}")
        if len(xs) > 40:
            lines.append(f"· …还有 {len(xs)-40} 个")
    return "\n".join(lines)


def handle_tg_command(cmd: str, args: List[str], *, cfg: dict, watcher: "Watcher",
                      reply: Callable[[str], bool]) -> bool:
    path = _resolve(str(cfg.get("whitelist_path") or DEFAULTS["whitelist_path"]))
    if cmd in ("help", "start"):
        return reply("指令：/status  /wallets  /watch <链> <地址> [备注名]  /unwatch <地址>\n链：solana | base | rh")
    if cmd == "status":
        return reply(format_status_reply(cfg, watcher))
    if cmd == "wallets":
        return reply(format_wallets_reply(watcher.wallets))
    if cmd == "watch":
        if len(args) < 2:
            return reply("用法：/watch solana|base|rh <地址> [备注名]")
        chain, addr, *lab = args
        ok, msg, rows = add_to_whitelist(path, address=addr, chain=chain, label=" ".join(lab))
        if ok:
            watcher.wallets = rows
        return reply(("✅ " if ok else "❌ ") + msg)
    if cmd == "unwatch":
        if not args:
            return reply("用法：/unwatch <地址>")
        ok, msg, rows = remove_from_whitelist(path, args[0])
        if ok:
            watcher.wallets = rows
        return reply(("✅ " if ok else "❌ ") + msg)
    return reply("未知指令，发 /help")


def poll_tg_commands(session: Any, token: str, chat_id: int, st: dict, *,
                     cfg: dict, watcher: "Watcher", reply: Callable[[str], bool]) -> int:
    """getUpdates（短轮询）；只处理白名单 chat_id。返回处理条数。"""
    offset = int(st.get("tg_offset") or 0)
    try:
        r = session.get(
            f"https://api.telegram.org/BOT_TOKEN/",
            params={"offset": offset, "timeout": 0, "allowed_updates": json.dumps(["message"])},
            timeout=12,
        )
        body = r.json() if r.status_code == 200 else {}
    except Exception as e:
        log.warning("wallet_watch: getUpdates failed: %s", e)
        return 0
    if not body.get("ok"):
        return 0
    n = 0
    for u in body.get("result") or []:
        st["tg_offset"] = int(u["update_id"]) + 1
        msg = u.get("message") or u.get("edited_message") or {}
        chat = (msg.get("chat") or {}).get("id")
        if int(chat or 0) != int(chat_id):
            # 拒绝未知会话：不回复内容，只推进 offset
            continue
        parsed = parse_tg_command(msg.get("text") or "")
        if not parsed:
            continue
        try:
            handle_tg_command(parsed[0], parsed[1], cfg=cfg, watcher=watcher, reply=reply)
            n += 1
        except Exception as e:
            log.warning("wallet_watch: cmd failed: %s", e)
            try:
                reply(f"指令异常：{type(e).__name__}")
            except Exception:
                pass
    return n



# ---------------------------------------------------------------- watcher

class Watcher:
    def __init__(self, root_cfg: dict, *, rpc: Optional[RpcClient] = None, dex: Optional[DexInfo] = None,
                 send: Optional[Callable[[str, str], bool]] = None, clock: Callable[[], float] = time.time):
        self.root = root_cfg or {}
        self.cfg = cfg_of(self.root)
        self.clock = clock
        self.rpc = rpc or RpcClient(min_interval=float(self.cfg["rpc_min_interval_s"]),
                                    max_retries=int(self.cfg["rpc_max_retries"]))
        self.dex = dex or DexInfo()
        self.send = send  # send(text, ca) -> bool
        self.state_path = _resolve(str(self.cfg["seen_path"]))
        self.st = load_state(self.state_path)
        self.wallets: List[dict] = load_whitelist(_resolve(str(self.cfg["whitelist_path"])))
        self.next_due = {c: 0.0 for c in CHAINS}
        self.decimals: dict = {}
        self.pushes: deque = deque()
        self.stats: Dict[str, Any] = {"started": clock(), "pushed": 0, "hits": 0, "dedupe": 0,
                                      "below_threshold": 0, "cycles": 0, "errors": 0}

    def reload(self, root_cfg: dict) -> None:
        self.root = root_cfg or {}
        self.cfg = cfg_of(self.root)
        self.wallets = load_whitelist(_resolve(str(self.cfg["whitelist_path"])))

    def by_chain(self, chain: str) -> List[dict]:
        return [w for w in self.wallets if w["chain"] == chain]

    def rpc_url(self, chain: str) -> str:
        if chain == "solana":
            return str(self.cfg.get("solana_rpc") or self.root.get("solana_rpc") or "https://api.mainnet-beta.solana.com")
        return str(self.cfg.get(f"{chain}_rpc") or DEFAULTS[f"{chain}_rpc"])

    def poll_chain(self, chain: str) -> List[Tuple[dict, dict]]:
        ws = self.by_chain(chain)
        if not ws:
            return []   # zero calls
        url = self.rpc_url(chain)
        majors = majors_for(self.cfg, chain)
        out: List[Tuple[dict, dict]] = []
        if chain == "solana":
            for w in ws:
                try:
                    for b in solana_poll_wallet(self.rpc, url, w, self.st, self.cfg, majors, self.stats):
                        out.append((w, b))
                except RpcError as e:
                    self.stats["errors"] += 1
                    log.warning("wallet_watch: solana %s poll failed: %s", w.get("label"), e)
        else:
            idx = {w["address"]: w for w in ws}
            try:
                for addr, b in evm_poll_chain(self.rpc, url, chain, ws, self.st, self.cfg, majors, self.stats,
                                              decimals_cache=self.decimals):
                    if addr in idx:
                        out.append((idx[addr], b))
            except RpcError as e:
                self.stats["errors"] += 1
                log.warning("wallet_watch: %s poll failed: %s", chain, e)
        return out

    def handle(self, chain: str, wallet: dict, buy: dict) -> bool:
        now = self.clock()
        ca = buy["ca"]
        self.stats["hits"] += 1
        log.info("wallet_watch BUY %s %s %s amt=%s sol=%s eth=%s stable=%s tx=%s", chain, wallet.get("label"),
                 ca, buy.get("amount"), buy.get("sol_spent"), buy.get("eth_spent"), buy.get("stable_spent"),
                 str(buy.get("tx"))[:16])
        if already_alerted(self.st, chain, ca, now=now, dedupe_hours=float(self.cfg["dedupe_hours"])):
            self.stats["dedupe"] += 1
            return False
        buyers = record_buy(self.st, chain, ca, wallet["address"], buy, now=now,
                            window_h=float(self.cfg["multi_wallet_window_h"]))
        need = required_buyers(len(self.wallets), self.cfg)
        if len(buyers) < need:
            self.stats["below_threshold"] += 1
            log.info("wallet_watch: %s %s buyers %d < %d — wait", chain, ca[:12], len(buyers), need)
            return False
        cutoff = now - 3600
        while self.pushes and self.pushes[0] < cutoff:
            self.pushes.popleft()
        if len(self.pushes) >= int(self.cfg["max_pushes_per_hour"]):
            log.warning("wallet_watch: hourly push cap hit, skip %s", ca[:12])
            return False
        msg = self.compose(chain, ca, buyers)
        ok = bool(self.send(msg, ca)) if self.send else True
        # mark even on queued failure: reliab outbox retries; avoids duplicate alerts
        mark_alerted(self.st, chain, ca, now=now)
        self.pushes.append(now)
        if ok:
            self.stats["pushed"] += 1
            self.stats["last_push"] = {"ts": now, "chain": chain, "ca": ca}
        return ok

    def compose(self, chain: str, ca: str, buyers: List[dict]) -> str:
        info, native_px, peers = {}, None, []
        try:
            info = self.dex.token(chain, ca)
            native_px = self.dex.native_price(chain)
            if self.cfg.get("same_name_peers") and info.get("symbol"):
                peers = self.dex.peers(chain, info["symbol"], ca)
        except Exception as e:
            log.warning("wallet_watch: dex enrich failed: %s", e)
        wl = {w["address"]: w for w in self.wallets}
        rows = []
        for b in buyers:
            w = wl.get(b["wallet"], {})
            native = None
            if b.get("sol_spent"):
                native = f"{float(b['sol_spent']):.3g} SOL"
            elif b.get("eth_spent"):
                native = f"{float(b['eth_spent']):.4g} ETH"
            elif b.get("stable_spent"):
                native = f"{float(b['stable_spent']):.2f} {b.get('spend_sym') or 'USD'}"
            rows.append({"label": w.get("label") or b["wallet"][:8], "address": b["wallet"],
                         "winrate": w.get("winrate"), "trades": w.get("trades"), "notes": w.get("notes"),
                         "amount": b.get("amount"), "native": native,
                         "usd": buy_usd(b, native_px, (info or {}).get("price")),
                         "ts": b.get("ts") or b.get("seen")})
        return build_message({"chain": chain, "ca": ca, "info": info, "buyers": rows, "peers": peers})

    def tick(self) -> int:
        """Run due chain polls once; return pushes."""
        now = self.clock()
        pushed = 0
        for chain in CHAINS:
            if now < self.next_due[chain]:
                continue
            iv = float(self.cfg["solana_interval_s"] if chain == "solana" else self.cfg["evm_interval_s"])
            self.next_due[chain] = now + iv
            for w, b in self.poll_chain(chain):
                if self.handle(chain, w, b):
                    pushed += 1
        self.stats["cycles"] += 1
        prune_state(self.st, now=now, cfg=self.cfg)
        return pushed

    def stats_snapshot(self) -> dict:
        now = self.clock()
        by = {c: len(self.by_chain(c)) for c in CHAINS}
        return {
            "ts": now, "enabled": bool(self.cfg.get("enabled")), "wallets": len(self.wallets), "by_chain": by,
            "rpc_10m": self.rpc.rate(600), "rpc_1h": self.rpc.rate(3600), "rpc_429": self.rpc.n429,
            "dex_calls": self.dex.calls,
            **{k: self.stats.get(k) for k in ("pushed", "hits", "dedupe", "below_threshold", "cycles", "errors",
                                               "new_sigs", "sig_overflow", "cursor_init", "last_push", "started")},
            "need_buyers": required_buyers(len(self.wallets), self.cfg),
            "pending_candidates": self.stats.get("pending_candidates"),
            "auto_promote": bool(self.cfg.get("auto_promote_enabled")),
        }

    def save(self) -> None:
        save_state(self.st, self.state_path)
        p = _resolve(str(self.cfg["stats_path"]))
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.stats_snapshot(), ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)


# ---------------------------------------------------------------- telegram glue

class _TgHttp:
    """Minimal object satisfying reliab.tg_post_raw (needs .s session)."""

    def __init__(self):
        import requests
        self.s = requests.Session()

    def reset_session(self):
        import requests
        try:
            self.s.close()
        except Exception:
            pass
        self.s = requests.Session()


def make_sender(root_cfg: dict) -> Tuple[Callable[[str, str], bool], Callable[[str], Tuple[bool, Optional[int]]]]:
    import reliab
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = int(((root_cfg or {}).get("telegram") or {}).get("chat_id") or 0)
    if not token or not chat_id:
        raise SystemExit("wallet_watch: TELEGRAM_BOT_TOKEN or telegram.chat_id missing")
    http = _TgHttp()

    def send(text: str, ca: str) -> bool:
        # 带 CA 预警：直接发送，不进运维面板（kind=alert, mint=ca）
        return reliab.send_telegram(http, token, chat_id, text, timeout=30.0,
                                    queue_meta={"proc": "wallet_watch", "kind": "alert", "mint": ca, "track": TRACK})

    def send_ex(text: str) -> Tuple[bool, Optional[int]]:
        return reliab.send_telegram_ex(http, token, chat_id, text, timeout=30.0, queue_on_fail=False,
                                       queue_meta={"proc": "wallet_watch", "kind": "alert", "track": TRACK})
    return send, send_ex


def load_root_cfg(path: Path) -> dict:
    import yaml
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _acquire_lock(path: Path):
    fh = open(path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        # 2026-11-04 72h：与 x_heat/scanner 一致，阻塞等锁，避免 Restart=always 崩循环
        print("wallet_watch: another instance holds the lock — waiting", file=sys.stderr)
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        print("wallet_watch: acquired lock after wait", file=sys.stderr)
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def run_loop(config_path: Path) -> int:
    lock = _acquire_lock(BASE_DIR / "wallet_watch.lock")  # noqa: F841
    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
    signal.signal(signal.SIGINT, lambda *_: stop.update(flag=True))
    root = load_root_cfg(config_path)
    send, send_ex = make_sender(root)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = int(((root or {}).get("telegram") or {}).get("chat_id") or 0)

    def reply(text: str) -> bool:
        ok, _ = send_ex(text)
        return bool(ok)

    w = Watcher(root, send=send)
    hb = _resolve(str(w.cfg["heartbeat_path"]))
    last_reload = time.time()
    last_save = 0.0
    last_auto = 0.0
    last_tg = 0.0
    import requests
    tg_sess = requests.Session()
    log.info("wallet_watch loop start: enabled=%s wallets=%d by_chain=%s tg_commands=%s",
             w.cfg.get("enabled"), len(w.wallets), {c: len(w.by_chain(c)) for c in CHAINS},
             bool(w.cfg.get("tg_commands", True)))
    # 启动先刷一次候选（不晋升）
    try:
        ar = refresh_auto_from_smart(w.cfg)
        if ar.get("ok"):
            w.stats["pending_candidates"] = ar.get("pending")
            last_auto = time.time()
    except Exception as e:
        log.warning("wallet_watch: initial auto refresh failed: %s", e)
    while not stop["flag"]:
        t0 = time.time()
        if t0 - last_reload > 60:
            try:
                w.reload(load_root_cfg(config_path))
            except Exception as e:
                log.warning("wallet_watch: reload failed: %s", e)
            last_reload = t0
        if w.cfg.get("enabled") and w.wallets:
            try:
                w.tick()
            except Exception as e:
                w.stats["errors"] += 1
                log.exception("wallet_watch: tick failed: %s", e)
        # 定时刷新 smart → auto 候选
        auto_iv = float(w.cfg.get("auto_refresh_hours") or 12) * 3600.0
        if auto_iv > 0 and t0 - last_auto >= auto_iv:
            try:
                ar = refresh_auto_from_smart(w.cfg)
                if ar.get("ok"):
                    w.stats["pending_candidates"] = ar.get("pending")
                    if ar.get("promoted"):
                        w.reload(load_root_cfg(config_path))
            except Exception as e:
                log.warning("wallet_watch: auto refresh failed: %s", e)
            last_auto = t0
        # TG 指令短轮询
        if w.cfg.get("tg_commands", True) and token and chat_id and t0 - last_tg >= float(w.cfg.get("tg_poll_s") or 4):
            try:
                poll_tg_commands(tg_sess, token, chat_id, w.st, cfg=w.cfg, watcher=w, reply=reply)
            except Exception as e:
                log.warning("wallet_watch: tg poll failed: %s", e)
            last_tg = t0
        if t0 - last_save > 30:
            try:
                w.save()
            except Exception as e:
                log.warning("wallet_watch: save failed: %s", e)
            last_save = t0
        try:
            hb.touch()
        except Exception:
            pass
        nxt = min(w.next_due.values()) if w.cfg.get("enabled") and w.wallets else t0 + 30
        sleep_for = max(1.0, min(float(w.cfg.get("tg_poll_s") or 4), nxt - time.time()))
        time.sleep(sleep_for)
    try:
        w.save()
    except Exception:
        pass
    log.info("wallet_watch loop stop")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="【聪明钱】白名单钱包买入监控")
    ap.add_argument("--config", default=str(BASE_DIR / "config.yaml"))
    ap.add_argument("--loop", action="store_true", help="run as service loop")
    ap.add_argument("--test-message", action="store_true", help="send one 【聪明钱·测试】 to Telegram")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    sys.path.insert(0, str(BASE_DIR))
    cfgp = Path(a.config)
    if a.loop:
        return run_loop(cfgp)
    root = load_root_cfg(cfgp)
    if a.test_message:
        _, send_ex = make_sender(root)
        wl = load_whitelist(_resolve(str(cfg_of(root)["whitelist_path"])))
        ok, mid = send_ex(build_test_message(len(wl), sorted({x["chain"] for x in wl})))
        print(json.dumps({"ok": ok, "message_id": mid}))
        return 0 if ok else 1
    wl = load_whitelist(_resolve(str(cfg_of(root)["whitelist_path"])))
    print(json.dumps({"enabled": enabled(root), "wallets": len(wl),
                      "by_chain": {c: sum(1 for x in wl if x["chain"] == c) for c in CHAINS}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
