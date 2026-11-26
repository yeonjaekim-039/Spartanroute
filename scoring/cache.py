"""Local SQLite cache for raw snapshots and computed results.

Default location: data/scoring/cache.sqlite (gitignored). Everything is keyed by
service date; writes replace one (service date[, agency]) in a single
transaction, so re-running a day is idempotent.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable
from dataclasses import astuple, fields
from pathlib import Path

from .cancellations import CancellationSighting, TripOutcome
from .daytype import DayInfo, flag_low_coverage
from .delays import DelayResult, Observation

DEFAULT_PATH = Path("data/scoring/cache.sqlite")

SCHEMA = """
CREATE TABLE IF NOT EXISTS extract_log (
    start_date TEXT PRIMARY KEY, extracted_at INTEGER, n_obs INTEGER, n_cancels INTEGER
);
CREATE TABLE IF NOT EXISTS raw_stop_obs (
    agency TEXT, trip_id TEXT, start_date TEXT, stop_id TEXT, stop_sequence INTEGER,
    route_id TEXT, direction_id INTEGER, arrival_time INTEGER, arrival_delay INTEGER,
    departure_time INTEGER, departure_delay INTEGER, stop_relationship TEXT, last_seen INTEGER
);
CREATE INDEX IF NOT EXISTS raw_stop_obs_day ON raw_stop_obs (start_date, agency);
CREATE TABLE IF NOT EXISTS raw_cancellations (
    agency TEXT, trip_id TEXT, start_date TEXT, route_id TEXT, last_seen INTEGER,
    schedule_relationship TEXT, first_seen INTEGER
);
CREATE INDEX IF NOT EXISTS raw_cancellations_day ON raw_cancellations (start_date, agency);

