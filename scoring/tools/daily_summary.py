"""Per date and agency: delay median/p90, PM-peak lateness, cancellations, coverage.

Reads only the local cache (python -m scoring.run_day fills it). Usage:
    python scoring/tools/daily_summary.py [data/scoring/cache.sqlite]

pm_late_10 = share of observed rows scheduled 15:00-18:59 that were > 10 min late.
cancelled  = trips counted as cancelled / scheduled trips that day.
"""
import sqlite3
import statistics
import sys
from datetime import datetime

PM_HOURS = (15, 16, 17, 18)


def main(path="data/scoring/cache.sqlite"):
    db = sqlite3.connect(path)
    days = db.execute("""
        SELECT agency, start_date, day_type, kind, scheduled_trips, coverage, relative_coverage, low_coverage
        FROM service_day ORDER BY start_date, agency""").fetchall()
    print("date     | dow | ag | day_type | kind       | med_min | p90_min | pm_late_10 | cancelled | coverage")
    for agency, sd, day_type, kind, sched, cov, rel, low in days:
        delays = [r[0] for r in db.execute(
            "SELECT delay_s FROM obs_delay WHERE agency=? AND start_date=? AND status='observed'", (agency, sd))]
        if len(delays) < 2:
            continue
        pm_n, pm_late = db.execute(
            f"SELECT count(*), sum(delay_s > 600) FROM obs_delay WHERE agency=? AND start_date=? "
            f"AND status='observed' AND sched_hour IN ({','.join('?' * len(PM_HOURS))})",
            (agency, sd, *PM_HOURS)).fetchone()
        (n_cancel,) = db.execute(
            "SELECT count(*) FROM trip_outcome WHERE agency=? AND start_date=? AND cancelled=1",
            (agency, sd)).fetchone()
        p90 = statistics.quantiles(delays, n=10, method="inclusive")[8]
        dow = datetime.strptime(sd, "%Y%m%d").strftime("%a")
        rel_s = f"{rel:.2f}x" if rel is not None else "n/a"
        print(f"{sd} | {dow} | {agency} | {day_type:8} | {kind:10} | {statistics.median(delays) / 60:7.2f} | "
              f"{p90 / 60:7.2f} | {(pm_late or 0) / max(pm_n, 1):10.1%} | {n_cancel / max(sched, 1):9.1%} | "
              f"{cov:.0%} {rel_s}{' LOW' if low else ''}")


if __name__ == "__main__":
    main(*sys.argv[1:])
