"""Compute delays for one service date and store them in the local cache.

Usage:
    python -m scoring.run_day 20261118            # extract (once), compute, cache, print sanity numbers
    python -m scoring.run_day 20261118 --refresh  # re-extract from the VM first
    python -m scoring.run_day --days              # day_type + coverage for every collected date

Needs the SSH tunnel on 127.0.0.1:5434 only when a day isn't cached yet.
"""

from __future__ import annotations

import argparse
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from . import cache
from .cancellations import (CancellationSighting, TripOutcome, apply_outcomes, last_stop_seen,
                            scheduled_starts, trip_outcomes)
from .daytype import DayInfo, classify_day, coverage, load_special_dates
from .delays import OBSERVED, DelayResult, Observation, compute_delay
from .gtfs import (PACIFIC, FeedVersion, Schedule, choose_version, covering_versions, load_schedule,
                   load_stop_times, parse_date, scan_archive, trip_match_rate)

DEFAULT_GTFS = Path("data/gtfs")
AGENCY_NAMES = {"SC": "VTA", "BA": "BART"}


@dataclass
class AgencyDay:
    agency: str
    service_date: date
    version: FeedVersion
    version_reason: str
    version_check: list[tuple[str, bool, int, float, float]]  # version, chosen, n, in_trips, active
    day: DayInfo
    seen_trips: int
    coverage: float | None
    results: list[DelayResult]
    outcomes: list[TripOutcome]


def last_complete_service_date(now: datetime | None = None) -> date:
    """Service days run until ~3 am the next morning."""
    now = now or datetime.now(PACIFIC)
    return (now - timedelta(hours=4)).date() - timedelta(days=1)


def process_agency_day(
    agency: str,
    d: date,
    versions: list[FeedVersion],
    obs: list[Observation],
    cancels: list[CancellationSighting],
    schedules: dict[str, Schedule] | None = None,
    special: dict[tuple[date, str], tuple[str, str]] | None = None,
) -> AgencyDay:
    """All the per-day computation for one agency. Reads GTFS zips, nothing else."""
    version, reason = choose_version(versions, d)
    if version is None:
        raise SystemExit(f"{agency} {d}: {reason}")
    schedules = schedules if schedules is not None else {}

    def sched(v: FeedVersion) -> Schedule:
        if v.version not in schedules:
            schedules[v.version] = load_schedule(v.path, v.version)
        return schedules[v.version]

    trip_ids = {o.trip_id for o in obs} | {c.trip_id for c in cancels}
    check = []
    for v in covering_versions(versions, d):
        in_trips, active = trip_match_rate(sched(v), trip_ids, d)
        check.append((v.version, v is version, len(trip_ids), in_trips, active))

    schedule = sched(version)
    stop_times = load_stop_times(version.path, trip_ids & schedule.trips.keys())

    results = [compute_delay(o, stop_times.get(o.trip_id), d) for o in obs]
    outcomes = trip_outcomes(cancels, last_stop_seen(obs), scheduled_starts(stop_times, d))
    results = apply_outcomes(results, outcomes, stop_times, schedule.trips, d)

    day = classify_day(agency, schedule, d, special)
    ratio = coverage(day.scheduled_trips, len(trip_ids))
    return AgencyDay(agency, d, version, reason, check, day, len(trip_ids), ratio, results, outcomes)


# --------------------------------------------------------------------------- reporting


def _quantiles(values: list[int]) -> tuple[float, float]:
    if len(values) < 2:
        return (float(values[0]), float(values[0])) if values else (float("nan"), float("nan"))
    q = statistics.quantiles(values, n=10, method="inclusive")
    return statistics.median(values), q[8]


def report(day: AgencyDay, relative: float | None = None, low: bool = False, out=sys.stdout) -> None:
    a = day.agency
    p = lambda *s: print(*s, file=out)  # noqa: E731
    p(f"\n=== {AGENCY_NAMES.get(a, a)} ({a}) {day.service_date}")
    p(f"GTFS version {day.version.version}: {day.version_reason}")
    for v, chosen, n, in_trips, active in day.version_check:
        mark = "*" if chosen else " "
        p(f"  {mark} {v}: {in_trips:6.1%} of {n} trip_ids in trips.txt, {active:6.1%} with service active")
    d = day.day
    p(f"day_type {d.day_type} ({d.kind}{': ' + d.note if d.note else ''}); main service {d.main_service} '{d.main_service_name}', "
      f"{d.scheduled_trips} scheduled trips; calendar_dates changes {d.trips_changed_share:.1%} of trips")
    cov = f"{day.coverage:.1%}" if day.coverage is not None else "n/a"
    rel = f", {relative:.2f}x the {d.day_type} median" if relative is not None else ""
    p(f"coverage {day.seen_trips} trips seen / {d.scheduled_trips} scheduled = {cov}{rel}"
      + ("  ** LOW **" if low else ""))

    real = [r for r in day.results if r.match != "schedule_only"]
    p(f"stop rows {len(real)}; matched to schedule: "
      + ", ".join(f"{k} {v}" for k, v in Counter(r.match for r in real).most_common()))
    p("status: " + ", ".join(f"{k} {v} ({v / len(day.results):.1%})"
                             for k, v in Counter(r.status for r in day.results).most_common()))

    n_c = sum(o.cancelled for o in day.outcomes)
    rel = Counter(o.schedule_relationship for o in day.outcomes if o.cancelled)
    p(f"cancellation sightings {len(day.outcomes)}: {n_c} cancelled "
      f"({dict(rel)}), {len(day.outcomes) - n_c} ran after all")

    delays = [r.delay_s for r in day.results if r.status == OBSERVED]
    med, p90 = _quantiles(delays)
    p(f"observed delay: n={len(delays)}  median {med / 60:.2f} min  p90 {p90 / 60:.2f} min")


