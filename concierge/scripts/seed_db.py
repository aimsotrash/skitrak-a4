#!/usr/bin/env python3
"""Fill the database with swipes, so the concierge has a day to talk about.

    python3 concierge/scripts/seed_db.py --skiers 2000 --resorts 3 --runs 25

Writes the same rows the assignment-3 consumer would have written for a day's skiing: one row per
swipe in `swipes`, and the matching per-skier totals in `skier_day`. Both tables are needed,
because the two tools read different ones - the stats API gets totals from `skier_day` and the
favourite lift from the `swipes_skier_lift` index, and the leaderboard endpoint ranks `skier_day`.

Only for local work. On the fleet the data comes from the real pipeline; this is what makes
`docker compose up` enough to try a question.
"""

import argparse
import os
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone

import psycopg

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from skitrak_concierge import config            # noqa: E402

# the lift -> vertical table, read from the corpus rather than from the course's
# lift_vertical.json. They hold the same numbers - scripts/build_corpus.py generates the corpus
# from that file - but the corpus ships inside the concierge image, and taking both from one source
# means the seeded data cannot drift from what the agent says about it
LIFT_VERTICAL = {}


def load_lift_verticals() -> None:
    from skitrak_concierge.retrieval.corpus import index
    for lift in index().lifts_at(1):
        LIFT_VERTICAL[lift["liftID"]] = lift["verticalFt"]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skiers", type=int, default=2000)
    parser.add_argument("--resorts", type=int, default=3)
    parser.add_argument("--runs", type=int, default=25, help="average runs per skier")
    parser.add_argument("--day", type=int, default=1)
    parser.add_argument("--seed", type=int, default=6650)
    parser.add_argument("--truncate", action="store_true", help="clear the tables first")
    args = parser.parse_args()

    load_lift_verticals()
    rng = random.Random(args.seed)
    start = datetime.now(timezone.utc) - timedelta(hours=6)

    swipes = []
    totals = {}
    for skier_id in range(1, args.skiers + 1):
        resort_id = rng.randint(1, args.resorts)
        runs = max(1, int(rng.gauss(args.runs, args.runs / 3)))
        # a favourite lift per skier, ridden about a third of the time, so the stats API's
        # "favourite lift" is a real answer and not a coin toss between forty ties
        favourite = rng.randint(1, 40)
        for run in range(runs):
            lift_id = favourite if rng.random() < 0.35 else rng.randint(1, 40)
            vertical = LIFT_VERTICAL[lift_id]
            when = start + timedelta(seconds=rng.randint(0, 6 * 3600))
            swipes.append((uuid.uuid4(), when, skier_id, resort_id, args.day, lift_id,
                           vertical, rng.randint(1, 360)))
            key = (resort_id, args.day, skier_id)
            runs_so_far, vertical_so_far, last = totals.get(key, (0, 0, when))
            totals[key] = (runs_so_far + 1, vertical_so_far + vertical, max(last, when))

    with psycopg.connect(config.dsn()) as connection:
        with connection.cursor() as cursor:
            if args.truncate:
                cursor.execute("TRUNCATE swipes, skier_day, swipes_per_second, active_skiers")
            with cursor.copy("COPY swipes (event_id, ingest_ts, skier_id, resort_id, day_id,"
                             " lift_id, vertical, ride_time) FROM STDIN") as copy:
                for row in swipes:
                    copy.write_row(row)
            with cursor.copy("COPY skier_day (resort_id, day_id, skier_id, runs, vertical, last_ts)"
                             " FROM STDIN") as copy:
                for (resort_id, day_id, skier_id), (runs, vertical, last) in totals.items():
                    copy.write_row((resort_id, day_id, skier_id, runs, vertical, last))
            # the analytics table /metrics reads; cheap to fill and it keeps that endpoint honest
            cursor.execute("""INSERT INTO swipes_per_second (second, resort_id, swipes)
                              SELECT date_trunc('second', ingest_ts), resort_id, count(*)
                                FROM swipes GROUP BY 1, 2
                              ON CONFLICT (second, resort_id) DO UPDATE SET swipes = excluded.swipes""")
        connection.commit()

    print(f"seeded {len(swipes):,} swipes for {args.skiers:,} skiers across {args.resorts} resorts "
          f"on day {args.day} ({len(totals):,} skier-days)")


if __name__ == "__main__":
    main()
