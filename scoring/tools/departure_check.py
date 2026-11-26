"""Are VTA departure times missing at random at timepoint stops?

Compares the arrival-delay distribution of timepoint rows that have a
departure_time with those that don't, over every cached, usable service date.
Reads the local cache and the GTFS archive only. Usage:
    python scoring/tools/departure_check.py
"""
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scoring.delays import CONFIRM_LEAD_S, local_hour  # noqa: E402
from scoring.gtfs import load_stop_times, parse_date, scan_archive, scheduled_epoch  # noqa: E402


def summarize(name, delays, extra=""):
    q = statistics.quantiles(delays, n=10, method="inclusive")
    early = sum(d < -60 for d in delays) / len(delays)
    late = sum(d > 300 for d in delays) / len(delays)
    print(f"{name:34} n={len(delays):7}  p10 {q[0] / 60:6.2f}  median {statistics.median(delays) / 60:5.2f}  "
          f"p90 {q[8] / 60:6.2f} min  P(>1m early) {early:5.1%}  P(>5m late) {late:5.1%}{extra}")


def main(cache_path="data/scoring/cache.sqlite", gtfs_root="data/gtfs"):
    db = sqlite3.connect(cache_path)
    archive = scan_archive(gtfs_root)
    versions = {v.version: v for v in archive["SC"]}
    days = db.execute("""SELECT start_date, gtfs_version FROM service_day
                         WHERE agency='SC' AND NOT low_coverage AND start_date IN
                         (SELECT start_date FROM extract_log) ORDER BY start_date""").fetchall()
    groups = defaultdict(list)       # (has_dep, position) -> arrival delays
    per_hour = defaultdict(Counter)  # hour -> has_dep counts
    for sd, version in days:
        d = parse_date(sd)
        # VTA always sends stop_sequence, so (trip_id, stop_sequence) joins straight to stop_times.
        rows = db.execute("""SELECT trip_id, stop_sequence, arrival_time, departure_time, last_seen
            FROM raw_stop_obs WHERE agency='SC' AND start_date=? AND arrival_time IS NOT NULL""",
                          (sd,)).fetchall()
        st = load_stop_times(versions[version].path, {r[0] for r in rows})
        index = {(tid, s.stop_sequence): (s, i, len(stops)) for tid, stops in st.items() for i, s in enumerate(stops)}
        for tid, seq, arr, dep, last_seen in rows:
            hit = index.get((tid, seq))
            if not hit or not hit[0].timepoint or arr - last_seen > CONFIRM_LEAD_S:
                continue  # not a timepoint, or not observed (240 s rule)
            stop, i, n = hit
            secs = stop.arrival_s if stop.arrival_s is not None else stop.departure_s
            sched = scheduled_epoch(d, secs)
            delay, hour = arr - sched, local_hour(sched)
            position = "first stop" if i == 0 else "last stop" if i == n - 1 else "intermediate"
            groups[(dep is not None, position)].append(delay)
            per_hour[hour][dep is not None] += 1
    print(f"VTA timepoint rows, observed, {len(days)} usable service dates\n")
    for position in ("first stop", "intermediate", "last stop"):
        for has_dep in (True, False):
            g = groups[(has_dep, position)]
            if len(g) > 10:
                summarize(f"{position:12} {'with' if has_dep else 'WITHOUT'} departure_time", g)
    total = {h: (c[True] + c[False]) for h, c in per_hour.items()}
    print("\nshare of timepoint rows missing departure_time, by scheduled hour:")
    print("  " + "  ".join(f"{h:02d}h {per_hour[h][False] / total[h]:.0%}" for h in sorted(total) if total[h] > 200))


if __name__ == "__main__":
    main(*sys.argv[1:])
