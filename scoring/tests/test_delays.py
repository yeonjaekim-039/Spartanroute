import pytest

from scoring.delays import (IMPLAUSIBLE, NO_TIME, OBSERVED, SKIPPED, UNCONFIRMED, UNMATCHED,
                            compute_delay)
from scoring.gtfs import load_stop_times

from .fixtures import D, at, obs, write_archive


@pytest.fixture(scope="module")
def st(tmp_path_factory):
    (path,) = write_archive(tmp_path_factory.mktemp("gtfs"), "SC", "20261103")
    return load_stop_times(path, {"T1", "T2", "TLOOP"})


def test_vta_time_only_row_uses_schedule(st):
    r = compute_delay(obs(arr=at("8:12:30")), st["T1"], D)
    assert (r.delay_s, r.delay_source, r.match) == (150, "schedule", "trip_seq")
    assert r.scheduled_time == at("8:10:00") and r.gtfs_stop_sequence == 2
    assert r.status == OBSERVED and r.sched_hour == 8


def test_early_bus_is_negative(st):
    assert compute_delay(obs(arr=at("8:09:00")), st["T1"], D).delay_s == -60


def test_departure_only_first_stop_uses_scheduled_departure(st):
    r = compute_delay(obs(stop_id="A", seq=1, dep=at("8:01:00")), st["T1"], D)
    assert (r.event, r.delay_s) == ("departure", 60)


def test_departure_uses_scheduled_departure_not_arrival(st):
    # B: arrival 8:10:00, departure 8:10:30
    r = compute_delay(obs(dep=at("8:11:00")), st["T1"], D)
    assert r.delay_s == 30


def test_after_midnight_trip(st):
    r = compute_delay(obs("T2", "B", 2, arr=at("25:21:00")), st["T2"], D)
    assert r.delay_s == 60 and r.sched_hour == 1


def test_sequence_pointing_at_other_stop_falls_back_to_stop_id(st):
    r = compute_delay(obs(stop_id="C", seq=2, arr=at("8:20:00")), st["T1"], D)
    assert (r.match, r.gtfs_stop_sequence, r.delay_s) == ("stop_id", 3, 0)


def test_bart_reported_delay_joins_on_stop_id(st):
    r = compute_delay(obs(agency="BA", stop_id="C", seq=-1, arr=at("8:22:00"), arr_delay=120),
                      st["T1"], D)
    assert (r.delay_s, r.delay_source, r.match, r.gtfs_stop_sequence) == (120, "reported", "stop_id", 3)
    assert r.scheduled_time == at("8:20:00")


def test_bart_trip_missing_from_static_keeps_reported_delay():
    r = compute_delay(obs("RT-only", agency="BA", seq=-1, arr=at("8:05:00"), arr_delay=45), None, D)
    assert (r.delay_s, r.match, r.status, r.gtfs_stop_sequence) == (45, "no_trip", OBSERVED, None)


def test_loop_route_picks_the_closer_visit(st):
    # L is stop 1 (9:00) and stop 3 (9:20). Reported delay puts the schedule at 9:20.
    r = compute_delay(obs("TLOOP", "L", -1, agency="BA", arr=at("9:21:00"), arr_delay=60),
                      st["TLOOP"], D)
    assert r.gtfs_stop_sequence == 3


@pytest.mark.parametrize("lead, status", [
    (240, OBSERVED), (241, UNCONFIRMED), (-300, OBSERVED), (0, OBSERVED), (3600, UNCONFIRMED),
])
def test_240s_rule(st, lead, status):
    t = at("8:12:00")
    r = compute_delay(obs(arr=t, last_seen=t - lead), st["T1"], D)
    assert (r.lead_s, r.status) == (lead, status)


def test_unmatched_and_no_time_and_skipped(st):
    assert compute_delay(obs(stop_id="Z", seq=9, arr=at("8:00:00")), st["T1"], D).status == UNMATCHED
    assert compute_delay(obs("X", arr=at("8:00:00")), None, D).status == UNMATCHED
    assert compute_delay(obs(), st["T1"], D).status == NO_TIME
    assert compute_delay(obs(rel="SKIPPED"), st["T1"], D).status == SKIPPED


def test_implausible_delay_flagged(st):
    # e.g. a row joined against the wrong service day
    r = compute_delay(obs(arr=at("8:10:00") + 86400), st["T1"], D)
    assert r.status == IMPLAUSIBLE and r.delay_s == 86400


# --------------------------------------------------------------------------- departures


@pytest.fixture(scope="module")
def st_tp(tmp_path_factory):
    """T1 with A and C as timepoints, B not."""
    import io
    import zipfile

    from .fixtures import gtfs_zip
    raw = gtfs_zip()
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as src, zipfile.ZipFile(buf, "w") as dst:
        for name in src.namelist():
            data = src.read(name).decode()
            if name == "stop_times.txt":
                lines = data.strip().splitlines()
                tp = {"A": "1", "B": "0", "C": "1", "L": "1", "M": "0"}
                data = "\n".join([lines[0] + ",timepoint"] +
                                 [ln + "," + tp[ln.split(",")[3]] for ln in lines[1:]]) + "\n"
            dst.writestr(name, data)
    p = tmp_path_factory.mktemp("tp") / "20261103.zip"
    p.write_bytes(buf.getvalue())
    return load_stop_times(p, {"T1"})


def test_timepoint_flag_loaded(st_tp):
    assert [s.timepoint for s in st_tp["T1"]] == [True, False, True]


def test_vta_timepoint_departure_time_is_used(st_tp):
    # C: arrives 2 min early, held, departs on time
    r = compute_delay(obs(stop_id="C", seq=3, arr=at("8:18:00"), dep=at("8:20:00")), st_tp["T1"], D)
    assert (r.delay_s, r.dep_delay_s, r.dep_source, r.timepoint) == (-120, 0, "reported", True)


def test_vta_timepoint_without_departure_is_left_out(st_tp):
    r = compute_delay(obs(stop_id="C", seq=3, arr=at("8:18:00")), st_tp["T1"], D)
    assert (r.dep_delay_s, r.dep_source) == (None, "missing_timepoint")


def test_vta_non_timepoint_uses_arrival_as_proxy(st_tp):
    r = compute_delay(obs(arr=at("8:08:30")), st_tp["T1"], D)   # B, scheduled 8:10
    assert (r.dep_delay_s, r.dep_source, r.timepoint) == (-90, "arrival_proxy", False)


def test_first_stop_departure_only(st_tp):
    r = compute_delay(obs(stop_id="A", seq=1, dep=at("7:59:00")), st_tp["T1"], D)
    assert (r.event, r.delay_s, r.dep_delay_s, r.dep_source) == ("departure", -60, -60, "reported")


def test_bart_reported_departure_delay(st):
    r = compute_delay(obs(agency="BA", stop_id="B", seq=-1, arr=at("8:11:00"), arr_delay=60,
                          dep=at("8:11:30"), dep_delay=60), st["T1"], D)
    assert (r.dep_delay_s, r.dep_source) == (60, "reported")


def test_unknown_trip_has_no_departure_estimate():
    r = compute_delay(obs("X", arr=at("8:00:00")), None, D)
    assert (r.dep_delay_s, r.dep_source) == (None, None)
