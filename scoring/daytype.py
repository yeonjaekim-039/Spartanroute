"""day_type from the active service_ids, and low-coverage flags.

day_type is the type of the service that carries the most trips that day, read
from its calendar.txt weekday flags (Mon-Fri -> weekday, Sat -> saturday,
Sun -> sunday). On Thanksgiving VTA's only active service is Sunday/Holiday, so
the day is a "sunday" even though it's a Thursday.

kind:
  normal    calendar_dates changes < MODIFIED_TRIP_SHARE of the day's trips
  modified  bigger changes, but the main service matches the day of week
            (e.g. the day before Thanksgiving: school trips dropped)
  holiday   the main service is a different day type than the calendar day
  no_service nothing active

VTA uses calendar_dates on ordinary weekdays too (0.1-1.3% of trips in
Nov 2026), so "any exception" can't mean modified. Measured Nov 2026 VTA:
Veterans Day 1.46%, day before Thanksgiving 1.46%, day after 2.1%,
highest ordinary day 1.31%. The margin is thin: treat "modified" as a hint and
list known atypical days in special_dates.csv.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date

from .gtfs import CalendarRow, Schedule, active_services

# Below this share of scheduled trips seen in the feed, the day is unusable
# (e.g. BART 2026-11-14: polls "ok" but ~2% of trips present).
LOW_COVERAGE_RATIO = 0.5
# Share of the calendar.txt trips that calendar_dates adds or removes.
MODIFIED_TRIP_SHARE = 0.014


@dataclass(frozen=True)
class DayInfo:
    agency: str
    service_date: date
    version: str
    dow_type: str
    day_type: str | None
    kind: str
    main_service: str | None
    main_service_name: str
    active_services: tuple[str, ...]
    scheduled_trips: int
    n_exceptions: int
    trips_changed_share: float  # (added + removed) / calendar.txt-only trips


def dow_type(d: date) -> str:
    return {5: "saturday", 6: "sunday"}.get(d.weekday(), "weekday")


def calendar_type(row: CalendarRow | None) -> str | None:
    if row is None:
        return None
    weekdays, sat, sun = any(row.days[:5]), row.days[5], row.days[6]
    if weekdays and not sat and not sun:
        return "weekday"
    if sat and not weekdays and not sun:
        return "saturday"
    if sun and not weekdays and not sat:
        return "sunday"
    return None  # mixed or empty


def _name_type(name: str) -> str | None:
    n = name.lower()
    for word, kind in (("sunday", "sunday"), ("holiday", "sunday"), ("saturday", "saturday"),
                       ("weekday", "weekday")):
        if word in n:
            return kind
    return None


def trips_changed_share(schedule: Schedule, d: date, active: set[str]) -> float:
    per_service = Counter(t.service_id for t in schedule.trips.values())
    regular = {sid for sid, c in schedule.calendar.items()
               if c.start <= d <= c.end and c.days[d.weekday()]}
    base = sum(per_service[s] for s in regular)
    changed = sum(per_service[s] for s in active ^ regular)
    if base == 0:
        return 1.0 if changed else 0.0
    return changed / base


def classify_day(agency: str, schedule: Schedule, d: date) -> DayInfo:
    active = active_services(schedule, d)
    counts = Counter(t.service_id for t in schedule.trips.values() if t.service_id in active)
    n_exceptions = len(schedule.exceptions.get(d, {}))
    changed = trips_changed_share(schedule, d, active)
    base = dow_type(d)
    if not counts:
        return DayInfo(agency, d, schedule.version, base, None, "no_service", None, "",
                       tuple(sorted(active)), 0, n_exceptions, changed)

    main, _ = max(counts.items(), key=lambda kv: (kv[1], kv[0]))
    name = schedule.service_names.get(main, "")
    # Services that exist only in calendar_dates have no weekday flags: use the name.
    main_type = calendar_type(schedule.calendar.get(main)) or _name_type(name) or base

    if main_type != base:
        kind = "holiday"
    elif changed >= MODIFIED_TRIP_SHARE:
        kind = "modified"
    else:
        kind = "normal"
    return DayInfo(agency, d, schedule.version, base, main_type, kind, main, name,
                   tuple(sorted(active)), sum(counts.values()), n_exceptions, changed)


def coverage(scheduled_trips: int, seen_trips: int) -> tuple[float | None, bool]:
    """(seen / scheduled, is_low). seen = distinct trip_ids with stop rows or cancellations."""
    if scheduled_trips <= 0:
        return None, False
    ratio = seen_trips / scheduled_trips
    return ratio, ratio < LOW_COVERAGE_RATIO
