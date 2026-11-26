"""Bucketed delay distributions with a fallback chain (PLAN.md A2, A3, C2).

Levels, most specific first:
  L0  agency, route, direction, stop, scheduled hour, day_type
  L1  same stop, hour +-1
  L2  route + direction, same fifth of the trip (by stop position), same hour
  L3  route + direction, all hours
  L4  agency
Each level is blended into the next with w = n/(n+k), n in trip-days, so a
level with plenty of data dominates and a thin one leans on the broader level.

Measures: dep (departure delay, timepoints without departure_time left out),
dep_hi (same, but those rows filled with the arrival delay: an upper bound on
early departures), arr (arrival delay), eff (arrival delay, or the next-bus
wait for cancelled trips).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .histograms import OVER, Dist, blend, parse_counts, sql_bin

K_TRIP_DAYS = 20
LEVELS = ("L0", "L1", "L2", "L3", "L4")
MEASURES = ("dep", "dep_hi", "arr", "eff")

_MEASURE_SQL = {
    "dep": ("dep_delay_s", "outcome = 'ran'"),
    "dep_hi": ("COALESCE(dep_delay_s, CASE WHEN dep_source = 'missing_timepoint' THEN arr_delay_s END)",
               "outcome = 'ran'"),
    "arr": ("arr_delay_s", "outcome = 'ran'"),
    # no next bus -> a value far past the over bin
    "eff": ("CASE WHEN no_next_bus THEN 999999 ELSE eff_delay_s END", "outcome IN ('ran', 'cancelled')"),
}

_R = "COALESCE(route_id, '')"
_D = "COALESCE(direction_id, '')"
_KEY_SQL = {
    "L0": f"'L0|' || agency || '|' || {_R} || '|' || {_D} || '|' || stop_id || '|' || h || '|' || day_type",
    "L1": f"'L1|' || agency || '|' || {_R} || '|' || {_D} || '|' || stop_id || '|' || h || '|' || day_type",
    "L2": f"'L2|' || agency || '|' || {_R} || '|' || {_D} || '|' || fifth || '|' || h || '|' || day_type",
    "L3": f"'L3|' || agency || '|' || {_R} || '|' || {_D} || '|' || day_type",
    "L4": "'L4|' || agency || '|' || day_type",
}
_SOURCE_SQL = {
    level: "(SELECT *, sched_hour AS h FROM stop_outcome WHERE sched_hour IS NOT NULL)" for level in LEVELS
}
_SOURCE_SQL["L1"] = ("(SELECT o.*, o.sched_hour + d.d AS h FROM stop_outcome o, "
                     "(SELECT -1 AS d UNION ALL SELECT 0 UNION ALL SELECT 1) d WHERE o.sched_hour IS NOT NULL)")
_SOURCE_SQL["L2"] = "(SELECT *, sched_hour AS h FROM stop_outcome WHERE sched_hour IS NOT NULL AND fifth IS NOT NULL)"

SCHEMA = """
CREATE TABLE IF NOT EXISTS dist_bucket (
    key TEXT PRIMARY KEY, level TEXT, n_rows INTEGER, n_trip_days INTEGER, n_days INTEGER,
    n_ran INTEGER, n_dropped INTEGER, n_cancelled INTEGER, n_deleted INTEGER, n_no_next_bus INTEGER
);
CREATE TABLE IF NOT EXISTS dist_hist (
    key TEXT, measure TEXT, counts TEXT, n INTEGER, PRIMARY KEY (key, measure)
);
CREATE TABLE IF NOT EXISTS stop_fifth (
    agency TEXT, route_id TEXT, direction_id TEXT, stop_id TEXT, fifth INTEGER,
    PRIMARY KEY (agency, route_id, direction_id, stop_id)
);
"""


def _d(direction) -> str:
    return "" if direction is None else str(direction)


def level_keys(agency: str, route: str, direction, stop: str, hour: int, day_type: str,
               fifth: int | None) -> list[tuple[str, str | None]]:
    r, d = route or "", _d(direction)
    return [
        ("L0", f"L0|{agency}|{r}|{d}|{stop}|{hour}|{day_type}"),
        ("L1", f"L1|{agency}|{r}|{d}|{stop}|{hour}|{day_type}"),
        ("L2", None if fifth is None else f"L2|{agency}|{r}|{d}|{fifth}|{hour}|{day_type}"),
        ("L3", f"L3|{agency}|{r}|{d}|{day_type}"),
        ("L4", f"L4|{agency}|{day_type}"),
    ]


# --------------------------------------------------------------------------- build


def build(conn: sqlite3.Connection) -> dict[str, int]:
    """Rebuild every level from stop_outcome. Returns bucket counts per level."""
    conn.executescript(SCHEMA)
    with conn:
        conn.execute("DELETE FROM dist_bucket")
        conn.execute("DELETE FROM dist_hist")
        conn.execute("DELETE FROM stop_fifth")
        for level in LEVELS:
            key, src = _KEY_SQL[level], _SOURCE_SQL[level]
            conn.execute(f"""
                INSERT INTO dist_bucket
                SELECT {key}, '{level}', count(*), count(DISTINCT trip_id || '@' || start_date),
                       count(DISTINCT start_date), sum(outcome = 'ran'), sum(outcome = 'dropped'),
                       sum(outcome = 'cancelled'), sum(outcome = 'deleted'), sum(no_next_bus)
                FROM {src} GROUP BY 1""")
            for measure, (value, where) in _MEASURE_SQL.items():
                conn.execute(f"""
                    INSERT INTO dist_hist
                    SELECT k, '{measure}', group_concat(b || ':' || c), sum(c) FROM (
                        SELECT {key} AS k, {sql_bin('v')} AS b, count(*) AS c
                        FROM (SELECT *, {value} AS v FROM {src} WHERE {where})
                        WHERE v IS NOT NULL GROUP BY 1, 2
                    ) GROUP BY k""")
        # The fifth a stop usually sits in, per route + direction (for the L2 lookup).
        conn.execute(f"""
            INSERT INTO stop_fifth
            SELECT agency, {_R}, {_D}, stop_id, fifth FROM (
                SELECT agency, route_id, direction_id, stop_id, fifth,
                       row_number() OVER (PARTITION BY agency, route_id, direction_id, stop_id
                                          ORDER BY count(*) DESC, fifth) AS rn
                FROM stop_outcome WHERE fifth IS NOT NULL
                GROUP BY agency, route_id, direction_id, stop_id, fifth
            ) WHERE rn = 1""")
    return dict(conn.execute("SELECT level, count(*) FROM dist_bucket GROUP BY level").fetchall())


# --------------------------------------------------------------------------- estimate


@dataclass(frozen=True)
class LevelData:
    level: str
    key: str | None
    n_rows: int = 0
    n_trip_days: int = 0
    n_days: int = 0
    n_ran: int = 0
    n_dropped: int = 0
    n_cancelled: int = 0
    n_measure: int = 0  # rows with this measure
    counts: tuple[tuple[int, int], ...] = ()

    @property
    def n_effective(self) -> float:
        """Trip-days scaled by the share of rows that carry the measure."""
        if not self.n_rows:
            return 0.0
        return self.n_trip_days * self.n_measure / self.n_rows

    @property
    def p_cancel(self) -> float | None:
        denom = self.n_ran + self.n_dropped + self.n_cancelled
        return self.n_cancelled / denom if denom else None


@dataclass(frozen=True)
class LevelInfo:
    level: str
    key: str | None
    n_trip_days: int
    n_days: int
    n_measure: int
    weight: float  # final share of the blended distribution


@dataclass(frozen=True)
class Estimate:
    measure: str
    dist: Dist | None
    p_cancel: float | None
    level_used: str | None  # level with the largest weight
    levels: tuple[LevelInfo, ...]

    def info(self, level: str | None = None) -> LevelInfo | None:
        level = level or self.level_used
        return next((x for x in self.levels if x.level == level), None)


def _chain_weights(ns: list[float], k: float) -> list[float]:
    """Final weight per level: w_i = n_i/(n_i+k) of what the more specific levels left;
    the last level with data takes the remainder."""
    last = max((i for i, n in enumerate(ns) if n > 0), default=None)
    out, remaining = [0.0] * len(ns), 1.0
    if last is None:
        return out
    for i, n in enumerate(ns):
        if n <= 0:
            continue
        w = 1.0 if i == last else n / (n + k)
        out[i] = remaining * w
        remaining -= out[i]
    return out


def combine(measure: str, levels: list[LevelData], k: float = K_TRIP_DAYS) -> Estimate:
    weights = _chain_weights([lv.n_effective for lv in levels], k)
    dist = blend((Dist.from_counts(dict(lv.counts)), w) for lv, w in zip(levels, weights))

    cancel_ns = [lv.n_trip_days if lv.p_cancel is not None else 0 for lv in levels]
    cw = _chain_weights(cancel_ns, k)
    p_cancel = sum(lv.p_cancel * w for lv, w in zip(levels, cw) if w > 0) if any(cw) else None

    infos = tuple(LevelInfo(lv.level, lv.key, lv.n_trip_days, lv.n_days, lv.n_measure, w)
                  for lv, w in zip(levels, weights))
    used = max(infos, key=lambda x: x.weight).level if any(weights) else None
    return Estimate(measure, dist, p_cancel, used, infos)


def stop_fifth(conn, agency: str, route: str, direction, stop: str) -> int | None:
    row = conn.execute("SELECT fifth FROM stop_fifth WHERE agency=? AND route_id=? AND direction_id=? "
                       "AND stop_id=?", (agency, route or "", _d(direction), stop)).fetchone()
    return row[0] if row else None


def estimate(conn: sqlite3.Connection, agency: str, route: str, direction, stop: str, hour: int,
             day_type: str, measure: str, k: float = K_TRIP_DAYS) -> Estimate:
    if measure not in MEASURES:
        raise ValueError(f"unknown measure {measure!r}")
    fifth = stop_fifth(conn, agency, route, direction, stop)
    levels = []
    for level, key in level_keys(agency, route, direction, stop, hour, day_type, fifth):
        b = conn.execute("SELECT n_rows, n_trip_days, n_days, n_ran, n_dropped, n_cancelled "
                         "FROM dist_bucket WHERE key = ?", (key,)).fetchone() if key else None
        h = conn.execute("SELECT counts, n FROM dist_hist WHERE key = ? AND measure = ?",
                         (key, measure)).fetchone() if key else None
        if not b:
            levels.append(LevelData(level, key))
            continue
        counts = tuple(sorted(parse_counts(h[0]).items())) if h else ()
        levels.append(LevelData(level, key, *b, n_measure=h[1] if h else 0, counts=counts))
    return combine(measure, levels, k)


__all__ = ["OVER", "Estimate", "LevelData", "build", "combine", "estimate", "level_keys"]
