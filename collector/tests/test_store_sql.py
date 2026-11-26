"""Integration test against a real Postgres. Skipped unless TEST_DATABASE_URL is set
(CI sets it; locally: `docker compose up -d db` and export the URL)."""

import os

import pytest

from collector.parse import parse_trip_updates

DB_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")


def feed(delay, ts, t2_relationship="CANCELED"):
    return {
        "header": {"timestamp": str(ts)},
        "entity": [
            {"id": "1", "trip_update": {
                "trip": {"trip_id": "T1", "route_id": "22", "start_date": "20261105"},
                "stop_time_update": [{"stop_sequence": 1, "stop_id": "S1",
                                      "arrival": {"delay": delay, "time": str(ts + 600)}}],
            }},
            {"id": "2", "trip_update": {
                "trip": {"trip_id": "T2", "start_date": "20261105",
                         "schedule_relationship": t2_relationship}}},
        ],
    }


@pytest.fixture
def store():
    psycopg = pytest.importorskip("psycopg")
    from collector.store import Store

    s = Store(DB_URL)
    with s._conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS stop_observations, trip_cancellations, feed_polls")
    s._conn.commit()
    s.init_schema()
    s.init_schema()  # idempotent
    yield s
    s.close()


def test_upsert_keeps_first_and_latest_prediction(store):
    store.save(*parse_trip_updates(feed(60, 1000), "SC"))
    store.save(*parse_trip_updates(feed(240, 1100), "SC"))
    with store._conn.cursor() as cur:
        cur.execute("SELECT arrival_delay, first_arrival_delay, n_updates FROM stop_observations")
        assert cur.fetchall() == [(240, 60, 2)]
        cur.execute("SELECT count(*) FROM trip_cancellations")
        assert cur.fetchone() == (1,)


def test_log_poll(store):
    store.log_poll(agency="SC", status="ok", n_observations=3, duration_ms=12)
    with store._conn.cursor() as cur:
        cur.execute("SELECT agency, status, n_observations FROM feed_polls")
        assert cur.fetchall() == [("SC", "ok", 3)]


def test_cancellation_stores_latest_relationship(store):
    store.save(*parse_trip_updates(feed(60, 1000), "SC"))
    with store._conn.cursor() as cur:
        cur.execute("SELECT trip_id, schedule_relationship FROM trip_cancellations")
        assert cur.fetchall() == [("T2", "CANCELED")]
    store.save(*parse_trip_updates(feed(60, 1100, "DELETED"), "SC"))
    with store._conn.cursor() as cur:
        cur.execute("SELECT trip_id, schedule_relationship, feed_timestamp FROM trip_cancellations")
        assert cur.fetchall() == [("T2", "DELETED", 1100)]


OLD_CANCELLATIONS_TABLE = """
CREATE TABLE trip_cancellations (
    agency TEXT NOT NULL, trip_id TEXT NOT NULL, start_date TEXT NOT NULL,
    route_id TEXT, feed_timestamp BIGINT,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (agency, trip_id, start_date)
)
"""


def test_migration_adds_column_and_keeps_old_rows(store):
    # Recreate the table as it was before schedule_relationship existed.
    with store._conn.cursor() as cur:
        cur.execute("DROP TABLE trip_cancellations")
        cur.execute(OLD_CANCELLATIONS_TABLE)
        cur.execute("INSERT INTO trip_cancellations (agency, trip_id, start_date) "
                    "VALUES ('SC', 'OLD', '20261101')")
    store._conn.commit()

    store.init_schema()  # what the new collector runs at startup

    store.save(*parse_trip_updates(feed(60, 1000, "DELETED"), "SC"))
    with store._conn.cursor() as cur:
        cur.execute("SELECT trip_id, schedule_relationship FROM trip_cancellations ORDER BY trip_id")
        assert cur.fetchall() == [("OLD", None), ("T2", "DELETED")]
