"""Fixed-bin delay histograms: 30 s bins from -10 to +60 min, plus under/over bins.

Bin 0 = under (< -10 min), bins 1..140 = [-600 + 30*(i-1), -600 + 30*i),
bin 141 = over (>= +60 min, including "no next bus").
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

BIN_S = 30
LOW_S = -600
HIGH_S = 3600
N_INNER = (HIGH_S - LOW_S) // BIN_S  # 140
UNDER, OVER = 0, N_INNER + 1
N_BINS = N_INNER + 2


def bin_index(seconds: int) -> int:
    if seconds < LOW_S:
        return UNDER
    if seconds >= HIGH_S:
        return OVER
    return 1 + (seconds - LOW_S) // BIN_S


def bin_lower(i: int) -> float:
    return -math.inf if i == UNDER else LOW_S + (i - 1) * BIN_S


def bin_upper(i: int) -> float:
    return math.inf if i == OVER else LOW_S + i * BIN_S


# SQL twin of bin_index, for building histograms inside SQLite.
def sql_bin(expr: str) -> str:
    return (f"CASE WHEN {expr} < {LOW_S} THEN {UNDER} WHEN {expr} >= {HIGH_S} THEN {OVER} "
            f"ELSE 1 + ({expr} - ({LOW_S})) / {BIN_S} END")


@dataclass(frozen=True)
class Dist:
    """A probability distribution over the bins (sums to 1)."""

    probs: tuple[float, ...]

    @classmethod
    def from_counts(cls, counts: Mapping[int, float]) -> Dist | None:
        total = sum(counts.values())
        if total <= 0:
            return None
        return cls(tuple(counts.get(i, 0) / total for i in range(N_BINS)))

    @classmethod
    def from_values(cls, values: Iterable[int]) -> Dist | None:
        counts: dict[int, int] = {}
        for v in values:
            counts[bin_index(v)] = counts.get(bin_index(v), 0) + 1
        return cls.from_counts(counts)

    def p_below(self, seconds: int) -> float:
        """P(delay < seconds). Exact when seconds is on a bin edge (multiples of 30 s)."""
        return sum(p for i, p in enumerate(self.probs) if bin_upper(i) <= seconds)

    def p_at_least(self, seconds: int) -> float:
        """P(delay >= seconds). Exact on bin edges."""
        return sum(p for i, p in enumerate(self.probs) if bin_lower(i) >= seconds)

    def quantile(self, q: float) -> float:
        """Upper edge of the bin where the CDF reaches q (conservative); inf in the over bin."""
        cum = 0.0
        for i, p in enumerate(self.probs):
            cum += p
            if cum >= q - 1e-12:
                return bin_upper(i)
        return math.inf


def blend(parts: Iterable[tuple[Dist, float]]) -> Dist | None:
    parts = [(d, w) for d, w in parts if d is not None and w > 0]
    total = sum(w for _, w in parts)
    if not parts or total <= 0:
        return None
    return Dist(tuple(sum(d.probs[i] * w for d, w in parts) / total for i in range(N_BINS)))


def parse_counts(packed: str | None) -> dict[int, int]:
    """'3:10,5:2' -> {3: 10, 5: 2} (the format build_dist stores)."""
    if not packed:
        return {}
    out = {}
    for item in packed.split(","):
        b, c = item.split(":")
        out[int(b)] = out.get(int(b), 0) + int(c)
    return out
