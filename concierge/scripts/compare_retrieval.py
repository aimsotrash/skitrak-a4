#!/usr/bin/env python3
"""Compare the three retrieval modes on a labelled query set.

    python3 concierge/scripts/compare_retrieval.py
    python3 concierge/scripts/compare_retrieval.py --show-misses

The point of this script is to keep the vector store honest. Building one is easy; claiming it is
better is the part that needs evidence, and for a corpus this small and this keyword-friendly the
answer is not a foregone conclusion.

Each query is labelled with the *kind* of chunk that should answer it rather than one exact chunk
id. A question about opening hours is answered correctly by that resort's hours chunk, and judging
by kind avoids pretending there is one right answer where several chunks would do - a question
about steep terrain is legitimately answered by the trails chunk or by a black-diamond lift's.

The set is split into three groups on purpose:

  keyword     the queries this agent actually sends, phrased with words the corpus uses
  paraphrase  the same intent in different words that still appear somewhere in the corpus
  unseen      the same intent in words the corpus has never seen ("stop spinning", "gnarly")

The third group is the interesting one. No index built from this corpus alone can answer it -
neither BM25 nor an SVD over the same vocabulary - and reporting that is the honest version of the
bonus. Fixing it would take a pretrained embedding model, which is the tradeoff the report states.
"""

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from skitrak_concierge.retrieval.corpus import index        # noqa: E402

# (query, resort, acceptable chunk kinds, group)
#
# Grown from 19 to 63 after the first run: nineteen queries was enough to catch two tokenizer bugs
# worth thirty points of hit@1, and nowhere near enough to support a claim about which index ranks
# better. Every resort and every chunk kind is now represented, so a mode cannot score well by
# happening to suit one resort's prose.
HOURS = {"resort.hours"}
COND = {"resort.conditions"}
TRAILS = {"resort.trails", "lift"}
AMEN = {"resort.amenities"}
OVER = {"resort.overview"}
LIFT = {"lift"}

QUERIES = [
    # ---- keyword: the words the corpus itself uses, which is what this agent actually sends
    ("when is the last chair",                       2, HOURS,                 "keyword"),
    ("is there night skiing",                        6, HOURS,                 "keyword"),
    ("what time do the lifts open at weekends",      3, HOURS,                 "keyword"),
    ("weekday opening hours",                        9, HOURS,                 "keyword"),
    ("first tracks",                                 5, HOURS,                 "keyword"),
    ("last chair time",                             10, HOURS,                 "keyword"),
    ("how much snow does it get",                    5, COND,                  "keyword"),
    ("is it crowded at the weekend",                 1, COND,                  "keyword"),
    ("average inches of snow",                       7, COND,                  "keyword"),
    ("how busy does it get",                         4, COND,                  "keyword"),
    ("early season cover",                           4, COND,                  "keyword"),
    ("which trails are the hardest",                 4, TRAILS,                "keyword"),
    ("signature trails",                             8, TRAILS,                "keyword"),
    ("double black runs",                            4, TRAILS,                "keyword"),
    ("is there a ski school",                        6, AMEN,                  "keyword"),
    ("where can I rent skis",                        8, AMEN,                  "keyword"),
    ("terrain park",                                 1, AMEN,                  "keyword"),
    ("day lodge",                                    7, AMEN,                  "keyword"),
    ("facilities at the base",                       9, AMEN,                  "keyword"),
    ("base elevation and summit elevation",          4, OVER,                  "keyword"),
    ("how many trails and acres",                    2, OVER,                  "keyword"),
    ("how much vertical does the mountain have",     6, OVER,                  "keyword"),
    ("what is lift 7 like",                          3, LIFT,                  "keyword"),
    ("how many minutes is the ride up",              7, LIFT,                  "keyword"),
    ("which lift is a surface lift",                 3, LIFT,                  "keyword"),
    ("high-speed six",                               3, LIFT,                  "keyword"),
    ("lift 12 vertical per ride",                    5, LIFT,                  "keyword"),
    ("a lift serving beginner terrain",              2, LIFT,                  "keyword"),
    ("gondola",                                      5, LIFT | AMEN,           "keyword"),
    ("triple chair",                                 3, LIFT,                  "keyword"),

    # ---- paraphrase: same intent, different words, all of which appear somewhere in the corpus
    ("what time does the mountain shut",             2, HOURS,                 "paraphrase"),
    ("can I ski after dark",                         6, HOURS,                 "paraphrase"),
    ("how early can I get on snow",                  5, HOURS,                 "paraphrase"),
    ("do they run late in the evening",             10, HOURS,                 "paraphrase"),
    ("will there be queues in the morning",          1, COND | LIFT,           "paraphrase"),
    ("does it snow a lot here",                      7, COND,                  "paraphrase"),
    ("is the mountain quiet midweek",                4, COND,                  "paraphrase"),
    ("somewhere gentle for a first timer",           8, AMEN | LIFT
                                                      | {"resort.trails", "resort.overview"},
                                                                               "paraphrase"),
    ("fastest way to rack up vertical",              3, LIFT,                  "paraphrase"),
    ("deep days after a storm",                      5, COND | LIFT,           "paraphrase"),
    ("steep stuff for an expert",                    4, TRAILS,                "paraphrase"),
    ("tree skiing",                                  4, TRAILS,                "paraphrase"),
    ("can I take a lesson",                          6, AMEN,                  "paraphrase"),
    ("somewhere to eat on the hill",                 7, AMEN,                  "paraphrase"),
    ("do they hire out equipment",                   8, AMEN,                  "paraphrase"),
    ("how big is this place",                        2, OVER,                  "paraphrase"),
    ("how high does it go",                          4, OVER,                  "paraphrase"),
    ("what sort of mountain is it",                  9, OVER,                  "paraphrase"),
    ("the quickest lift on the hill",                3, LIFT,                  "paraphrase"),
    ("a slow old chairlift",                         3, LIFT,                  "paraphrase"),
    ("which lift takes longest to ride",             7, LIFT,                  "paraphrase"),

    # ---- unseen: the intent is there, the vocabulary is not in the corpus at all
    ("when do they stop spinning",                   2, HOURS,                 "unseen"),
    ("anywhere gnarly to huck",                      4, TRAILS,                "unseen"),
    ("is the white stuff any good",                  5, COND,                  "unseen"),
    ("any bluebird pow stashes",                     5, COND | TRAILS,         "unseen"),
    ("where do the locals lap",                      3, LIFT | TRAILS,         "unseen"),
    ("is it a zoo on saturdays",                     1, COND,                  "unseen"),
    ("somewhere to grab a bite",                     7, AMEN,                  "unseen"),
    ("kit hire",                                     8, AMEN,                  "unseen"),
    ("how gnar is the terrain",                      4, TRAILS | OVER,         "unseen"),
    ("bunny slopes",                                 8, LIFT | TRAILS | AMEN,  "unseen"),
    ("the big boy lift",                             3, LIFT,                  "unseen"),
    ("dawn patrol",                                  5, HOURS,                 "unseen"),
]

