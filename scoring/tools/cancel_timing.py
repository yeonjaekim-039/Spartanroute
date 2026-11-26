"""When did cancellations first appear, relative to the trip's scheduled start?

For trips counted as cancelled (trip_outcome.cancelled = 1). Reads only the
local cache. Usage:
    python scoring/tools/cancel_timing.py [AGENCY] [data/scoring/cache.sqlite]

lead = scheduled_start - first_cancel_seen
  > 1 h before   lead > 3600
  0-60 min before 0 <= lead <= 3600
  after start    lead < 0
Excludes days flagged low coverage.
"""
import sqlite3
import sys
from collections import Counter

BUCKETS = (">1 h before start", "0-60 min before", "after it started", "no scheduled start")


def bucket(start, first_seen):
    if start is None or first_seen is None:
        return BUCKETS[3]
    lead = start - first_seen
    if lead > 3600:
        return BUCKETS[0]
    if lead >= 0:
        return BUCKETS[1]
    return BUCKETS[2]


def main(agency="SC", path="data/scoring/cache.sqlite"):
    db = sqlite3.connect(path)
    rows = db.execute("""
        SELECT t.start_date, s.day_type, t.scheduled_start, t.first_cancel_seen, t.last_stop_seen IS NULL
        FROM trip_outcome t JOIN service_day s USING (agency, start_date)
        WHERE t.agency = ? AND t.cancelled = 1 AND NOT s.low_coverage""", (agency,)).fetchall()
    total = len(rows)
    by = Counter(bucket(start, first) for _, _, start, first, _ in rows)
    never = Counter(bucket(start, first) for _, _, start, first, nr in rows if nr)
    print(f"{agency}: {total} trips counted as cancelled, {len({r[0] for r in rows})} service dates")
    print(f"{'first seen':20} | trips | share  | never had stop rows")
    for b in BUCKETS:
        n = by[b]
        if n:
            print(f"{b:20} | {n:5} | {n / total:6.1%} | {never[b]:5} ({never[b] / n:.0%} of bucket)")
    n_never = sum(never.values())
    print(f"{'all':20} | {total:5} | 100.0% | {n_never:5} ({n_never / max(total, 1):.0%})")

    print("\nby day_type:")
    for day_type in sorted({r[1] for r in rows}):
        sub = [r for r in rows if r[1] == day_type]
        c = Counter(bucket(s, f) for _, _, s, f, _ in sub)
        nev = sum(r[4] for r in sub)
        print(f"  {day_type:8} n={len(sub):5}  " + "  ".join(f"{b}: {c[b] / len(sub):.0%}" for b in BUCKETS[:3])
              + f"  never had stop rows: {nev / len(sub):.0%}")


if __name__ == "__main__":
    main(*sys.argv[1:])
