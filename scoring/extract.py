"""Read-only pulls from the collector DB on the VM (over the SSH tunnel).

Scoring never writes to that database: every session is read-only with a
statement timeout, and results go to the local cache (cache.py).
"""

from __future__ import annotations

import os

from .cancellations import CancellationSighting
from .delays import Observation

OBS_SQL = """
SELECT agency, trip_id, start_date, stop_id, stop_sequence, route_id, direction_id,
       arrival_time, arrival_delay, departure_time, departure_delay, stop_relationship,
       extract(epoch FROM last_seen_at)::bigint
FROM stop_observations
WHERE start_date = %s
"""

CANCEL_SQL = """
SELECT agency, trip_id, start_date, route_id,
       extract(epoch FROM last_seen_at)::bigint, schedule_relationship,
       extract(epoch FROM first_seen_at)::bigint
FROM trip_cancellations
WHERE start_date = %s
"""

# Distinct trips seen per agency and service date, from stop rows or cancellations.
TRIPS_PER_DAY_SQL = """
SELECT agency, start_date, count(*) FROM (
    SELECT agency, start_date, trip_id FROM stop_observations
    UNION
    SELECT agency, start_date, trip_id FROM trip_cancellations
) t GROUP BY 1, 2 ORDER BY 2, 1
"""


def connect():
    import psycopg

    conn = psycopg.connect(
        host="localhost",
        hostaddr="127.0.0.1",  # the tunnel, not some other local Postgres
        port=int(os.environ.get("PGPORT", "5434")),
        dbname=os.environ.get("PGDATABASE", "spartanroute"),
        user=os.environ.get("PGUSER", "spartanroute"),
        options="-c default_transaction_read_only=on -c statement_timeout=180000",
    )
    conn.read_only = True
    return conn


def fetch_day(conn, start_date: str) -> tuple[list[Observation], list[CancellationSighting]]:
    with conn.cursor() as cur:
        cur.execute(OBS_SQL, (start_date,))
        obs = [Observation(*row) for row in cur.fetchall()]
        cur.execute(CANCEL_SQL, (start_date,))
        cancels = [CancellationSighting(*row) for row in cur.fetchall()]
    conn.rollback()
    return obs, cancels


def fetch_trips_per_day(conn) -> list[tuple[str, str, int]]:
    with conn.cursor() as cur:
        cur.execute(TRIPS_PER_DAY_SQL)
        rows = cur.fetchall()
    conn.rollback()
    return rows
