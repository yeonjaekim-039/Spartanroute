import pytest

from scoring.cancellations import (CancellationSighting, apply_outcomes, last_stop_seen,
                                   scheduled_starts, trip_outcomes)
from scoring.delays import CANCELLED, DELETED, OBSERVED, UNCONFIRMED, compute_delay
from scoring.gtfs import load_schedule, load_stop_times

from .fixtures import D, SD, at, obs, write_archive


def sighting(trip_id="T1", last_seen=1000, rel="CANCELED", agency="SC"):
    return CancellationSighting(agency, trip_id, SD, "22", last_seen, rel)


@pytest.mark.parametrize("stop_seen, cancelled", [
    (None, True),   # never had stop rows
    (900, True),    # cancelled after the last stop update
    (1000, False),  # same poll: not "after", so it ran
    (1100, False),  # stop updates came back later: un-cancelled
])
def test_cancellation_rule(stop_seen, cancelled):
    seen = {} if stop_seen is None else {("SC", "T1", SD): stop_seen}
    (o,) = trip_outcomes([sighting(last_seen=1000)], seen)
    assert o.cancelled is cancelled and o.last_stop_seen == stop_seen


def test_last_stop_seen_takes_latest_per_trip():
    rows = [obs(last_seen=5), obs(stop_id="C", seq=3, last_seen=9), obs("T2", last_seen=7)]
    assert last_stop_seen(rows) == {("SC", "T1", SD): 9, ("SC", "T2", SD): 7}


@pytest.fixture(scope="module")
def gtfs(tmp_path_factory):
    (path,) = write_archive(tmp_path_factory.mktemp("gtfs"), "SC", "20261103")
    s = load_schedule(path)
    return s, load_stop_times(path, set(s.trips))


def test_cut_short_trip_keeps_observed_stops_and_cancels_the_rest(gtfs):
    schedule, st = gtfs
    # Stop A observed, B only predicted (bus vanished 10 min before), C never sent.
    a = obs(stop_id="A", seq=1, dep=at("8:01:00"))
    b = obs(arr=at("8:12:00"), last_seen=at("8:02:00"))
    results = [compute_delay(o, st["T1"], D) for o in (a, b)]
    assert [r.status for r in results] == [OBSERVED, UNCONFIRMED]
    outcomes = trip_outcomes([sighting(last_seen=at("8:03:00"))], last_stop_seen([a, b]))

    out = apply_outcomes(results, outcomes, st, schedule.trips, D)
    by_stop = {r.stop_id: r for r in out}
    assert by_stop["A"].status == OBSERVED and by_stop["A"].delay_s == 60
    assert by_stop["B"].status == CANCELLED
    c = by_stop["C"]
    assert (c.status, c.match, c.delay_s, c.scheduled_time, c.gtfs_stop_sequence) == (
        CANCELLED, "schedule_only", None, at("8:20:00"), 3)
    assert c.direction_id == 0 and c.sched_hour == 8
    assert len(out) == 3


def test_fully_cancelled_trip_gets_every_stop(gtfs):
    schedule, st = gtfs
    outcomes = trip_outcomes([sighting("TLOOP")], {})
    out = apply_outcomes([], outcomes, st, schedule.trips, D)
    assert [(r.stop_id, r.gtfs_stop_sequence) for r in out] == [("L", 1), ("M", 2), ("L", 3)]
    assert {r.status for r in out} == {CANCELLED}


def test_deleted_trips_are_labelled_deleted(gtfs):
    schedule, st = gtfs
    out = apply_outcomes([], trip_outcomes([sighting(rel="DELETED")], {}), st, schedule.trips, D)
    assert {r.status for r in out} == {DELETED}


def test_uncancelled_trip_is_left_alone(gtfs):
    schedule, st = gtfs
    b = obs(arr=at("8:12:00"), last_seen=at("8:02:00"))  # unconfirmed
    results = [compute_delay(b, st["T1"], D)]
    outcomes = trip_outcomes([sighting(last_seen=at("8:00:00"))], last_stop_seen([b]))
    assert apply_outcomes(results, outcomes, st, schedule.trips, D) == results


def test_cancelled_trip_missing_from_static_adds_nothing(gtfs):
    schedule, st = gtfs
    out = apply_outcomes([], trip_outcomes([sighting("RT-only")], {}), st, schedule.trips, D)
    assert out == []


def test_scheduled_starts_and_first_seen_carried_to_outcome(gtfs):
    _, st = gtfs
    starts = scheduled_starts(st, D)
    assert starts["T1"] == at("8:00:00") and starts["T2"] == at("25:10:00")
    c = CancellationSighting("SC", "T1", SD, "22", 1000, "CANCELED", first_seen=900)
    (o,) = trip_outcomes([c], {}, starts)
    assert (o.first_cancel_seen, o.scheduled_start) == (900, at("8:00:00"))
    (o,) = trip_outcomes([CancellationSighting("SC", "nope", SD, "22", 1000, None)], {}, starts)
    assert (o.first_cancel_seen, o.scheduled_start) == (None, None)