CREATE TABLE IF NOT EXISTS obs_delay (
    agency TEXT, trip_id TEXT, start_date TEXT, stop_id TEXT, stop_sequence INTEGER,
    gtfs_stop_sequence INTEGER, route_id TEXT, direction_id INTEGER, event TEXT,
    event_time INTEGER, scheduled_time INTEGER, delay_s INTEGER, delay_source TEXT,
    lead_s INTEGER, match TEXT, status TEXT, sched_hour INTEGER,
    dep_delay_s INTEGER, dep_source TEXT, timepoint INTEGER, gtfs_version TEXT
);
CREATE INDEX IF NOT EXISTS obs_delay_day ON obs_delay (start_date, agency);
CREATE INDEX IF NOT EXISTS obs_delay_bucket ON obs_delay (agency, route_id, stop_id, sched_hour);
CREATE TABLE IF NOT EXISTS trip_outcome (
    agency TEXT, trip_id TEXT, start_date TEXT, route_id TEXT, cancelled INTEGER,
    schedule_relationship TEXT, last_cancel_seen INTEGER, last_stop_seen INTEGER,
    first_cancel_seen INTEGER, scheduled_start INTEGER,
    PRIMARY KEY (agency, trip_id, start_date)
);
CREATE TABLE IF NOT EXISTS service_day (
    agency TEXT, start_date TEXT, gtfs_version TEXT, version_reason TEXT,
    dow_type TEXT, day_type TEXT, kind TEXT, note TEXT, main_service TEXT, main_service_name TEXT,
    active_services TEXT, scheduled_trips INTEGER, n_exceptions INTEGER,
    trips_changed_share REAL, seen_trips INTEGER, coverage REAL,
    relative_coverage REAL, low_coverage INTEGER,
    PRIMARY KEY (agency, start_date)
);
CREATE TABLE IF NOT EXISTS gtfs_version_check (
    agency TEXT, start_date TEXT, gtfs_version TEXT, chosen INTEGER, n_trip_ids INTEGER,
    in_trips REAL, service_active REAL,
    PRIMARY KEY (agency, start_date, gtfs_version)
);
"""


def connect(path: str | Path = DEFAULT_PATH) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    return conn


def _insert(conn: sqlite3.Connection, table: str, rows: Iterable[tuple], width: int) -> None:
    conn.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * width)})", rows)


# --------------------------------------------------------------------------- raw snapshots


def has_raw(conn: sqlite3.Connection, start_date: str) -> bool:
    return conn.execute("SELECT 1 FROM extract_log WHERE start_date = ?", (start_date,)).fetchone() is not None


def save_raw(conn, start_date: str, obs: list[Observation], cancels: list[CancellationSighting]) -> None:
    with conn:
        conn.execute("DELETE FROM raw_stop_obs WHERE start_date = ?", (start_date,))
        conn.execute("DELETE FROM raw_cancellations WHERE start_date = ?", (start_date,))
        _insert(conn, "raw_stop_obs", (astuple(o) for o in obs), len(fields(Observation)))
        _insert(conn, "raw_cancellations", (astuple(c) for c in cancels), len(fields(CancellationSighting)))
        conn.execute("INSERT OR REPLACE INTO extract_log VALUES (?, ?, ?, ?)",
                     (start_date, int(time.time()), len(obs), len(cancels)))


def load_raw(conn, start_date: str) -> tuple[list[Observation], list[CancellationSighting]]:
    obs = [Observation(*r) for r in conn.execute(
        "SELECT * FROM raw_stop_obs WHERE start_date = ?", (start_date,))]
    cancels = [CancellationSighting(*r) for r in conn.execute(
        "SELECT * FROM raw_cancellations WHERE start_date = ?", (start_date,))]
    return obs, cancels


# --------------------------------------------------------------------------- results


def save_results(
    conn, agency: str, start_date: str, version: str,
    results: list[DelayResult], outcomes: list[TripOutcome],
) -> None:
    with conn:
        for table in ("obs_delay", "trip_outcome"):
            conn.execute(f"DELETE FROM {table} WHERE agency = ? AND start_date = ?", (agency, start_date))
        _insert(conn, "obs_delay", (astuple(r) + (version,) for r in results), len(fields(DelayResult)) + 1)
        _insert(conn, "trip_outcome",
                ((o.agency, o.trip_id, o.start_date, o.route_id, int(o.cancelled),
                  o.schedule_relationship, o.last_cancel_seen, o.last_stop_seen,
                  o.first_cancel_seen, o.scheduled_start) for o in outcomes), 10)


def save_service_day(conn, info: DayInfo, version_reason: str, seen_trips: int,
                     coverage: float | None) -> None:
    """relative_coverage / low_coverage are filled in by refresh_coverage_flags."""
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO service_day VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (info.agency, info.service_date.strftime("%Y%m%d"), info.version, version_reason,
             info.dow_type, info.day_type, info.kind, info.note, info.main_service,
             info.main_service_name, ",".join(info.active_services), info.scheduled_trips,
             info.n_exceptions, info.trips_changed_share, seen_trips, coverage, None, None),
        )


def refresh_coverage_flags(conn) -> None:
    """Recompute relative coverage for every cached day (it depends on the other days)."""
    rows = conn.execute("SELECT agency, start_date, day_type, coverage FROM service_day").fetchall()
    flags = flag_low_coverage(rows)
    with conn:
        conn.executemany(
            "UPDATE service_day SET relative_coverage = ?, low_coverage = ? WHERE agency = ? AND start_date = ?",
            [(rel, int(low), agency, sd) for (agency, sd), (rel, low) in flags.items()],
        )


def coverage_flag(conn, agency: str, start_date: str) -> tuple[float | None, bool]:
    row = conn.execute("SELECT relative_coverage, low_coverage FROM service_day "
                       "WHERE agency = ? AND start_date = ?", (agency, start_date)).fetchone()
    return (row[0], bool(row[1])) if row else (None, False)


def save_version_check(conn, agency: str, start_date: str,
                       rows: list[tuple[str, bool, int, float, float]]) -> None:
    with conn:
        conn.execute("DELETE FROM gtfs_version_check WHERE agency = ? AND start_date = ?", (agency, start_date))
        _insert(conn, "gtfs_version_check",
                ((agency, start_date, v, int(chosen), n, a, b) for v, chosen, n, a, b in rows), 7)
