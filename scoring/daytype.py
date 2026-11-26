"""day_type from the active service_ids, special dates, and low-coverage flags.

day_type is the type of the service that carries the most trips that day, read
from its calendar.txt weekday flags (Mon-Fri -> weekday, Sat -> saturday,
Sun -> sunday). On Thanksgiving VTA's only active service is Sunday/Holiday, so
the day is a "sunday" even though it's a Thursday.

kind:
  holiday     from GTFS: the main service is a different day type than the
              calendar day (Thanksgiving)
  <csv kind>  from scoring/data/special_dates.csv: modified | disruption | atypical
              (columns date, agency, kind, note; blank agency = every agency, and an
              agency-specific row wins over a blank one)
  normal      otherwise
  no_service  nothing active

trips_changed_share (how much calendar_dates changes the day's trips) is kept
as information only. VTA changes 0.1-1.3% of trips on ordinary weekdays and
~1.5% on reduced days, too close to classify on.

Coverage policy: days stay in the data unless coverage is low. Coverage is
judged relative to the agency's median for the same day_type, because the
feeds differ (BART's realtime feed carries ~2/3 of scheduled trips on a normal
day, VTA's ~97%).
"""

from __future__ import annotations

import csv
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .gtfs import CalendarRow, Schedule, active_services, parse_date

SPECIAL_DATES_PATH = Path(__file__).resolve().parent / "data" / "special_dates.csv"
SPECIAL_KINDS = ("modified", "disruption", "atypical")

# A day is low coverage below this fraction of its agency + day_type median.
MIN_RELATIVE_COVERAGE = 0.75
# With fewer comparable days the median isn't trustworthy: fall back to a flat floor.
MIN_DAYS_FOR_MEDIAN = 3
FALLBACK_COVERAGE = 0.5


@dataclass(frozen=True)
class DayInfo:
    agency: str
    service_date: date
    version: str
    dow_type: str
    day_type: str | None
    kind: str
    note: str
    main_service: str | None
    main_service_name: str
    active_services: tuple[str, ...]
    scheduled_trips: int
    n_exceptions: int
    trips_changed_share: float  # (added + removed) / calendar.txt-only trips


# --------------------------------------------------------------------------- special dates


SpecialDates = Mapping[tuple[date, str], tuple[str, str]]  # (date, agency or "") -> (kind, note)


def load_special_dates(path: str | Path = SPECIAL_DATES_PATH) -> dict[tuple[date, str], tuple[str, str]]:
    """(date, agency) -> (kind, note); agency "" = every agency. Missing file -> {}."""
    path = Path(path)
    if not path.exists():
        return {}
    out: dict[tuple[date, str], tuple[str, str]] = {}
    with open(path, newline="", encoding="utf-8") as f:
        for line_no, row in enumerate(csv.DictReader(f), start=2):
            d = parse_date(row["date"].replace("-", ""))
            agency = (row.get("agency") or "").strip().upper()
            kind = row["kind"].strip()
            if kind not in SPECIAL_KINDS:
                raise ValueError(f"{path}:{line_no}: unknown kind {kind!r}, expected one of {SPECIAL_KINDS}")
            if (d, agency) in out:
                raise ValueError(f"{path}:{line_no}: {d} {agency or '(all agencies)'} listed twice")
            out[(d, agency)] = (kind, (row.get("note") or "").strip())
    return out


def special_for(special: SpecialDates | None, d: date, agency: str) -> tuple[str | None, str]:
    special = special or {}
    return special.get((d, agency.upper())) or special.get((d, "")) or (None, "")


# --------------------------------------------------------------------------- day type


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


def classify_day(
    agency: str, schedule: Schedule, d: date,
    special: SpecialDates | None = None,
) -> DayInfo:
    active = active_services(schedule, d)
    counts = Counter(t.service_id for t in schedule.trips.values() if t.service_id in active)
    n_exceptions = len(schedule.exceptions.get(d, {}))
    changed = trips_changed_share(schedule, d, active)
    special_kind, note = special_for(special, d, agency)
    base = dow_type(d)
    if not counts:
        return DayInfo(agency, d, schedule.version, base, None, "no_service", note, None, "",
                       tuple(sorted(active)), 0, n_exceptions, changed)

    main, _ = max(counts.items(), key=lambda kv: (kv[1], kv[0]))
    name = schedule.service_names.get(main, "")
    # Services that exist only in calendar_dates have no weekday flags: use the name.
    main_type = calendar_type(schedule.calendar.get(main)) or _name_type(name) or base

    if main_type != base:
        kind = "holiday"
    elif special_kind:
        kind = special_kind
    else:
        kind = "normal"
    return DayInfo(agency, d, schedule.version, base, main_type, kind, note, main, name,
                   tuple(sorted(active)), sum(counts.values()), n_exceptions, changed)


# --------------------------------------------------------------------------- coverage


def coverage(scheduled_trips: int, seen_trips: int) -> float | None:
    """seen / scheduled. seen = distinct trip_ids with stop rows or cancellations."""
    if scheduled_trips <= 0:
        return None
    return seen_trips / scheduled_trips


def flag_low_coverage(
    rows: Iterable[tuple[str, str, str | None, float | None]],
) -> dict[tuple[str, str], tuple[float | None, bool]]:
    """rows: (agency, start_date, day_type, coverage).

    Returns (agency, start_date) -> (coverage / median for agency + day_type, is_low)."""
    rows = list(rows)
    groups: dict[tuple[str, str | None], list[float]] = defaultdict(list)
    for agency, _, day_type, cov in rows:
        if cov is not None:
            groups[(agency, day_type)].append(cov)

    out = {}
    for agency, start_date, day_type, cov in rows:
        if cov is None:
            out[(agency, start_date)] = (None, False)
            continue
        peers = groups[(agency, day_type)]
        if len(peers) < MIN_DAYS_FOR_MEDIAN:
            out[(agency, start_date)] = (None, cov < FALLBACK_COVERAGE)
            continue
        rel = cov / statistics.median(peers)
        out[(agency, start_date)] = (rel, rel < MIN_RELATIVE_COVERAGE)
    return out
