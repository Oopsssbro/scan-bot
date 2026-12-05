#!/usr/bin/env python3
"""Print X search_posts_all queries for x_heat.kol_handles, split so each query stays <= 512 chars.
Usage: .venv/bin/python scripts/kol_query_batches.py [--size 15] [--suffix '(solana OR pump OR meme OR 币) -is:retweet']"""
import argparse, yaml, pathlib
p = argparse.ArgumentParser()
p.add_argument("--size", type=int, default=15)
p.add_argument("--suffix", default="-is:retweet")
p.add_argument("--max-len", type=int, default=512)
a = p.parse_args()
cfg = yaml.safe_load(open(pathlib.Path(__file__).resolve().parent.parent / "config.yaml"))
hs = [h.lstrip("@") for h in cfg["x_heat"]["kol_handles"]]
batch, out = [], []
def q(b): return "(" + " OR ".join("from:" + h for h in b) + ") " + a.suffix
for h in hs:
    if batch and (len(batch) >= a.size or len(q(batch + [h])) > a.max_len):
        out.append(q(batch)); batch = []
    batch.append(h)
if batch: out.append(q(batch))
for s in out: print(f"[{len(s)}] {s}")
