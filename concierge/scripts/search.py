#!/usr/bin/env python3
"""Query the corpus from the command line, to sanity-check the ranking.

    python3 concierge/scripts/search.py "which lift has the most vertical" --resort 3
    python3 concierge/scripts/search.py "when is the last chair" --resort 2 --explain
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from skitrak_concierge.retrieval.bm25 import explain          # noqa: E402
from skitrak_concierge.retrieval.corpus import index          # noqa: E402

parser = argparse.ArgumentParser()
parser.add_argument("query")
parser.add_argument("--resort", type=int, default=None)
parser.add_argument("-k", type=int, default=5)
parser.add_argument("--explain", action="store_true")
args = parser.parse_args()

corpus = index()
print(f"corpus: {corpus.stats()}\n")
for hit in corpus.search(args.query, k=args.k, resort_id=args.resort):
    print(f"{hit.score:8.3f}  {hit.chunk.id:28s} {hit.chunk.tokens:4d} tok  {hit.chunk.title}")
    print(f"          {hit.chunk.text[:150]}...")
    if args.explain:
        position = corpus.chunks.index(hit.chunk)
        terms = explain(corpus._bm25, args.query, position)
        print("          terms: " + ", ".join(f"{t}={s:.2f}" for t, s in terms))
    print()
