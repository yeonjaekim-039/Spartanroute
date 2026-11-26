from datetime import date

import pytest

from scoring.daytype import classify_day, coverage, flag_low_coverage, load_special_dates
from scoring.gtfs import load_schedule

from .fixtures import TRIPS, write_archive


@pytest.fixture(scope="module")
def schedule(tmp_path_factory):
    (path,) = write_archive(tmp_path_factory.mktemp("gtfs"), "SC", "20261103")
    return load_schedule(path)


@pytest.mark.parametrize("d, day_type, kind, main", [
    (date(2026, 11, 18), "weekday", "normal", "WK"),
    (date(2026, 11, 25), "weekday", "normal", "WK"),       # exceptions alone don't make it modified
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


def test_special_dates_set_kind_and_note(schedule):
    special = {(date(2026, 11, 25), ""): ("modified", "Thanksgiving week"),
               (date(2026, 11, 26), ""): ("atypical", "should not override GTFS holiday")}
    info = classify_day("SC", schedule, date(2026, 11, 25), special)
    assert (info.kind, info.note) == ("modified", "Thanksgiving week")
    thanksgiving = classify_day("SC", schedule, date(2026, 11, 26), special)
    assert thanksgiving.kind == "holiday" and thanksgiving.note.startswith("should not")


def test_agency_specific_special_dates(schedule):
    d = date(2026, 11, 19)
    special = {(d, "BA"): ("disruption", "BART only")}
    assert classify_day("BA", schedule, d, special).kind == "disruption"
    assert classify_day("SC", schedule, d, special).kind == "normal"
    # a specific row wins over a blank (all agencies) row
    special[(d, "")] = ("atypical", "everyone")
    assert classify_day("BA", schedule, d, special).note == "BART only"
    assert classify_day("SC", schedule, d, special).note == "everyone"


def test_trips_changed_share_is_still_recorded(schedule):
    # 11-25: SCHOOL (1 trip) dropped out of 4 calendar trips
    assert classify_day("SC", schedule, date(2026, 11, 25)).trips_changed_share == 0.25
    assert classify_day("SC", schedule, date(2026, 11, 18)).trips_changed_share == 0.0


def test_load_special_dates(tmp_path):
    p = tmp_path / "s.csv"
    p.write_text("date,agency,kind,note\n2026-11-11,,modified,Veterans Day\n20261118,ba,disruption,PM\n")
    assert load_special_dates(p) == {(date(2026, 11, 11), ""): ("modified", "Veterans Day"),
                                     (date(2026, 11, 18), "BA"): ("disruption", "PM")}
    assert load_special_dates(tmp_path / "missing.csv") == {}


def test_agency_column_is_optional(tmp_path):
    p = tmp_path / "s.csv"
    p.write_text("date,kind,note\n2026-11-11,modified,Veterans Day\n")
    assert load_special_dates(p) == {(date(2026, 11, 11), ""): ("modified", "Veterans Day")}


@pytest.mark.parametrize("body, msg", [
    ("2026-11-11,,party,x\n", "unknown kind"),
    ("2026-11-11,SC,modified,a\n2026-11-11,SC,disruption,b\n", "listed twice"),
])
def test_load_special_dates_rejects_bad_rows(tmp_path, body, msg):
    p = tmp_path / "s.csv"
    p.write_text("date,agency,kind,note\n" + body)
    with pytest.raises(ValueError, match=msg):
        load_special_dates(p)


def test_repo_special_dates_file_is_valid():
    special = load_special_dates()
    assert special[(date(2026, 11, 11), "")][0] == "modified"
    assert (date(2026, 11, 19), "BA") in special and (date(2026, 11, 19), "") not in special


def test_coverage_ratio():
    assert coverage(1000, 900) == 0.9 and coverage(0, 5) is None


def test_relative_coverage_uses_agency_and_day_type_median():
    rows = [  # BART-like: ~66% normal; VTA-like: ~97%
        ("BA", "d1", "weekday", 0.66), ("BA", "d2", "weekday", 0.67), ("BA", "d3", "weekday", 0.65),
        ("BA", "d4", "weekday", 0.40),                       # 0.61x median -> low
        ("BA", "d5", "weekday", 1.07),                       # extra trips: fine
        ("SC", "d1", "weekday", 0.97), ("SC", "d2", "weekday", 0.98), ("SC", "d3", "weekday", 0.70),
        ("BA", "s1", "saturday", 0.62), ("BA", "s2", "saturday", 0.02), ("BA", "s3", "saturday", 0.64),
    ]
    f = flag_low_coverage(rows)
    assert f[("BA", "d1")][1] is False and f[("BA", "d5")][1] is False
    rel, low = f[("BA", "d4")]
    assert low and rel == pytest.approx(0.40 / 0.66)
    assert f[("SC", "d3")] == (pytest.approx(0.70 / 0.97), True)   # 0.72x -> low
    assert f[("BA", "s2")][1] is True and f[("BA", "s1")][1] is False


def test_too_few_days_falls_back_to_flat_floor():
    f = flag_low_coverage([("BA", "a", "sunday", 0.45), ("BA", "b", "sunday", 0.62),
                           ("SC", "c", "sunday", None)])
    assert f[("BA", "a")] == (None, True) and f[("BA", "b")] == (None, False)
    assert f[("SC", "c")] == (None, False)
