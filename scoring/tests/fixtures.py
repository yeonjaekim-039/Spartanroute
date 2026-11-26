"""A tiny hand-written GTFS feed for tests.

Service date of interest: Wed 2026-11-18.
  WK      Mon-Fri "Weekday"   T1 (22, three stops), T2 (22, after midnight), TLOOP (99, visits L twice)
  SCHOOL  Mon-Fri "School"    TS
  SUN     Sun     "Sunday/Holiday" TSUN, TSUN2
  HOLI    only in calendar_dates, "Holiday" (no calendar.txt row)
calendar_dates: 2026-11-25 drops SCHOOL; 2026-11-26 drops WK and SCHOOL, adds SUN.
"""

from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path

from scoring.delays import Observation
from scoring.gtfs import scheduled_epoch

D = date(2026, 11, 18)
SD = "20261118"

CALENDAR = """service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date
WK,1,1,1,1,1,0,0,20261026,20270110
SCHOOL,1,1,1,1,1,0,0,20261026,20270110
SUN,0,0,0,0,0,0,1,20261026,20270110
"""
CALENDAR_DATES = """service_id,date,exception_type
SCHOOL,20261125,2
WK,20261126,2
SCHOOL,20261126,2
SUN,20261126,1
HOLI,20261225,1
"""
ATTRS = """service_id,service_description
WK,Weekday
SCHOOL,School
SUN,Sunday/Holiday
HOLI,Holiday
"""
TRIPS = """route_id,service_id,trip_id,direction_id
22,WK,T1,0
22,WK,T2,1
99,WK,TLOOP,0
22,SCHOOL,TS,0
22,SUN,TSUN,0
22,SUN,TSUN2,1
22,HOLI,THOLI,0
"""
STOP_TIMES = """trip_id,arrival_time,departure_time,stop_id,stop_sequence
T1,8:00:00,8:00:00,A,1
T1,8:10:00,8:10:30,B,2
T1,8:20:00,8:20:00,C,3
T2,25:10:00,25:10:00,A,1
T2,25:20:00,25:20:00,B,2
TLOOP,9:00:00,9:00:00,L,1
TLOOP,9:10:00,9:10:00,M,2
TLOOP,9:20:00,9:20:00,L,3
TS,7:00:00,7:00:00,A,1
TSUN,10:00:00,10:00:00,A,1
TSUN2,11:00:00,11:00:00,A,1
THOLI,10:00:00,10:00:00,A,1
"""


def gtfs_zip(version: str = "20261103", start: str = "20261026", end: str = "20270110",
             trips: str = TRIPS) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("feed_info.txt", "﻿feed_publisher_name,feed_lang,feed_start_date,feed_end_date,"
                   f"feed_version\r\n511 SF Bay,en,{start},{end},{version}\r\n")
        z.writestr("calendar.txt", CALENDAR)
        z.writestr("calendar_dates.txt", CALENDAR_DATES)
        z.writestr("calendar_attributes.txt", ATTRS)
        z.writestr("trips.txt", trips)
        z.writestr("stop_times.txt", STOP_TIMES)
    return buf.getvalue()


def write_archive(root: Path, agency: str, *versions: str, **kw) -> list[Path]:
    (root / agency).mkdir(parents=True, exist_ok=True)
    paths = []
    for v in versions:
        p = root / agency / f"{v}.zip"
        p.write_bytes(gtfs_zip(v, **kw))
        paths.append(p)
    return paths


def at(hms: str, d: date = D) -> int:
    """Epoch for a GTFS-style time on the service date."""
    h, m, s = (int(x) for x in hms.split(":"))
    return scheduled_epoch(d, h * 3600 + m * 60 + s)


def obs(trip_id="T1", stop_id="B", seq=2, *, agency="SC", arr=None, arr_delay=None,
        dep=None, dep_delay=None, rel="SCHEDULED", last_seen=None, route="22", direction=0):
    """An Observation. last_seen defaults to 60 s before the event (= observed)."""
    t = arr if arr is not None else dep
    if last_seen is None:
        last_seen = (t - 60) if t is not None else 0
    return Observation(agency, trip_id, SD, stop_id, seq, route, direction,
                       arr, arr_delay, dep, dep_delay, rel, last_seen)
