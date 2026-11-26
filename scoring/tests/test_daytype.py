from datetime import date

import pytest

from scoring.daytype import MODIFIED_TRIP_SHARE, classify_day, coverage
from scoring.gtfs import load_schedule

from .fixtures import TRIPS, write_archive


@pytest.fixture(scope="module")
def schedule(tmp_path_factory):
    (path,) = write_archive(tmp_path_factory.mktemp("gtfs"), "SC", "20261103")
    return load_schedule(path)


@pytest.mark.parametrize("d, day_type, kind, main", [
    (date(2026, 11, 18), "weekday", "normal", "WK"),
    (date(2026, 11, 25), "weekday", "modified", "WK"),     # day before Thanksgiving: SCHOOL dropped
    (date(2026, 11, 26), "sunday", "holiday", "SUN"),      # Thanksgiving: Sunday/Holiday service
    (date(2026, 11, 22), "sunday", "normal", "SUN"),
])
def test_classify_day(schedule, d, day_type, kind, main):
    info = classify_day("SC", schedule, d)
    assert (info.day_type, info.kind, info.main_service) == (day_type, kind, main)


def test_scheduled_trip_count(schedule):
    # WK: T1, T2, TLOOP; SCHOOL: TS
    assert classify_day("SC", schedule, date(2026, 11, 18)).scheduled_trips == 4
    assert classify_day("SC", schedule, date(2026, 11, 25)).scheduled_trips == 3


def test_saturday_with_no_service(schedule):
    info = classify_day("SC", schedule, date(2026, 11, 21))
    assert (info.kind, info.day_type, info.dow_type, info.scheduled_trips) == (
        "no_service", None, "saturday", 0)


def test_calendar_dates_only_service_typed_by_name(tmp_path):
    # Make the added-only "Holiday" service the biggest one on 12-25.
    trips = TRIPS + "".join(f"22,HOLI,H{i},0\n" for i in range(10))
    (path,) = write_archive(tmp_path, "SC", "20261103", trips=trips)
    info = classify_day("SC", load_schedule(path), date(2026, 12, 25))
    assert (info.main_service, info.day_type, info.kind) == ("HOLI", "sunday", "holiday")


@pytest.mark.parametrize("scheduled, seen, ratio, low", [
    (1000, 900, 0.9, False), (1000, 499, 0.499, True), (1021, 17, 17 / 1021, True), (0, 5, None, False),
])
def test_coverage(scheduled, seen, ratio, low):
    r, is_low = coverage(scheduled, seen)
    assert is_low is low and (r == pytest.approx(ratio) if ratio is not None else r is None)


def test_small_routine_exception_is_not_modified(tmp_path):
    # 200 weekday trips; dropping the single SCHOOL trip on 11-25 changes 0.5%
    trips = TRIPS + "".join(f"22,WK,W{i},0\n" for i in range(200))
    (path,) = write_archive(tmp_path, "SC", "20261103", trips=trips)
    info = classify_day("SC", load_schedule(path), date(2026, 11, 25))
    assert info.trips_changed_share < MODIFIED_TRIP_SHARE
    assert (info.day_type, info.kind) == ("weekday", "normal")


def test_trips_changed_share(schedule):
    # 11-25: SCHOOL (1 trip) dropped out of 4 calendar trips
    assert classify_day("SC", schedule, date(2026, 11, 25)).trips_changed_share == 0.25
    assert classify_day("SC", schedule, date(2026, 11, 18)).trips_changed_share == 0.0
