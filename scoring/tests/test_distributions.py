import sqlite3
from dataclasses import astuple, fields

import pytest

from scoring.build_dist import STOP_OUTCOME_SQL
from scoring.distributions import LevelData, _chain_weights, build, combine, estimate, level_keys
from scoring.histograms import Dist, bin_index
from scoring.outcomes import StopOutcome


def test_chain_weights():
    assert _chain_weights([20, 20, 0, 0, 100], k=20) == pytest.approx([0.5, 0.25, 0, 0, 0.25])
    assert _chain_weights([0, 0, 0, 0, 0], k=20) == [0.0] * 5
    assert _chain_weights([0, 0, 5, 0, 0], k=20) == [0, 0, 1.0, 0, 0]   # only level with data


def lv(level, values, trip_days=None, days=3, cancelled=0):
    counts = {}
    for v in values:
        counts[bin_index(v)] = counts.get(bin_index(v), 0) + 1
    n = len(values)
    return LevelData(level, level, n + cancelled, trip_days if trip_days is not None else n + cancelled,
                     days, n, 0, cancelled, n, tuple(sorted(counts.items())))


def test_combine_blends_and_reports_levels():
    levels = [lv("L0", [600] * 20), LevelData("L1", "L1"), LevelData("L2", None),
              lv("L3", [0] * 50), lv("L4", [0] * 1000)]
    est = combine("arr", levels, k=20)
    assert est.info("L0").weight == pytest.approx(0.5)
    assert est.level_used == "L0"
    assert est.dist.p_at_least(300) == pytest.approx(0.5)
    assert est.info("L0").n_days == 3 and est.info("L2").key is None


def test_thin_level_leans_on_fallback():
    est = combine("arr", [lv("L0", [600] * 2), LevelData("L1", "L1"), LevelData("L2", "L2"),
                          lv("L3", [0] * 200), lv("L4", [0] * 1000)], k=20)
    assert est.level_used == "L3" and est.info("L0").weight == pytest.approx(2 / 22)


def test_p_cancel_blended_on_its_own():
    est = combine("arr", [lv("L0", [0] * 15, cancelled=5), LevelData("L1", "L1"), LevelData("L2", "L2"),
                          LevelData("L3", "L3"), lv("L4", [0] * 100)], k=20)
    # L0: p=0.25 with 20 trip-days -> weight 0.5; L4: p=0
    assert est.p_cancel == pytest.approx(0.125)


def test_measure_weight_scales_with_rows_that_have_it():
    level = LevelData("L0", "L0", n_rows=100, n_trip_days=40, n_measure=25,
                      counts=((bin_index(0), 25),))
    assert level.n_effective == 10


def outcome(trip, day, hour, stop="S", outcome="ran", arr=0, dep=None, dep_source=None, eff=None,
            no_next=False, route="7", fifth=1):
    return StopOutcome("SC", trip, day, route, 0, stop, fifth, hour, "weekday", outcome,
                       arr if outcome == "ran" else None, dep, dep_source,
                       (arr if outcome == "ran" else eff), no_next, None)


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.executescript(STOP_OUTCOME_SQL)
    rows = []
    for day in ("20261117", "20261118"):
        rows += [outcome(f"T{i}", day, 8, arr=60 * i, dep=-90 if i == 0 else 0, dep_source="reported")
                 for i in range(4)]
        rows.append(outcome("TC", day, 8, outcome="cancelled", eff=900))
        rows.append(outcome("TD", day, 8, outcome="dropped"))
        rows.append(outcome("TM", day, 8, arr=-120, dep=None, dep_source="missing_timepoint"))
        rows.append(outcome("TN", day, 8, outcome="cancelled", no_next=True))
        rows.append(outcome("T9", day, 9, stop="S2", arr=1200))
    conn.executemany(f"INSERT INTO stop_outcome VALUES ({','.join('?' * len(fields(StopOutcome)))})",
                     [astuple(r) for r in rows])
    build(conn)
    return conn


def test_build_counts_trip_days_and_days(db):
    n_rows, n_td, n_days, ran, dropped, cancelled = db.execute(
        "SELECT n_rows, n_trip_days, n_days, n_ran, n_dropped, n_cancelled FROM dist_bucket WHERE key = ?",
        (level_keys("SC", "7", 0, "S", 8, "weekday", 1)[0][1],)).fetchone()
    assert (n_rows, n_td, n_days, ran, dropped, cancelled) == (16, 16, 2, 10, 2, 4)


def test_estimate_measures(db):
    est = estimate(db, "SC", "7", 0, "S", 8, "weekday", "arr")
    assert est.level_used == "L0"
    assert est.info("L0").n_days == 2 and est.info("L0").n_trip_days == 16
    assert est.p_cancel == pytest.approx(4 / 16, abs=0.03)  # L0 dominant, blended a little
    dep = estimate(db, "SC", "7", 0, "S", 8, "weekday", "dep")
    hi = estimate(db, "SC", "7", 0, "S", 8, "weekday", "dep_hi")
    # dep leaves out the missing-timepoint rows; dep_hi fills them with arrival (-120)
    assert dep.info("L0").n_measure == 8 and hi.info("L0").n_measure == 10
    assert hi.dist.p_below(-60) > dep.dist.p_below(-60)
    eff = estimate(db, "SC", "7", 0, "S", 8, "weekday", "eff")
    assert eff.info("L0").n_measure == 14  # per day: 5 ran + 1 cancelled with a wait + 1 no next bus
    assert eff.dist.p_at_least(3600) > 0  # no-next-bus lands in the over bin


def test_hour_window_and_missing_bucket(db):
    # S at 9:00 has no rows: L0 empty, L1 (8-10) has the 8:00 rows
    est = estimate(db, "SC", "7", 0, "S", 9, "weekday", "arr")
    assert est.info("L0").n_trip_days == 0 and est.info("L1").n_trip_days == 16
    assert est.info("L0").weight == 0 and est.info("L1").weight > 0.3
    # unknown route: only the agency level has data
    assert estimate(db, "SC", "nope", 0, "S", 8, "weekday", "arr").level_used == "L4"


def test_unknown_measure(db):
    with pytest.raises(ValueError):
        estimate(db, "SC", "7", 0, "S", 8, "weekday", "wait")


def test_dist_from_counts_matches_values():
    assert Dist.from_counts({bin_index(0): 2}).p_at_least(0) == 1
