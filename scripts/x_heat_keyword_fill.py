#!/usr/bin/env python3
"""Build targeted X keyword queries (CA / cashtag) and write keyword inbox fills.

The xinbox routine cannot call X MCP from this Python process. This script:
  1) prints search_posts_all queries for current candidate CAs/cashtags
  2) filters MCP search results so only posts whose text contains a CA or
     cashtag are written to x_heat_inbox/keyword_fill_*.json
  3) does not write Solana chatter with no CA/cashtag, and does not write
     an empty file (empty keyword files would turn Dex-only skip into a veto)

Token-name queries are intentionally omitted (too much generic chat).

Usage (called by the X热度灌inbox routine, after precheck xinbox RUN):
  .venv/bin/python scripts/x_heat_keyword_fill.py queries [--from-vps]
  # for each printed query: search_posts_all (max_results=50), save raw JSON
  .venv/bin/python scripts/x_heat_keyword_fill.py write --posts /tmp/kw_posts.json
  /workspace/scan-bot-deploy/.tools/bin/python /workspace/scan-bot-deploy/remote.py \\
      sync-inbox YOUR_VPS_IP
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import yaml  # noqa: E402
import x_heat  # noqa: E402

VPS_IP = "YOUR_VPS_IP"
REMOTE_PY = Path("/workspace/scan-bot-deploy/.tools/bin/python")
REMOTE_SCRIPT = Path("/workspace/scan-bot-deploy/remote.py")
DEFAULT_SUFFIX = "-is:retweet"
DEFAULT_MAX_LEN = 512
DEFAULT_MAX_QUERIES = 3
DEFAULT_MAX_CANDIDATES = 12
DEFAULT_HOURS = 18


def load_cfg(path: Optional[Path] = None) -> dict:
    p = path or (BASE / "config.yaml")
    with open(p, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def majors_set(cfg: Optional[dict] = None) -> set:
    cfg = cfg if cfg is not None else load_cfg()
    majors = (cfg.get("name_collision") or {}).get("majors") or []
    out = {str(x).upper().lstrip("$").strip() for x in majors if x}
    out.update({"SOL", "BTC", "ETH", "USDC", "USDT", "USD", "BNB"})
    return out


def _norm_mint(m: Any) -> Optional[str]:
    s = str(m or "").strip()
    if len(s) < 32:
        return None
    return s


def _norm_symbol(sym: Any, majors: set) -> Optional[str]:
    s = str(sym or "").upper().lstrip("$").strip()
    if len(s) < 2 or not s.isalnum():
        return None
    if s in majors:
        return None
    return s


def merge_candidate(dst: Dict[str, dict], mint: Any, symbol: Any, ts: Any, majors: set) -> None:
    mint_s = _norm_mint(mint)
    sym = _norm_symbol(symbol, majors)
    if not mint_s and not sym:
        return
    key = (mint_s or "").lower() or f"${sym}"
    try:
        ts_f = float(ts) if ts is not None else 0.0
    except Exception:
        ts_f = 0.0
    prev = dst.get(key) or {"mint": mint_s, "symbol": sym, "ts": ts_f}
    if mint_s and not prev.get("mint"):
        prev["mint"] = mint_s
    if sym and not prev.get("symbol"):
        prev["symbol"] = sym
    if ts_f >= float(prev.get("ts") or 0):
        prev["ts"] = ts_f
        if mint_s:
            prev["mint"] = mint_s
        if sym:
            prev["symbol"] = sym
    dst[key] = prev


def candidates_from_jsonl(path: Path, *, hours: float, now: float, majors: set) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    if not path.exists():
        return out
    cut = now - hours * 3600
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return out
    for line in lines[-4000:]:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        ts = o.get("ts")
        try:
            ts_f = float(ts) if ts is not None else 0.0
        except Exception:
            ts_f = 0.0
        if ts_f and ts_f < cut:
            continue
        merge_candidate(out, o.get("mint"), o.get("symbol") or o.get("sym"), ts_f or now, majors)
    return out


def candidates_from_list(rows: Iterable[dict], *, majors: set) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    for o in rows or []:
        if not isinstance(o, dict):
            continue
        merge_candidate(out, o.get("mint"), o.get("symbol") or o.get("sym"), o.get("ts"), majors)
    return out


def fetch_vps_candidates(*, hours: float, now: float, timeout_s: float = 40.0) -> List[dict]:
    """Read-only pull of recent mint/symbol pairs from VPS journals. Best-effort."""
    import subprocess
    if not REMOTE_PY.exists() or not REMOTE_SCRIPT.exists():
        return []
    script = r'''
python3 - <<'PY'
import json, time, pathlib
now = time.time()
cut = now - %g * 3600
out = []
for p in ("/opt/scan-bot/alert_journal/alerts.jsonl", "/opt/scan-bot/state/near_miss.jsonl"):
    path = pathlib.Path(p)
    if not path.exists():
        continue
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[-4000:]:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        ts = o.get("ts")
        try:
            ts_f = float(ts) if ts is not None else 0.0
        except Exception:
            ts_f = 0.0
        if ts_f and ts_f < cut:
            continue
        mint = o.get("mint") or ""
        sym = o.get("symbol") or o.get("sym") or ""
        if mint or sym:
            out.append({"mint": mint, "symbol": sym, "ts": ts_f or now})
print(json.dumps(out))
PY
''' % hours
    try:
        r = subprocess.run(
            [str(REMOTE_PY), str(REMOTE_SCRIPT), "run", VPS_IP, script],
            capture_output=True, text=True, timeout=timeout_s,
        )
    except Exception:
        return []
    raw = (r.stdout or "").replace("\r", "")
    # last JSON list in output (ignore motd / PTY junk)
    start = raw.rfind("[")
    end = raw.rfind("]")
    if start < 0 or end < start:
        return []
    try:
        rows = json.loads(raw[start:end + 1])
    except Exception:
        return []
    return rows if isinstance(rows, list) else []


def collect_candidates(
    *,
    cfg: Optional[dict] = None,
    hours: float = DEFAULT_HOURS,
    now: Optional[float] = None,
    extra: Optional[Iterable[dict]] = None,
    from_vps: bool = False,
    local_journal: Optional[Path] = None,
    local_near_miss: Optional[Path] = None,
) -> List[dict]:
    now = time.time() if now is None else now
    cfg = cfg if cfg is not None else load_cfg()
    majors = majors_set(cfg)
    merged: Dict[str, dict] = {}
    if extra:
        merged.update(candidates_from_list(extra, majors=majors))
    if from_vps:
        merged.update(candidates_from_list(fetch_vps_candidates(hours=hours, now=now), majors=majors))
    jp = local_journal or (BASE / "alert_journal" / "alerts.jsonl")
    np_ = local_near_miss or (BASE / "state" / "near_miss.jsonl")
    merged.update(candidates_from_jsonl(jp, hours=hours, now=now, majors=majors))
    merged.update(candidates_from_jsonl(np_, hours=hours, now=now, majors=majors))
    rows = list(merged.values())
    rows.sort(key=lambda r: float(r.get("ts") or 0), reverse=True)
    return rows


def build_queries(
    candidates: List[dict],
    *,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    max_queries: int = DEFAULT_MAX_QUERIES,
    max_len: int = DEFAULT_MAX_LEN,
    suffix: str = DEFAULT_SUFFIX,
    majors: Optional[set] = None,
) -> List[str]:
    """Build targeted (CA OR $cashtag) queries; no token names, no generic solana chat."""
    majors = majors if majors is not None else majors_set()
    terms: List[str] = []
    seen = set()
    for c in candidates:
        parts = []
        mint = c.get("mint")
        if mint and str(mint) not in seen:
            parts.append('"%s"' % mint)
            seen.add(str(mint))
        sym = _norm_symbol(c.get("symbol"), majors)
        if sym:
            tag = "$" + sym
            if tag not in seen:
                parts.append(tag)
                seen.add(tag)
        terms.extend(parts)
        if len(terms) >= max_candidates * 2:
            break
    # cap unique terms roughly by candidate budget
    terms = terms[: max_candidates * 2]
    queries: List[str] = []
    batch: List[str] = []

    def q(b: List[str]) -> str:
        body = " OR ".join(b)
        if len(b) > 1:
            body = "(" + body + ")"
        return (body + " " + suffix).strip()

    for term in terms:
        if batch and (len(q(batch + [term])) > max_len):
            queries.append(q(batch))
            batch = []
            if len(queries) >= max_queries:
                break
        batch.append(term)
        if len(queries) >= max_queries:
            batch = []
            break
    if batch and len(queries) < max_queries:
        queries.append(q(batch))
    return queries


def filter_keyword_posts(posts: Iterable[dict]) -> List[dict]:
    """Keep only posts whose text contains a CA or cashtag. Drop generic chatter."""
    out: List[dict] = []
    seen_ids = set()
    for post in posts or []:
        if not isinstance(post, dict):
            continue
        text = post.get("text") or post.get("full_text") or ""
        if not x_heat.text_has_ca_or_cashtag(text):
            continue
        pid = post.get("id") or post.get("post_id") or post.get("url")
        key = str(pid) if pid else json.dumps(post, sort_keys=True, ensure_ascii=False)[:200]
        if key in seen_ids:
            continue
        seen_ids.add(key)
        out.append(post)
    return out


def write_keyword_fill(
    posts: Iterable[dict],
    *,
    inbox_dir: Optional[Path] = None,
    now: Optional[float] = None,
    source: str = "x_mcp_keyword",
    query: str = "",
    extra_meta: Optional[dict] = None,
) -> Optional[Path]:
    kept = filter_keyword_posts(posts)
    if not kept:
        return None
    d = Path(inbox_dir) if inbox_dir is not None else (BASE / "x_heat_inbox")
    d.mkdir(parents=True, exist_ok=True)
    now = time.time() if now is None else now
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = d / f"keyword_fill_{stamp}.json"
    if path.exists():
        path = d / f"keyword_fill_{stamp}_{int(now * 1000) % 1000:03d}.json"
    payload = {
        "posts": kept,
        "source": source,
        "query": query,
        "filtered": True,
        "kept": len(kept),
    }
    if extra_meta:
        payload.update(extra_meta)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    marker = d / ".last_fill"
    try:
        marker.write_text(stamp, encoding="utf-8")
    except Exception:
        pass
    return path


def _load_posts_file(path: Path) -> List[dict]:
    obj = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(obj, list):
        return [x for x in obj if isinstance(x, dict)]
    if isinstance(obj, dict):
        posts = obj.get("posts") or obj.get("data") or []
        return [x for x in posts if isinstance(x, dict)]
    return []


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    pq = sub.add_parser("queries", help="print targeted CA/cashtag X search queries")
    pq.add_argument("--from-vps", action="store_true", help="also pull recent VPS alerts/near_miss")
    pq.add_argument("--candidates", type=Path, help="extra candidates JSON (list of {mint,symbol,ts})")
    pq.add_argument("--hours", type=float, default=DEFAULT_HOURS)
    pq.add_argument("--max-queries", type=int, default=DEFAULT_MAX_QUERIES)
    pq.add_argument("--max-candidates", type=int, default=DEFAULT_MAX_CANDIDATES)
    pq.add_argument("--max-len", type=int, default=DEFAULT_MAX_LEN)
    pq.add_argument("--suffix", default=DEFAULT_SUFFIX)
    pq.add_argument("--json", action="store_true", help="print JSON {candidates,queries} instead of queries")

    pw = sub.add_parser("write", help="filter posts and write keyword_fill_*.json")
    pw.add_argument("--posts", type=Path, action="append", default=[], help="raw search_posts_all JSON (repeatable)")
    pw.add_argument("--inbox-dir", type=Path, default=None)
    pw.add_argument("--query", default="")
    pw.add_argument("--allow-empty", action="store_true", help="(debug) do not write anyway; default already skips empty")

    pc = sub.add_parser("candidates", help="print collected candidates")
    pc.add_argument("--from-vps", action="store_true")
    pc.add_argument("--candidates", type=Path)
    pc.add_argument("--hours", type=float, default=DEFAULT_HOURS)

    a = ap.parse_args(argv)
    cfg = load_cfg()
    extra = []
    if getattr(a, "candidates", None):
        extra = json.loads(Path(a.candidates).read_text(encoding="utf-8"))
        if isinstance(extra, dict):
            extra = extra.get("candidates") or extra.get("tokens") or []

    if a.cmd in ("queries", "candidates"):
        rows = collect_candidates(
            cfg=cfg, hours=a.hours, extra=extra, from_vps=bool(getattr(a, "from_vps", False)),
        )
        if a.cmd == "candidates":
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        qs = build_queries(
            rows,
            max_candidates=a.max_candidates,
            max_queries=a.max_queries,
            max_len=a.max_len,
            suffix=a.suffix,
        )
        if a.json:
            print(json.dumps({"candidates": rows[: a.max_candidates], "queries": qs}, ensure_ascii=False, indent=2))
        else:
            if not qs:
                print("# no CA/cashtag candidates in window; skip keyword search this round", file=sys.stderr)
            for q in qs:
                print(q)
        return 0

    if a.cmd == "write":
        posts: List[dict] = []
        if a.posts:
            for fp in a.posts:
                posts.extend(_load_posts_file(fp))
        elif not sys.stdin.isatty():
            raw = sys.stdin.read()
            obj = json.loads(raw) if raw.strip() else []
            if isinstance(obj, list):
                posts = [x for x in obj if isinstance(x, dict)]
            elif isinstance(obj, dict):
                posts = [x for x in (obj.get("posts") or obj.get("data") or []) if isinstance(x, dict)]
        kept = filter_keyword_posts(posts)
        path = write_keyword_fill(kept, inbox_dir=a.inbox_dir, query=a.query)
        if path is None:
            print(json.dumps({"written": None, "kept": 0, "raw": len(posts),
                              "note": "no CA/cashtag posts; no keyword file written"}))
            return 0
        print(json.dumps({"written": str(path), "kept": len(kept), "raw": len(posts)}))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
