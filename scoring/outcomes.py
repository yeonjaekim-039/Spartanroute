"""One outcome per (trip, service date, stop), including the next-bus wait for cancellations.

PLAN.md C1. For a cancelled trip at a stop, the effective delay is the time
until the next scheduled non-cancelled trip on the same route and direction
reaches that stop the same service day: its observed time if its row is
observed, otherwise its scheduled time (this includes trips the feed never
showed, taken from GTFS, and realtime-only extra trips), minus the cancelled
trip's scheduled time. If there's no later trip, the outcome is "no next bus".
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

from .delays import CANCELLED, DELETED, OBSERVED, UNCONFIRMED, DelayResult
from .gtfs import StopTime, Trip, scheduled_epoch

RAN, DROPPED = "ran", "dropped"
_OUTCOME = {OBSERVED: RAN, UNCONFIRMED: DROPPED, CANCELLED: CANCELLED, DELETED: DELETED}


@dataclass(frozen=True)
class StopOutcome:
    agency: str
    trip_id: str
    start_date: str
    route_id: str | None
    direction_id: int | None
    stop_id: str
    fifth: int | None  # 0-4: which fifth of the trip (by stop position) this stop is in
    sched_hour: int | None
    day_type: str
    outcome: str  # ran | dropped | cancelled | deleted
    arr_delay_s: int | None  # ran only
    dep_delay_s: int | None  # ran only; None at timepoints without a departure_time
    dep_source: str | None
    eff_delay_s: int | None  # ran: arrival delay; cancelled: next-bus wait
    no_next_bus: bool
    next_trip_id: str | None


@dataclass
class _Visit:
    sched: int
    trip_id: str
    time: int  # when this trip actually (or, failing that, nominally) reaches the stop
    state: str  # ok | cancelled | deleted
    stop_sequence: int | None = None  # GTFS sequence; None for realtime-only trips


def _stop_seconds(st: StopTime) -> int | None:
    return st.arrival_s if st.arrival_s is not None else st.departure_s


def build_outcomes(
    results: list[DelayResult],
    trips: Mapping[str, Trip],
    stop_times: Mapping[str, list[StopTime]],
    active_trip_ids: set[str],
    service_date: date,
    day_type: str,
) -> list[StopOutcome]:
    by_visit = {(r.trip_id, r.gtfs_stop_sequence): r for r in results if r.gtfs_stop_sequence is not None}

    # Every trip visit per (route, direction, stop): GTFS schedule overlaid with what happened.
    visits: dict[tuple, list[_Visit]] = defaultdict(list)
    position: dict[tuple[str, int], int] = {}
    for trip_id in active_trip_ids:
        trip, stops = trips.get(trip_id), stop_times.get(trip_id)
        if not trip or not stops:
            continue
        for i, st in enumerate(stops):
            position[(trip_id, st.stop_sequence)] = min(4, i * 5 // len(stops))
            secs = _stop_seconds(st)
            if secs is None:
                continue
            sched = scheduled_epoch(service_date, secs)
            r = by_visit.get((trip_id, st.stop_sequence))
            state, time = "ok", sched
            if r is not None:
                if r.status == CANCELLED:
                    state = "cancelled"
                elif r.status == DELETED:
                    state = "deleted"
                elif r.status == OBSERVED and r.event_time is not None:
                    time = r.event_time
            visits[(trip.route_id, trip.direction_id, st.stop_id)].append(
                _Visit(sched, trip_id, time, state, st.stop_sequence))
    # Realtime-only trips (e.g. BART extras) can be someone's next bus too.
    for r in results:
        if (r.gtfs_stop_sequence is None and r.status == OBSERVED and r.route_id
                and r.scheduled_time is not None and r.event_time is not None):
            visits[(r.route_id, r.direction_id, r.stop_id)].append(
                _Visit(r.scheduled_time, r.trip_id, r.event_time, "ok"))

    wait: dict[tuple[str, int], tuple[int | None, str | None]] = {}  # (trip, stop seq) -> (eff, next trip)
    for vs in visits.values():
        vs.sort(key=lambda v: (v.sched, v.trip_id))
        for i, v in enumerate(vs):
            if v.state != "cancelled":
                continue
            nxt = next((w for w in vs[i + 1:] if w.state == "ok"), None)
            wait[(v.trip_id, v.stop_sequence)] = (nxt.time - v.sched, nxt.trip_id) if nxt else (None, None)

    out = []
    for r in results:
        outcome = _OUTCOME.get(r.status)
        if outcome is None:
            continue  # unmatched / implausible / no_time / skipped
        trip = trips.get(r.trip_id)
        route = trip.route_id if trip else r.route_id
        direction = trip.direction_id if trip else r.direction_id
        arr = dep = eff = None
        dep_source, no_next, next_trip = None, False, None
        if outcome == RAN:
            arr, dep, dep_source, eff = r.delay_s, r.dep_delay_s, r.dep_source, r.delay_s
        elif outcome == CANCELLED and r.gtfs_stop_sequence is not None:
            key = (r.trip_id, r.gtfs_stop_sequence)
            if key in wait:
                eff, next_trip = wait[key]
                no_next = eff is None
        out.append(StopOutcome(
            r.agency, r.trip_id, r.start_date, route, direction, r.stop_id,
            position.get((r.trip_id, r.gtfs_stop_sequence)) if r.gtfs_stop_sequence is not None else None,
            r.sched_hour, day_type, outcome, arr, dep, dep_source, eff, no_next, next_trip,
        ))
    return out
