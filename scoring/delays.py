"""Scheduled time, delay and observed/unconfirmed status for one stop row.

* Rows with a reported delay (BART): delay as reported, scheduled = time - delay.
  The row is still joined to stop_times (on stop_id, since BART sends no
  stop_sequence) to get the scheduled stop_sequence for later bucketing.
* Time-only rows (VTA): scheduled time from stop_times, joined on
  (trip_id, stop_sequence) and checked against stop_id; stop_id alone if the
  sequence is missing or points at a different stop.
* Status: a row is "observed" when the last poll that saw it came at most
  CONFIRM_LEAD_S before the event. Polls run every ~180 s, so a value seen
  within 240 s of the event is effectively the outcome. Otherwise the stored value
  is only a forecast and the vehicle dropped out of the feed: "unconfirmed".
* Departure delay (boarding risk, PLAN.md C1): reported departure delay (BART)
  or departure_time vs scheduled departure (VTA timepoints); at VTA
  non-timepoints the arrival delay stands in (buses don't hold there). At
  timepoints without a departure_time it's left out ("missing_timepoint"):
  buses hold at timepoints, so arrival would overstate early departures.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from .gtfs import PACIFIC, StopTime, scheduled_epoch

CONFIRM_LEAD_S = 240
# A delay this large almost always means a bad schedule match, not a real bus.
IMPLAUSIBLE_DELAY_S = 3 * 3600

# Status values
OBSERVED = "observed"
UNCONFIRMED = "unconfirmed"
SKIPPED = "skipped"
UNMATCHED = "unmatched"  # time-only row we couldn't place in the schedule
NO_TIME = "no_time"  # neither time nor delay
IMPLAUSIBLE = "implausible"
CANCELLED = "cancelled"  # set by cancellations.apply_outcomes
DELETED = "deleted"


@dataclass(frozen=True)
class Observation:
    agency: str
    trip_id: str
    start_date: str  # YYYYMMDD
    stop_id: str
    stop_sequence: int  # -1 when the feed omits it
    route_id: str | None
    direction_id: int | None
    arrival_time: int | None
    arrival_delay: int | None
    departure_time: int | None
    departure_delay: int | None
    stop_relationship: str
    last_seen: int  # epoch seconds of the last poll that saw the row


@dataclass(frozen=True)
class DelayResult:
    agency: str
    trip_id: str
    start_date: str
    stop_id: str
    stop_sequence: int  # as reported (-1 = missing)
    gtfs_stop_sequence: int | None
    route_id: str | None
    direction_id: int | None
    event: str | None  # "arrival" | "departure"
    event_time: int | None
    scheduled_time: int | None
    delay_s: int | None
    delay_source: str | None  # "reported" | "schedule"
    lead_s: int | None  # event_time - last_seen
    match: str  # trip_seq | stop_id | no_trip | no_stop | schedule_only
    status: str
    sched_hour: int | None  # local hour of scheduled_time, for bucketing
    dep_delay_s: int | None = None
    dep_source: str | None = None  # reported | arrival_proxy | missing_timepoint
    timepoint: bool | None = None  # from GTFS; None when unmatched


def local_hour(epoch: int | None) -> int | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, PACIFIC).hour


def _stop_seconds(st: StopTime, event: str) -> int | None:
    if event == "arrival":
        return st.arrival_s if st.arrival_s is not None else st.departure_s
    return st.departure_s if st.departure_s is not None else st.arrival_s


def match_stop(
    stop_times: list[StopTime] | None,
    stop_id: str,
    stop_sequence: int,
    service_date: date,
    event: str,
    approx_scheduled: int | None = None,
) -> tuple[StopTime | None, str]:
    """Find the scheduled stop for a row. Returns (stop_time, how it matched)."""
    if stop_times is None:
        return None, "no_trip"
    if stop_sequence >= 0:
        for st in stop_times:
            if st.stop_sequence == stop_sequence:
                if not stop_id or st.stop_id == stop_id:
                    return st, "trip_seq"
                break  # sequence points at another stop; fall back to stop_id
    candidates = [st for st in stop_times if st.stop_id == stop_id]
    if not candidates:
        return None, "no_stop"
    if len(candidates) == 1 or approx_scheduled is None:
        return candidates[0], "stop_id"

    # Loop routes visit a stop twice: take the visit closest to the reported schedule.
    def distance(st: StopTime) -> int:
        secs = _stop_seconds(st, event)
        if secs is None:
            return 1 << 40
        return abs(scheduled_epoch(service_date, secs) - approx_scheduled)

    return min(candidates, key=distance), "stop_id"


def compute_delay(
    obs: Observation, stop_times: list[StopTime] | None, service_date: date
) -> DelayResult:
    if obs.arrival_time is not None or obs.arrival_delay is not None:
        event, t, reported = "arrival", obs.arrival_time, obs.arrival_delay
    elif obs.departure_time is not None or obs.departure_delay is not None:
        event, t, reported = "departure", obs.departure_time, obs.departure_delay
    else:
        event, t, reported = None, None, None

    approx = t - reported if (t is not None and reported is not None) else None
    st, match = match_stop(
        stop_times, obs.stop_id, obs.stop_sequence, service_date, event or "arrival", approx
    )

    scheduled = delay = source = None
    if reported is not None:
        delay, source = reported, "reported"
        if approx is not None:
            scheduled = approx
        elif st is not None and (secs := _stop_seconds(st, event)) is not None:
            scheduled = scheduled_epoch(service_date, secs)
    elif t is not None and st is not None and (secs := _stop_seconds(st, event)) is not None:
        scheduled = scheduled_epoch(service_date, secs)
        delay, source = t - scheduled, "schedule"

    lead = t - obs.last_seen if t is not None else None
    dep_delay, dep_source = departure_delay(obs, st, service_date, event, delay)

    if obs.stop_relationship == "SKIPPED":
        status = SKIPPED
    elif event is None:
        status = NO_TIME
    elif delay is None:
        status = UNMATCHED
    elif abs(delay) > IMPLAUSIBLE_DELAY_S:
        status = IMPLAUSIBLE
    elif lead is None or lead > CONFIRM_LEAD_S:
        status = UNCONFIRMED
    else:
        status = OBSERVED

    return DelayResult(
        agency=obs.agency,
        trip_id=obs.trip_id,
        start_date=obs.start_date,
        stop_id=obs.stop_id,
        stop_sequence=obs.stop_sequence,
        gtfs_stop_sequence=st.stop_sequence if st else None,
        route_id=obs.route_id,
        direction_id=obs.direction_id,
        event=event,
        event_time=t,
        scheduled_time=scheduled,
        delay_s=delay,
        delay_source=source,
        lead_s=lead,
        match=match,
        status=status,
        sched_hour=local_hour(scheduled),
        dep_delay_s=dep_delay,
        dep_source=dep_source,
        timepoint=st.timepoint if st else None,
    )


def departure_delay(
    obs: Observation, st: StopTime | None, service_date: date, event: str | None, delay: int | None
) -> tuple[int | None, str | None]:
    if obs.departure_delay is not None:
        return obs.departure_delay, "reported"
    if obs.departure_time is not None and st is not None:
        secs = st.departure_s if st.departure_s is not None else st.arrival_s
        if secs is not None:
            return obs.departure_time - scheduled_epoch(service_date, secs), "reported"
    if st is None or delay is None or event != "arrival":
        return None, None
    if st.timepoint:
        return None, "missing_timepoint"
    return delay, "arrival_proxy"
