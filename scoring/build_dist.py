"""Build per-stop outcomes and all distribution levels from the local cache.

Usage:
    python -m scoring.build_dist            # every cached, usable service date
No VM access: reads obs_delay / service_day (from run_day) and the GTFS archive.
Low-coverage days are skipped; everything else (disruptions, modified days,
holidays under their GTFS day_type) is included.
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import astuple, fields
from pathlib import Path

from . import cache, distributions
from .delays import DelayResult
from .gtfs import Schedule, StopTime, active_services, load_schedule, load_stop_times, parse_date, scan_archive
from .outcomes import StopOutcome, build_outcomes

STOP_OUTCOME_SQL = """
CREATE TABLE IF NOT EXISTS stop_outcome (
    agency TEXT, trip_id TEXT, start_date TEXT, route_id TEXT, direction_id INTEGER, stop_id TEXT,
    fifth INTEGER, sched_hour INTEGER, day_type TEXT, outcome TEXT, arr_delay_s INTEGER,
    dep_delay_s INTEGER, dep_source TEXT, eff_delay_s INTEGER, no_next_bus INTEGER, next_trip_id TEXT
);
"""


def usable_days(db) -> list[tuple[str, str, str]]:
    return db.execute("""
        SELECT s.agency, s.start_date, s.day_type FROM service_day s
        WHERE NOT s.low_coverage AND s.day_type IS NOT NULL
          AND EXISTS (SELECT 1 FROM obs_delay o WHERE o.agency = s.agency AND o.start_date = s.start_date)
        ORDER BY s.start_date, s.agency""").fetchall()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--gtfs", type=Path, default=Path("data/gtfs"))
    ap.add_argument("--cache", type=Path, default=cache.DEFAULT_PATH)
    args = ap.parse_args(argv)

    db = cache.connect(args.cache)
    db.executescript(STOP_OUTCOME_SQL)
    archive = {a: {v.version: v for v in vs} for a, vs in scan_archive(args.gtfs).items()}
    schedules: dict[tuple[str, str], tuple[Schedule, dict[str, list[StopTime]]]] = {}
    n_fields = len(fields(DelayResult))
    t0 = time.time()

    with db:
        db.execute("DELETE FROM stop_outcome")
    days = usable_days(db)
    for agency, start_date, day_type in days:
        rows = db.execute("SELECT * FROM obs_delay WHERE agency = ? AND start_date = ?",
                          (agency, start_date)).fetchall()
        version = rows[0][-1]
        results = [DelayResult(*r[:n_fields]) for r in rows]
        if (agency, version) not in schedules:
            v = archive[agency][version]
            sched = load_schedule(v.path, version)
            schedules[(agency, version)] = (sched, load_stop_times(v.path, set(sched.trips)))
        sched, stop_times = schedules[(agency, version)]
        d = parse_date(start_date)
        active = active_services(sched, d)
        active_trips = {t for t, trip in sched.trips.items() if trip.service_id in active}
        outcomes = build_outcomes(results, sched.trips, stop_times, active_trips, d, day_type)
        with db:
            db.executemany(f"INSERT INTO stop_outcome VALUES ({','.join('?' * len(fields(StopOutcome)))})",
                           (astuple(o) for o in outcomes))
        print(f"{agency} {start_date} {day_type:8} {len(outcomes):7} stop outcomes")

    print(f"outcomes done in {time.time() - t0:.0f}s; building distributions...")
    t1 = time.time()
    per_level = distributions.build(db)
    print(f"buckets per level: {per_level} ({time.time() - t1:.0f}s)")
    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