MODES = ("bm25", "vector", "hybrid")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--show-misses", action="store_true")
    args = parser.parse_args()

    corpus = index()
    build_started = time.monotonic()
    corpus.vector_index()
    build_ms = (time.monotonic() - build_started) * 1000
    print(f"corpus {corpus.stats()['chunks']} chunks | vector index {corpus.vector_index().stats()} "
          f"| built in {build_ms:.0f} ms\n")

    groups = sorted({group for *_, group in QUERIES}, key=lambda g: ["keyword", "paraphrase", "unseen"].index(g))
    results = {mode: {group: [0, 0, 0] for group in groups} for mode in MODES}   # hit@1, hit@k, n
    latency = {mode: [] for mode in MODES}
    misses = {mode: [] for mode in MODES}

    for query, resort, expected, group in QUERIES:
        for mode in MODES:
            started = time.monotonic()
            hits = corpus.search(query, k=args.k, resort_id=resort, mode=mode)
            latency[mode].append((time.monotonic() - started) * 1000)
            kinds = [hit.chunk.kind for hit in hits]
            results[mode][group][2] += 1
            if kinds and kinds[0] in expected:
                results[mode][group][0] += 1
            if any(kind in expected for kind in kinds):
                results[mode][group][1] += 1
            else:
                misses[mode].append((query, group, [hit.chunk.id for hit in hits]))

    header = f"{'group':<12}{'n':>3}  " + "".join(f"{mode + ' hit@1':>16}{'hit@' + str(args.k):>9}"
                                                  for mode in MODES)
    print(header)
    print("-" * len(header))
    for group in groups:
        row = f"{group:<12}{results[MODES[0]][group][2]:>3}  "
        for mode in MODES:
            at1, atk, n = results[mode][group]
            row += f"{at1}/{n} ({at1 / n * 100:>3.0f}%)".rjust(16) + f"{atk}/{n}".rjust(9)
        print(row)

    print()
    totals = f"{'ALL':<12}{len(QUERIES):>3}  "
    for mode in MODES:
        at1 = sum(results[mode][g][0] for g in groups)
        atk = sum(results[mode][g][1] for g in groups)
        totals += f"{at1}/{len(QUERIES)} ({at1 / len(QUERIES) * 100:>3.0f}%)".rjust(16) + f"{atk}/{len(QUERIES)}".rjust(9)
    print(totals)
    print("\nsearch latency (mean of %d queries): " % len(QUERIES)
          + ", ".join(f"{mode} {sum(latency[mode]) / len(latency[mode]):.2f} ms" for mode in MODES))

    if args.show_misses:
        for mode in MODES:
            print(f"\n--- {mode} missed {len(misses[mode])} ---")
            for query, group, ids in misses[mode]:
                print(f"  [{group}] {query!r} -> {ids}")


if __name__ == "__main__":
    main()
