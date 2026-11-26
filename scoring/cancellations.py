"""Which trips really were cancelled, and what that means for their stops.

Rule (PLAN.md B6): a trip counts as cancelled only if its last cancellation
sighting is after its last stop-row sighting. VTA often lists a trip as
cancelled and later sends stop updates for it again; those trips ran.

For a cancelled trip:
* stops already observed (within 240 s of the event) keep their status: the
  bus got that far before the trip was cut;
* unconfirmed stop rows, and scheduled stops with no row at all, become
  "cancelled" (or "deleted" when the feed said DELETED, which usually means the
  trip was replaced rather than dropped, so scoring can treat it differently).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date

from .delays import CANCELLED, DELETED, UNCONFIRMED, DelayResult, local_hour
from .gtfs import StopTime, Trip, scheduled_epoch

TripKey = tuple[str, str, str]  # agency, trip_id, start_date


@dataclass(frozen=True)
class CancellationSighting:
    agency: str
    trip_id: str
    start_date: str
    route_id: str | None
    last_seen: int
    schedule_relationship: str | None  # CANCELED | DELETED | None (recorded before 2026-11-26)
    first_seen: int | None = None


@dataclass(frozen=True)
class TripOutcome:
    agency: str
    trip_id: str
    start_date: str
    route_id: str | None
    cancelled: bool
    schedule_relationship: str | None
    last_cancel_seen: int
    last_stop_seen: int | None  # None: never had a stop row
    first_cancel_seen: int | None = None
    scheduled_start: int | None = None  # first scheduled stop time; None if not in static GTFS


def last_stop_seen(rows: Iterable) -> dict[TripKey, int]:
    """Latest last_seen per trip over its stop rows (Observation-like objects)."""
    out: dict[TripKey, int] = {}
    for r in rows:
        key = (r.agency, r.trip_id, r.start_date)
        if r.last_seen > out.get(key, -1):
            out[key] = r.last_seen
    return out


def scheduled_starts(stop_times: Mapping[str, list[StopTime]], service_date: date) -> dict[str, int]:
    """trip_id -> epoch of its first scheduled stop."""
    out = {}
    for trip_id, stops in stop_times.items():
        for st in stops:
            secs = st.departure_s if st.departure_s is not None else st.arrival_s
            if secs is not None:
                out[trip_id] = scheduled_epoch(service_date, secs)
                break
    return out


def trip_outcomes(
    sightings: Iterable[CancellationSighting],
    stop_seen: Mapping[TripKey, int],
    starts: Mapping[str, int] | None = None,
) -> list[TripOutcome]:
    starts = starts or {}
    out = []
    for c in sightings:
        last_stop = stop_seen.get((c.agency, c.trip_id, c.start_date))
        cancelled = last_stop is None or c.last_seen > last_stop
        out.append(
            TripOutcome(c.agency, c.trip_id, c.start_date, c.route_id, cancelled,
                        c.schedule_relationship, c.last_seen, last_stop,
                        c.first_seen, starts.get(c.trip_id))
        )
    return out


def _status_for(outcome: TripOutcome) -> str:
    return DELETED if outcome.schedule_relationship == "DELETED" else CANCELLED


def apply_outcomes(
    results: list[DelayResult],
    outcomes: Iterable[TripOutcome],
    stop_times: Mapping[str, list[StopTime]],
    trips: Mapping[str, Trip],
    service_date: date,
) -> list[DelayResult]:
    """Relabel a cancelled trip's unconfirmed rows and add rows for its missing stops."""
    cancelled = {(o.agency, o.trip_id, o.start_date): o for o in outcomes if o.cancelled}
    if not cancelled:
        return list(results)

    out: list[DelayResult] = []
    seen_stops: dict[TripKey, set[int]] = {}
    for r in results:
        key = (r.agency, r.trip_id, r.start_date)
        o = cancelled.get(key)
        if o is not None:
            if r.gtfs_stop_sequence is not None:
                seen_stops.setdefault(key, set()).add(r.gtfs_stop_sequence)
            if r.status == UNCONFIRMED:
                r = replace(r, status=_status_for(o))
        out.append(r)

    for key, o in cancelled.items():
        agency, trip_id, start_date = key
        schedule = stop_times.get(trip_id)
        if not schedule:
            continue  # trip not in static GTFS: nothing to expand (counted in trip_outcome)
        trip = trips.get(trip_id)
        have = seen_stops.get(key, set())
        for st in schedule:
            if st.stop_sequence in have:
                continue
            secs = st.arrival_s if st.arrival_s is not None else st.departure_s
            sched = scheduled_epoch(service_date, secs) if secs is not None else None
            out.append(DelayResult(
                agency=agency, trip_id=trip_id, start_date=start_date,
                stop_id=st.stop_id, stop_sequence=st.stop_sequence,
                gtfs_stop_sequence=st.stop_sequence,
                route_id=o.route_id or (trip.route_id if trip else None),
                direction_id=trip.direction_id if trip else None,
                event=None, event_time=None, scheduled_time=sched, delay_s=None,
                delay_source=None, lead_s=None, match="schedule_only",
                status=_status_for(o), sched_hour=local_hour(sched),
            ))
    return out