def worst_routes(day: AgencyDay, k: int = 5, min_trips: int = 10) -> list[tuple[str, int, int, float, float]]:
    by_route: dict[str, list[int]] = defaultdict(list)
    trips: dict[str, set[str]] = defaultdict(set)
    for r in day.results:
        if r.status == OBSERVED and r.route_id:
            by_route[r.route_id].append(r.delay_s)
            trips[r.route_id].add(r.trip_id)
    rows = []
    for route, values in by_route.items():
        if len(trips[route]) >= min_trips:
            med, p90 = _quantiles(values)
            rows.append((route, len(trips[route]), len(values), med, p90))
    return sorted(rows, key=lambda r: r[4], reverse=True)[:k]


# --------------------------------------------------------------------------- CLI


def run_day(start_date: str, gtfs_root: Path, cache_path: Path, refresh: bool,
            special_path: Path | None = None) -> list[tuple[AgencyDay, float | None, bool]]:
    d = parse_date(start_date)
    if d > last_complete_service_date():
        raise SystemExit(f"{start_date} isn't a completed service date yet")
    db = cache.connect(cache_path)
    if refresh or not cache.has_raw(db, start_date):
        from . import extract
        conn = extract.connect()
        try:
            obs, cancels = extract.fetch_day(conn, start_date)
        finally:
            conn.close()
        cache.save_raw(db, start_date, obs, cancels)
        print(f"extracted {len(obs)} stop rows, {len(cancels)} cancellations for {start_date}")
    else:
        obs, cancels = cache.load_raw(db, start_date)
        print(f"using cached snapshot: {len(obs)} stop rows, {len(cancels)} cancellations")

    archive = scan_archive(gtfs_root)
    special = load_special_dates(special_path) if special_path else load_special_dates()
    days = []
    for agency in sorted(archive):
        a_obs = [o for o in obs if o.agency == agency]
        a_cancels = [c for c in cancels if c.agency == agency]
        day = process_agency_day(agency, d, archive[agency], a_obs, a_cancels, special=special)
        cache.save_results(db, agency, start_date, day.version.version, day.results, day.outcomes)
        cache.save_service_day(db, day.day, day.version_reason, day.seen_trips, day.coverage)
        cache.save_version_check(db, agency, start_date, day.version_check)
        days.append(day)
    cache.refresh_coverage_flags(db)
    out = [(day, *cache.coverage_flag(db, day.agency, start_date)) for day in days]
    db.close()
    return out


def classify_all_days(gtfs_root: Path, cache_path: Path) -> None:
    """day_type and coverage for every collected service date (one light query)."""
    from . import extract
    conn = extract.connect()
    try:
        rows = extract.fetch_trips_per_day(conn)
    finally:
        conn.close()
    archive = scan_archive(gtfs_root)
    special = load_special_dates()
    schedules: dict[tuple[str, str], Schedule] = {}
    db = cache.connect(cache_path)
    last = last_complete_service_date()
    for agency, start_date, seen in rows:
        d = parse_date(start_date)
        if agency not in archive or d > last:
            continue
        v, reason = choose_version(archive[agency], d)
        if v is None:
            continue
        key = (agency, v.version)
        if key not in schedules:
            schedules[key] = load_schedule(v.path, v.version)
        info = classify_day(agency, schedules[key], d, special)
        cache.save_service_day(db, info, reason, seen, coverage(info.scheduled_trips, seen))
    cache.refresh_coverage_flags(db)
    print("agency | date     | dow | day_type | kind       | changed | sched | seen  | coverage | vs median")
    for (agency, start_date, day_type, kind, changed, sched, seen, cov, rel, low) in db.execute(
            "SELECT agency, start_date, day_type, kind, trips_changed_share, scheduled_trips, "
            "seen_trips, coverage, relative_coverage, low_coverage FROM service_day ORDER BY start_date, agency"):
        d = parse_date(start_date)
        cov_s = "n/a" if cov is None else f"{cov:7.1%}"
        rel_s = "n/a" if rel is None else f"{rel:5.2f}x"
        print(f"{agency:6} | {start_date} | {d:%a} | {day_type or '-':8} | {kind:10} | {changed:7.1%} | "
              f"{sched:5} | {seen:5} | {cov_s}  | {rel_s}{'  LOW' if low else ''}")
    db.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("start_date", nargs="?", help="service date YYYYMMDD")
    ap.add_argument("--days", action="store_true", help="classify every collected date")
    ap.add_argument("--refresh", action="store_true", help="re-extract the day from the VM")
    ap.add_argument("--gtfs", type=Path, default=DEFAULT_GTFS)
    ap.add_argument("--cache", type=Path, default=cache.DEFAULT_PATH)
    args = ap.parse_args(argv)

    if args.days:
        classify_all_days(args.gtfs, args.cache)
        return 0
    if not args.start_date:
        ap.error("give a service date or --days")

    for day, relative, low in run_day(args.start_date, args.gtfs, args.cache, args.refresh):
        report(day, relative, low)
        if day.agency == "SC":
            print("\nworst 5 VTA routes by p90 (observed rows, routes with >= 10 trips):")
            print("route     | trips | rows  | median_min | p90_min")
            for route, n_trips, n, med, p90 in worst_routes(day):
                print(f"{route:9} | {n_trips:5} | {n:5} | {med / 60:10.2f} | {p90 / 60:7.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
