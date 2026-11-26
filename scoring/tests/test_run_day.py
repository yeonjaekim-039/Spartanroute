from datetime import datetime

from scoring import cache
from scoring.cancellations import CancellationSighting
from scoring.delays import CANCELLED, OBSERVED
from scoring.gtfs import PACIFIC, scan_archive
from scoring.run_day import last_complete_service_date, process_agency_day, worst_routes

from .fixtures import D, SD, at, obs, write_archive


def test_process_agency_day_end_to_end(tmp_path):
    write_archive(tmp_path, "SC", "20261103", "20261116", "20261126")
    versions = scan_archive(tmp_path)["SC"]
    rows = [
        obs(stop_id="A", seq=1, dep=at("8:01:00")),
        obs(arr=at("8:12:00")),
        obs("T2", "A", 1, arr=at("25:10:00"), direction=1),
        obs("UNKNOWN", "A", 1, arr=at("8:00:00")),
    ]
    cancels = [CancellationSighting("SC", "TLOOP", SD, "99", at("8:30:00"), "CANCELED")]

    day = process_agency_day("SC", D, versions, rows, cancels)

    assert day.version.version == "20261116"  # 20261126 isn't published yet on the 18th
    assert [(v, chosen) for v, chosen, *_ in day.version_check] == [
        ("20261103", False), ("20261116", True), ("20261126", False)]
    _, _, n, in_trips, active = day.version_check[1]
    assert n == 4 and in_trips == 0.75 and active == 0.75   # UNKNOWN isn't in the feed
    assert (day.day.day_type, day.day.kind) == ("weekday", "normal")
    assert day.seen_trips == 4 and day.coverage == 1.0

    (tloop,) = day.outcomes
    assert tloop.scheduled_start == at("9:00:00") and tloop.last_stop_seen is None

    statuses = [r.status for r in day.results]
    assert statuses.count(OBSERVED) == 3 and statuses.count("unmatched") == 1
    assert statuses.count(CANCELLED) == 3   # TLOOP's three scheduled stops

    (route, n_trips, n_rows, med, p90), = worst_routes(day, min_trips=1)[:1]
    assert route == "22" and n_trips == 2 and n_rows == 3 and med == 60


def test_cache_round_trip(tmp_path):
    write_archive(tmp_path / "gtfs", "SC", "20261103")
    versions = scan_archive(tmp_path / "gtfs")["SC"]
    rows = [obs(arr=at("8:12:00"))]
    cancels = [CancellationSighting("SC", "TLOOP", SD, "99", at("8:30:00"), None, at("6:00:00"))]
    db = cache.connect(tmp_path / "c.sqlite")

    cache.save_raw(db, SD, rows, cancels)
    assert cache.has_raw(db, SD) and cache.load_raw(db, SD) == (rows, cancels)

    day = process_agency_day("SC", D, versions, rows, cancels)
    for _ in range(2):  # re-running a day replaces, never duplicates
        cache.save_results(db, "SC", SD, day.version.version, day.results, day.outcomes)
        cache.save_service_day(db, day.day, day.version_reason, day.seen_trips, day.coverage)
        cache.save_version_check(db, "SC", SD, day.version_check)
    cache.refresh_coverage_flags(db)
    assert db.execute("SELECT count(*), sum(status = 'cancelled') FROM obs_delay").fetchone() == (4, 3)
    assert db.execute("SELECT cancelled, schedule_relationship, scheduled_start FROM trip_outcome"
                      ).fetchall() == [(1, None, at("9:00:00"))]
    assert db.execute("SELECT day_type, kind, low_coverage FROM service_day").fetchall() == [
        ("weekday", "normal", 0)]


def test_last_complete_service_date():
    # Thanksgiving 10 am: the 25th's service day ended at ~3 am
    assert str(last_complete_service_date(datetime(2026, 11, 26, 10, tzinfo=PACIFIC))) == "2026-11-25"
    # 2 am on the 26th: the 25th is still running
    assert str(last_complete_service_date(datetime(2026, 11, 26, 2, tzinfo=PACIFIC))) == "2026-11-24"
