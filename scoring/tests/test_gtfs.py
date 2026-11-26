from datetime import date, datetime, timezone

import pytest

from scoring.gtfs import (active_services, choose_version, load_schedule, load_stop_times,
                          parse_gtfs_time, read_feed_version, scan_archive, scheduled_epoch,
                          trip_match_rate)

from .fixtures import D, write_archive


def utc(*args) -> int:
    return int(datetime(*args, tzinfo=timezone.utc).timestamp())


def test_parse_gtfs_time():
    assert parse_gtfs_time("5:47:00") == 5 * 3600 + 47 * 60
    assert parse_gtfs_time("25:10:05") == 25 * 3600 + 10 * 60 + 5  # after midnight
    assert parse_gtfs_time("") is None and parse_gtfs_time(None) is None


def test_scheduled_epoch_normal_day():
    # 2026-11-18 08:00 PST = 16:00 UTC
    assert scheduled_epoch(D, 8 * 3600) == utc(2026, 11, 18, 16)
    # 25:10 belongs to the 18th's service day but happens on the 19th, 01:10 PST
    assert scheduled_epoch(D, 25 * 3600 + 600) == utc(2026, 11, 19, 9, 10)


def test_scheduled_epoch_on_dst_change_uses_noon_minus_12h():
    # 2026-11-01: clocks fall back at 2 am. 08:00 local that day is PST = 16:00 UTC.
    assert scheduled_epoch(date(2026, 11, 1), 8 * 3600) == utc(2026, 11, 1, 16)


def test_scan_archive_and_feed_version(tmp_path):
    write_archive(tmp_path, "SC", "20261116", "20261103")
    write_archive(tmp_path, "BA", "20261019")
    archive = scan_archive(tmp_path)
    assert [v.version for v in archive["SC"]] == ["20261103", "20261116"]  # oldest first
    v = archive["SC"][1]
    assert (v.published, v.start, v.end, v.published_from) == (
        date(2026, 11, 16), date(2026, 10, 26), date(2027, 1, 10), "feed_version")


def test_non_date_feed_version_falls_back_to_feed_start(tmp_path):
    (path,) = write_archive(tmp_path, "SC", "v7", start="20261101")
    v = read_feed_version("SC", path)
    assert v.published == date(2026, 11, 1) and v.published_from == "feed_start_date"


@pytest.fixture
def versions(tmp_path):
    write_archive(tmp_path, "SC", "20261103", "20261116")
    write_archive(tmp_path, "SC", "20261201", start="20261201")  # published and starting later
    return scan_archive(tmp_path)["SC"]


@pytest.mark.parametrize("day, expected, reason", [
    (date(2026, 11, 10), "20261103", "newest published on or before"),
    (date(2026, 11, 16), "20261116", "newest published on or before"),  # same day counts
    (date(2026, 11, 18), "20261116", "newest published on or before"),
    (date(2026, 12, 5), "20261201", "newest published on or before"),
    (date(2026, 10, 28), "20261103", "none published by this date; oldest covering version"),
])
def test_choose_version(versions, day, expected, reason):
    v, why = choose_version(versions, day)
    assert (v.version, why) == (expected, reason)


def test_choose_version_nothing_covers(versions):
    assert choose_version(versions, date(2027, 3, 1)) == (None, "no archived version covers this date")


@pytest.fixture
def schedule(tmp_path):
    (path,) = write_archive(tmp_path, "SC", "20261103")
    return load_schedule(path), path


def test_active_services(schedule):
    s, _ = schedule
    assert active_services(s, D) == {"WK", "SCHOOL"}
    assert active_services(s, date(2026, 11, 25)) == {"WK"}           # SCHOOL removed
    assert active_services(s, date(2026, 11, 26)) == {"SUN"}          # Thanksgiving
    assert active_services(s, date(2026, 11, 22)) == {"SUN"}          # plain Sunday
    assert active_services(s, date(2026, 12, 25)) == {"WK", "SCHOOL", "HOLI"}  # added-only service


def test_load_schedule_and_stop_times(schedule):
    s, path = schedule
    assert s.trips["T2"].direction_id == 1 and s.trips["T2"].service_id == "WK"
    assert s.service_names["SUN"] == "Sunday/Holiday"
    st = load_stop_times(path, {"T1", "TLOOP", "nope"})
    assert set(st) == {"T1", "TLOOP"}
    assert [x.stop_id for x in st["T1"]] == ["A", "B", "C"]
    assert st["T1"][1].departure_s == 8 * 3600 + 10 * 60 + 30


def test_trip_match_rate(schedule):
    s, _ = schedule
    # T1 runs, TSUN exists but isn't active on a Wednesday, X isn't in the feed
    assert trip_match_rate(s, {"T1", "TSUN", "X", "T2"}, D) == (0.75, 0.5)
    assert trip_match_rate(s, set(), D) == (0.0, 0.0)
