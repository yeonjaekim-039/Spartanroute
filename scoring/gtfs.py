"""Static GTFS: the version archive, version choice, calendars and stop_times.

Archive layout (written by collector.fetch_static): <root>/<agency>/<feed_version>.zip.
Versions of one feed usually share feed_start_date..feed_end_date, so those dates
alone can't pick between them. A feed_version that parses as YYYYMMDD is treated
as the publication date, and for each service date we use the newest version
published on or before it whose feed dates cover it.
"""

from __future__ import annotations

import csv
import io
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
_DAY_COLUMNS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def parse_date(value: str) -> date:
    return datetime.strptime(value.strip(), "%Y%m%d").date()


def parse_gtfs_time(value: str | None) -> int | None:
    """'25:10:05' -> seconds after the service day's reference point. Blank -> None."""
    if value is None or not value.strip():
        return None
    h, m, s = value.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def scheduled_epoch(service_date: date, seconds: int, tz: ZoneInfo = PACIFIC) -> int:
    """GTFS times count from "noon minus 12h" on the service date (local time).

    That reference is midnight except on daylight-saving change days, and it
    handles times past 24:00 for trips that run after midnight."""
    noon = datetime(service_date.year, service_date.month, service_date.day, 12, tzinfo=tz)
    return int(noon.timestamp()) - 12 * 3600 + seconds


def _rows(zf: zipfile.ZipFile, name: str) -> Iterable[dict[str, str]]:
    if name not in zf.namelist():
        return
    with zf.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))


# --------------------------------------------------------------------------- archive


@dataclass(frozen=True)
class FeedVersion:
    agency: str
    version: str  # archive file stem
    path: Path
    published: date
    start: date
    end: date
    published_from: str  # "feed_version" or "feed_start_date" (fallback)


def read_feed_version(agency: str, path: Path) -> FeedVersion:
    with zipfile.ZipFile(path) as zf:
        info = next(iter(_rows(zf, "feed_info.txt")), None)
    if not info:
        raise ValueError(f"{path}: no feed_info.txt, can't place it in time")
    start, end = parse_date(info["feed_start_date"]), parse_date(info["feed_end_date"])
    try:
        published, source = parse_date(info.get("feed_version") or ""), "feed_version"
    except ValueError:
        published, source = start, "feed_start_date"
    return FeedVersion(agency, path.stem, path, published, start, end, source)


def scan_archive(root: str | Path) -> dict[str, list[FeedVersion]]:
    """Every archived version per agency, oldest published first."""
    out: dict[str, list[FeedVersion]] = {}
    for agency_dir in sorted(p for p in Path(root).iterdir() if p.is_dir()):
        versions = [read_feed_version(agency_dir.name, z) for z in agency_dir.glob("*.zip")]
        if versions:
            out[agency_dir.name] = sorted(versions, key=lambda v: (v.published, v.version))
    return out


def covering_versions(versions: Iterable[FeedVersion], d: date) -> list[FeedVersion]:
    return [v for v in versions if v.start <= d <= v.end]


def choose_version(versions: Iterable[FeedVersion], d: date) -> tuple[FeedVersion | None, str]:
    """Newest version published on or before d whose feed dates cover d."""
    covering = covering_versions(versions, d)
    if not covering:
        return None, "no archived version covers this date"
    published = [v for v in covering if v.published <= d]
    if published:
        return max(published, key=lambda v: (v.published, v.version)), "newest published on or before"
    oldest = min(covering, key=lambda v: (v.published, v.version))
    return oldest, "none published by this date; oldest covering version"


# --------------------------------------------------------------------------- schedule


@dataclass(frozen=True)
class CalendarRow:
    days: tuple[bool, ...]  # Monday..Sunday
    start: date
    end: date


@dataclass(frozen=True)
class Trip:
    route_id: str
    service_id: str
    direction_id: int | None


@dataclass(frozen=True)
class StopTime:
    stop_sequence: int
    stop_id: str
    arrival_s: int | None
    departure_s: int | None
    # GTFS timepoint: 1 = exact time (buses hold here), 0 = approximate/interpolated.
    # Blank means exact when times are given (GTFS spec).
    timepoint: bool = True


@dataclass
class Schedule:
    version: str
    calendar: dict[str, CalendarRow]
    exceptions: dict[date, dict[str, int]]  # date -> service_id -> 1 (added) | 2 (removed)
    trips: dict[str, Trip]
    service_names: dict[str, str] = field(default_factory=dict)
    stop_times: dict[str, list[StopTime]] = field(default_factory=dict)


def load_schedule(path: str | Path, version: str = "") -> Schedule:
    """Everything except stop_times (see load_stop_times)."""
    with zipfile.ZipFile(path) as zf:
        calendar = {
            r["service_id"]: CalendarRow(
                tuple(r[c].strip() == "1" for c in _DAY_COLUMNS),
                parse_date(r["start_date"]),
                parse_date(r["end_date"]),
            )
            for r in _rows(zf, "calendar.txt")
        }
        exceptions: dict[date, dict[str, int]] = {}
        for r in _rows(zf, "calendar_dates.txt"):
            exceptions.setdefault(parse_date(r["date"]), {})[r["service_id"]] = int(r["exception_type"])
        trips = {
            r["trip_id"]: Trip(
                r["route_id"],
                r["service_id"],
                int(r["direction_id"]) if (r.get("direction_id") or "").strip() else None,
            )
            for r in _rows(zf, "trips.txt")
        }
        names = {
            r["service_id"]: r.get("service_description", "")
            for r in _rows(zf, "calendar_attributes.txt")
        }
    return Schedule(version or Path(path).stem, calendar, exceptions, trips, names)


def load_stop_times(path: str | Path, trip_ids: set[str]) -> dict[str, list[StopTime]]:
    """stop_times for just these trips, each list sorted by stop_sequence."""
    out: dict[str, list[StopTime]] = {}
    with zipfile.ZipFile(path) as zf:
        for r in _rows(zf, "stop_times.txt"):
            tid = r["trip_id"]
            if tid not in trip_ids:
                continue
            out.setdefault(tid, []).append(
                StopTime(
                    int(r["stop_sequence"]),
                    r["stop_id"],
                    parse_gtfs_time(r.get("arrival_time")),
                    parse_gtfs_time(r.get("departure_time")),
                    (r.get("timepoint") or "").strip() != "0",
                )
            )
    for stops in out.values():
        stops.sort(key=lambda s: s.stop_sequence)
    return out


def active_services(schedule: Schedule, d: date) -> set[str]:
    dow = d.weekday()
    active = {
        sid for sid, c in schedule.calendar.items() if c.start <= d <= c.end and c.days[dow]
    }
    for sid, kind in schedule.exceptions.get(d, {}).items():
        if kind == 1:
            active.add(sid)
        elif kind == 2:
            active.discard(sid)
    return active


def trip_match_rate(schedule: Schedule, trip_ids: set[str], d: date) -> tuple[float, float]:
    """(share of trip_ids in trips.txt, share whose service is active on d)."""
    if not trip_ids:
        return 0.0, 0.0
    active = active_services(schedule, d)
    known = [t for t in trip_ids if t in schedule.trips]
    running = [t for t in known if schedule.trips[t].service_id in active]
    return len(known) / len(trip_ids), len(running) / len(trip_ids)
