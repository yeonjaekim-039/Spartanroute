"""Sanity check: delay estimates for the legs in an OTP plan fixture.

The fixture's stop IDs are synthetic, so stops are matched by name among the
stops the leg's route actually serves, and the direction is the one whose trips
visit the boarding stop before the alighting stop. Each stop uses its own
scheduled hour (boarding at the leg start, alighting at the leg end).

Usage:
    python scoring/tools/fixture_check.py [fixture.json] [day_type]
"""
import csv
import io
import json
import sys
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scoring import cache  # noqa: E402
from scoring.distributions import estimate  # noqa: E402
from scoring.gtfs import PACIFIC, choose_version, load_schedule, load_stop_times, scan_archive  # noqa: E402

FIXTURE = Path("routing/tests/fixtures/plan_milpitas_to_sjsu.json")


def stops_named(path, name):
    with zipfile.ZipFile(path) as z, z.open("stops.txt") as f:
        return {r["stop_id"] for r in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))
                if r["stop_name"].strip().lower() == name.strip().lower()}


def resolve(archive, agency, route, from_name, to_name, when):
    v, _ = choose_version(archive[agency], when.date())
    sched = load_schedule(v.path, v.version)
    trips = {t: tr for t, tr in sched.trips.items() if tr.route_id == route}
    st = load_stop_times(v.path, set(trips))
    src, dst = stops_named(v.path, from_name), stops_named(v.path, to_name)
    seen = Counter()
    for trip_id, stops in st.items():
        ids = [s.stop_id for s in stops]
        for i, a in enumerate(ids):
            if a in src:
                b = next((x for x in ids[i + 1:] if x in dst), None)
                if b:
                    seen[(a, b, trips[trip_id].direction_id)] += 1
                    break
    if not seen:
        raise SystemExit(f"{agency}:{route}: no trip goes from {from_name!r} to {to_name!r}")
    return seen.most_common(1)[0][0]


def pct(x):
    return "n/a" if x is None else f"{x:5.1%}"


def lvl(est):
    i = est.info()
    if i is None:
        return "no data"
    return f"{i.level} (w {i.weight:.2f}, {i.n_trip_days} trip-days / {i.n_days} days)"


def mins(seconds):
    return "> 60 min" if seconds == float("inf") else f"{seconds / 60:.1f} min"


def main(fixture=FIXTURE, day_type="weekday", cache_path=cache.DEFAULT_PATH, gtfs_root="data/gtfs"):
    plan = json.loads(Path(fixture).read_text())
    archive = scan_archive(gtfs_root)
    db = cache.connect(cache_path)
    for n, it in enumerate(plan["data"]["plan"]["itineraries"]):
        print(f"\n=== itinerary {n}  ({day_type})")
        for leg in it["legs"]:
            route_ref = (leg.get("route") or {}).get("gtfsId")
            if not route_ref:
                continue  # walking
            agency, route = route_ref.split(":", 1)
            start = datetime.fromtimestamp(leg["startTime"] / 1000, PACIFIC)
            end = datetime.fromtimestamp(leg["endTime"] / 1000, PACIFIC)
            board, alight, direction = resolve(archive, agency, route, leg["from"]["name"], leg["to"]["name"], start)
            print(f"{agency} {route} dir {direction}: {leg['from']['name']} [{board}] {start:%H:%M} -> "
                  f"{leg['to']['name']} [{alight}] {end:%H:%M}")

            dep = estimate(db, agency, route, direction, board, start.hour, day_type, "dep")
            dep_hi = estimate(db, agency, route, direction, board, start.hour, day_type, "dep_hi")
            eff_b = estimate(db, agency, route, direction, board, start.hour, day_type, "eff")
            arr = estimate(db, agency, route, direction, alight, end.hour, day_type, "arr")
            eff = estimate(db, agency, route, direction, alight, end.hour, day_type, "eff")
            bound = "" if dep_hi.dist is None or dep.dist is None or \
                abs(dep_hi.dist.p_below(-60) - dep.dist.p_below(-60)) < 0.0005 else \
                f" (up to {pct(dep_hi.dist.p_below(-60))} if missing timepoint departures left early)"
            print(f"  board  {start.hour:02d}h  P(departs >1 min early) {pct(dep.dist.p_below(-60) if dep.dist else None)}"
                  f"{bound}   [{lvl(dep)}]")
            print(f"                P(cancelled)            {pct(eff_b.p_cancel)}   effective wait p90 "
                  f"{mins(eff_b.dist.quantile(0.9))}   [{lvl(eff_b)}]")
            print(f"  alight {end.hour:02d}h  P(arrives >5 min late)  {pct(arr.dist.p_at_least(300) if arr.dist else None)}"
                  f"   [{lvl(arr)}]")
            print(f"                effective delay p90     {mins(eff.dist.quantile(0.9)) if eff.dist else 'n/a'}"
                  f"   P(cancelled) {pct(eff.p_cancel)}   [{lvl(eff)}]")
    db.close()


if __name__ == "__main__":
    main(*sys.argv[1:])
