"""Next-bus waits and per-stop outcomes on a tiny route.

Route 7, direction 0, stop S (only stop that matters), trips every 15 min:
  R1 8:00  R2 8:15  R3 8:30  R4 8:45
"""
from datetime import date

import pytest

from scoring.delays import CANCELLED, DELETED, OBSERVED, UNCONFIRMED, DelayResult
from scoring.gtfs import StopTime, Trip, scheduled_epoch
from scoring.outcomes import build_outcomes

D = date(2026, 11, 18)
SD = "20261118"


def t(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return scheduled_epoch(D, int(h) * 3600 + int(m) * 60)


TRIPS = {f"R{i}": Trip("7", "WK", 0) for i in range(1, 5)} | {"OTHER": Trip("7", "WK", 1)}
TIMES = {"R1": "8:00", "R2": "8:15", "R3": "8:30", "R4": "8:45", "OTHER": "8:05"}
STOP_TIMES = {
    trip: [StopTime(1, "P", None, (t(hm) - t("0:00")) - 300), StopTime(2, "S", t(hm) - t("0:00"), t(hm) - t("0:00")),
           StopTime(3, "Q", (t(hm) - t("0:00")) + 300, None), StopTime(4, "Z", (t(hm) - t("0:00")) + 600, None),
           StopTime(5, "Y", (t(hm) - t("0:00")) + 900, None)]
    for trip, hm in TIMES.items()
}
ACTIVE = set(TRIPS)


def result(trip, status, delay=None, stop="S", seq=2, route="7", direction=0, sched=None, dep=None):
    sched = sched if sched is not None else t(TIMES.get(trip, "8:00"))
    return DelayResult("SC", trip, SD, stop, seq, seq, route, direction, "arrival",
                       None if delay is None else sched + delay, sched, delay,
                       "schedule" if delay is not None else None, None, "trip_seq", status, 8,
                       dep_delay_s=dep, dep_source="reported" if dep is not None else None)


def outcomes(results):
    return {(o.trip_id, o.stop_id): o for o in build_outcomes(results, TRIPS, STOP_TIMES, ACTIVE, D, "weekday")}


def test_cancelled_trip_waits_for_next_observed_trip():
    out = outcomes([result("R1", OBSERVED, 60), result("R2", CANCELLED), result("R3", OBSERVED, 120)])
    o = out[("R2", "S")]
    assert (o.outcome, o.next_trip_id, o.eff_delay_s, o.no_next_bus) == ("cancelled", "R3", 15 * 60 + 120, False)
    assert out[("R1", "S")].eff_delay_s == 60 and out[("R1", "S")].arr_delay_s == 60


def test_consecutive_cancellations_skip_to_the_first_running_trip():
    out = outcomes([result("R2", CANCELLED), result("R3", CANCELLED), result("R4", OBSERVED, -30)])
    assert out[("R2", "S")].eff_delay_s == 30 * 60 - 30
    assert out[("R3", "S")].eff_delay_s == 15 * 60 - 30
    assert out[("R2", "S")].next_trip_id == "R4"


def test_next_trip_without_observation_uses_its_scheduled_time():
    # R3 never showed up in the feed (no row), R2 dropped out (unconfirmed)
    out = outcomes([result("R1", CANCELLED), result("R2", UNCONFIRMED)])
    assert (out[("R1", "S")].next_trip_id, out[("R1", "S")].eff_delay_s) == ("R2", 15 * 60)
    assert out[("R2", "S")].outcome == "dropped" and out[("R2", "S")].eff_delay_s is None


def test_unseen_trip_can_be_the_next_bus():
    out = outcomes([result("R3", CANCELLED)])
    assert (out[("R3", "S")].next_trip_id, out[("R3", "S")].eff_delay_s) == ("R4", 15 * 60)


def test_last_trip_cancelled_has_no_next_bus():
    o = outcomes([result("R4", CANCELLED)])[("R4", "S")]
    assert (o.no_next_bus, o.eff_delay_s, o.next_trip_id) == (True, None, None)


def test_other_direction_and_deleted_trips_are_not_the_next_bus():
    # OTHER runs the opposite direction; R2 was DELETED (replaced), so R1's next bus is R3
    out = outcomes([result("R1", CANCELLED), result("R2", DELETED), result("R3", OBSERVED, 0),
                    result("OTHER", OBSERVED, 0, direction=1)])
    assert out[("R1", "S")].next_trip_id == "R3"
    assert out[("R2", "S")].outcome == "deleted" and out[("R2", "S")].eff_delay_s is None


def test_realtime_only_trip_counts_as_next_bus():
    extra = DelayResult("SC", "EXTRA", SD, "S", -1, None, "7", 0, "arrival", t("8:20"), t("8:20"), 0,
                        "reported", None, "no_trip", OBSERVED, 8)
    out = outcomes([result("R2", CANCELLED), extra])
    assert (out[("R2", "S")].next_trip_id, out[("R2", "S")].eff_delay_s) == ("EXTRA", 5 * 60)
    assert out[("EXTRA", "S")].fifth is None


def test_fifth_and_departure_fields():
    out = outcomes([result("R1", OBSERVED, 30, dep=45), result("R1", OBSERVED, 0, stop="Y", seq=5)])
    s, y = out[("R1", "S")], out[("R1", "S")],
    assert out[("R1", "S")].fifth == 1 and out[("R1", "Y")].fifth == 4   # 2nd and 5th of 5 stops
    assert (s.dep_delay_s, s.dep_source) == (45, "reported")


@pytest.mark.parametrize("status", ["unmatched", "implausible", "no_time", "skipped"])
def test_unusable_rows_are_dropped(status):
    assert outcomes([result("R1", status, 0)]) == {}
