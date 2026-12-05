"""Append-only JSONL feed of new scan targets for Muse/Lux read-only pull.

Zero Grok. Every public function swallows exceptions so the scan path
is never interrupted. Telegram / Susie behavior is untouched.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DIR = Path("/var/lib/scan-bot/lux-results")
TARGETS_NAME = "targets.jsonl"
STATUS_NAME = "status.json"
LOCK_NAME = ".lock"

_TARGET_FIELDS = (
    "contract_address",
    "chain",
    "discovered_at",
    "symbol",
    "name",
    "market_cap_usd",
    "liquidity_usd",
    "pair_address",
    "reason",
)

_EVM_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _truthy(v: Any) -> Optional[bool]:
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "on", "y"):
        return True
    if s in ("0", "false", "no", "off", "n", ""):
        return False
    return None


def _load_cfg_section() -> dict:
    try:
        import yaml  # local, optional

        p = BASE_DIR / "config.yaml"
        with open(p, encoding="utf-8") as f:
            root = yaml.safe_load(f) or {}
        sec = root.get("lux_feed") if isinstance(root, dict) else None
        return sec if isinstance(sec, dict) else {}
    except Exception:
        return {}


def _settings(*, feed_dir: Any = None, enabled: Any = None) -> tuple[bool, Path]:
    if enabled is None:
        ev = _truthy(os.environ.get("LUX_FEED_ENABLED"))
        if ev is None:
            sec = _load_cfg_section()
            ev = _truthy(sec.get("enabled"))
            if ev is None:
                ev = True
        enabled = ev
    else:
        enabled = bool(enabled)

    if feed_dir is not None and str(feed_dir).strip():
        d = Path(feed_dir)
    else:
        env_d = (os.environ.get("LUX_FEED_DIR") or "").strip()
        if env_d:
            d = Path(env_d)
        else:
            sec = _load_cfg_section()
            cfg_d = str(sec.get("dir") or "").strip()
            d = Path(cfg_d) if cfg_d else DEFAULT_DIR
    return bool(enabled), d


def _norm_ca(ca: Any) -> Optional[str]:
    if ca is None:
        return None
    s = str(ca).strip()
    if not s:
        return None
    if _EVM_RE.match(s):
        return s.lower()
    return s


def _norm_chain(chain: Any) -> Optional[str]:
    if chain is None:
        return None
    s = str(chain).strip().lower()
    return s or None


def infer_chain(track: Any = None, mint: Any = None, extra: Optional[dict] = None) -> str:
    """Resolve chain from extra, then track, then address shape. Never raises."""
    try:
        extra = extra or {}
        for k in ("chain", "chainId", "chain_id"):
            ch = _norm_chain(extra.get(k))
            if ch:
                return ch
        tr = str(track or "").strip()
        if tr in ("RH", "robinhood") or tr.upper() == "RH" or tr.startswith("RH"):
            return "robinhood"
        m = str(mint or "").strip()
        if m.lower().startswith("0x"):
            return "ethereum"
        return "solana"
    except Exception:
        return "solana"


def _num(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        if f == int(f) and abs(f) < 1e15:
            return int(f)
        return f
    except Exception:
        return None


def _opt_str(v: Any) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    if not s or s == "?":
        return None
    return s


def _reason(track: Any, reason: Any) -> Optional[str]:
    r = str(reason or "").replace("\n", " ").strip()
    t = str(track or "").strip()
    if t and r:
        if r.startswith(t + "：") or r.startswith(t + ":"):
            return r
        return f"{t}：{r}"
    if t:
        return t
    return r or None


def _extra_get(extra: Optional[dict], *keys: str) -> Any:
    if not extra:
        return None
    for k in keys:
        if k in extra and extra[k] is not None and extra[k] != "":
            return extra[k]
    return None


def _lock(dirpath: Path):
    dirpath.mkdir(parents=True, exist_ok=True)
    fh = open(dirpath / LOCK_NAME, "a+", encoding="utf-8")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    return fh


def _load_seen(path: Path) -> set:
    seen: set = set()
    try:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                ca = _norm_ca(o.get("contract_address"))
                ch = _norm_chain(o.get("chain"))
                if ca and ch:
                    seen.add((ca, ch))
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return seen


def _read_status(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            o = json.load(f)
        return o if isinstance(o, dict) else {}
    except Exception:
        return {}


def _atomic_write_json(path: Path, obj: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    data = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _write_status(dirpath: Path, *, last_scan_at: str, total_targets: int, last_target: Optional[dict]) -> None:
    _atomic_write_json(
        dirpath / STATUS_NAME,
        {
            "last_scan_at": last_scan_at,
            "total_targets": int(total_targets),
            "last_target": last_target,
        },
    )


def record_target(
    *,
    contract_address: Any = None,
    chain: Any = None,
    discovered_at: Any = None,
    symbol: Any = None,
    name: Any = None,
    market_cap_usd: Any = None,
    liquidity_usd: Any = None,
    pair_address: Any = None,
    reason: Any = None,
    track: Any = None,
    mint: Any = None,
    mc: Any = None,
    liq: Any = None,
    extra: Optional[dict] = None,
    feed_dir: Any = None,
    enabled: Any = None,
) -> bool:
    """Append one new target if unseen. Returns True iff a line was written. Never raises."""
    try:
        on, dirpath = _settings(feed_dir=feed_dir, enabled=enabled)
        if not on:
            return False
        ca = _norm_ca(contract_address if contract_address is not None else mint)
        if not ca:
            return False
        extra = extra if isinstance(extra, dict) else {}
        ch = _norm_chain(chain) or infer_chain(track, ca, extra)
        if not ch:
            return False
        ts = str(discovered_at).strip() if discovered_at else ""
        if not ts:
            ts = _utc_now()
        if symbol is None:
            symbol = _extra_get(extra, "symbol")
        if name is None:
            name = _extra_get(extra, "name")
        if market_cap_usd is None:
            market_cap_usd = mc if mc is not None else _extra_get(extra, "market_cap_usd", "mc")
        if liquidity_usd is None:
            liquidity_usd = liq if liq is not None else _extra_get(extra, "liquidity_usd", "liq")
        if pair_address is None:
            pair_address = _extra_get(extra, "pair_address", "pairAddress", "pair")
        if reason is None:
            reason = extra.get("reason") if extra else None
        row = {
            "contract_address": ca,
            "chain": ch,
            "discovered_at": ts,
            "symbol": _opt_str(str(symbol).lstrip("$") if symbol is not None else None),
            "name": _opt_str(name),
            "market_cap_usd": _num(market_cap_usd),
            "liquidity_usd": _num(liquidity_usd),
            "pair_address": _opt_str(pair_address),
            "reason": _reason(track, reason),
        }
        # Keep field set stable; unknown values already null.
        for k in _TARGET_FIELDS:
            row.setdefault(k, None)

        fh = None
        try:
            fh = _lock(dirpath)
            targets = dirpath / TARGETS_NAME
            seen = _load_seen(targets)
            key = (ca, ch)
            if key in seen:
                return False
            line = json.dumps(row, ensure_ascii=False) + "\n"
            with open(targets, "a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
            seen.add(key)
            _write_status(
                dirpath,
                last_scan_at=ts,
                total_targets=len(seen),
                last_target={"contract_address": ca, "discovered_at": ts},
            )
            return True
        finally:
            if fh is not None:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    fh.close()
                except Exception:
                    pass
    except Exception:
        return False


def record_from_alert(
    *,
    track: Any = None,
    symbol: Any = None,
    mint: Any = None,
    mc: Any = None,
    liq: Any = None,
    reason: Any = "",
    extra: Optional[dict] = None,
    feed_dir: Any = None,
    enabled: Any = None,
) -> bool:
    """Map alert_journal.append_alert kwargs onto record_target. Never raises."""
    try:
        extra = extra if isinstance(extra, dict) else {}
        return record_target(
            mint=mint,
            chain=_extra_get(extra, "chain", "chainId", "chain_id"),
            symbol=symbol,
            name=_extra_get(extra, "name"),
            mc=mc,
            liq=liq,
            pair_address=_extra_get(extra, "pair_address", "pairAddress", "pair"),
            reason=reason,
            track=track,
            extra=extra,
            feed_dir=feed_dir,
            enabled=enabled,
        )
    except Exception:
        return False


def touch_scan(*, feed_dir: Any = None, enabled: Any = None, at: Any = None) -> bool:
    """Update status.json last_scan_at without adding a target. Never raises."""
    try:
        on, dirpath = _settings(feed_dir=feed_dir, enabled=enabled)
        if not on:
            return False
        ts = str(at).strip() if at else _utc_now()
        fh = None
        try:
            fh = _lock(dirpath)
            status_path = dirpath / STATUS_NAME
            st = _read_status(status_path)
            total = st.get("total_targets")
            if not isinstance(total, int) or total < 0:
                total = len(_load_seen(dirpath / TARGETS_NAME))
            last = st.get("last_target")
            if not isinstance(last, dict):
                last = None
            elif "contract_address" not in last and "discovered_at" not in last:
                last = None
            _write_status(dirpath, last_scan_at=ts, total_targets=total, last_target=last)
            return True
        finally:
            if fh is not None:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    fh.close()
                except Exception:
                    pass
    except Exception:
        return False
