import math

import pytest

from scoring.histograms import (N_BINS, OVER, UNDER, Dist, bin_index, bin_lower, bin_upper, blend,
                                parse_counts, sql_bin)


@pytest.mark.parametrize("seconds, index", [
    (-601, UNDER), (-600, 1), (-571, 1), (-570, 2), (-1, 20), (0, 21), (29, 21), (30, 22),
    (3599, 140), (3600, OVER), (999999, OVER),
])
def test_bin_index_edges(seconds, index):
    assert bin_index(seconds) == index
    assert bin_lower(index) <= seconds < bin_upper(index)


def test_sql_bin_matches_python():
    import sqlite3
    db = sqlite3.connect(":memory:")
    for s in (-601, -600, -571, -1, 0, 29, 30, 3599, 3600):
        assert db.execute(f"SELECT {sql_bin('?')}".replace("?", str(s))).fetchone()[0] == bin_index(s)


def test_probabilities_on_bin_edges():
    d = Dist.from_values([-120, -90, -60, -30, 0, 60, 300, 330, 4000, 5000])
    assert d.p_below(-60) == pytest.approx(0.2)        # -120, -90 (strictly earlier than -1 min)
    assert d.p_at_least(300) == pytest.approx(0.4)     # 300, 330 and the two over-bin values
    assert d.p_at_least(3600) == pytest.approx(0.2)


def test_quantile_is_conservative_and_handles_over_bin():
    d = Dist.from_values([0] * 8 + [65, 4000])
    assert d.quantile(0.5) == 30          # upper edge of [0, 30)
    assert d.quantile(0.9) == 90          # 65 sits in [60, 90)
    assert d.quantile(0.95) == math.inf   # over bin


def test_blend_is_weighted_mixture():
    a, b = Dist.from_values([0]), Dist.from_values([600])
    m = blend([(a, 0.75), (b, 0.25)])
    assert m.probs[bin_index(0)] == pytest.approx(0.75) and m.probs[bin_index(600)] == pytest.approx(0.25)
    assert sum(m.probs) == pytest.approx(1)
    assert blend([(a, 0), (None, 1)]) is None


def test_empty_and_parse():
    assert Dist.from_counts({}) is None
    assert parse_counts("3:10,5:2,3:1") == {3: 11, 5: 2} and parse_counts(None) == {}
    assert len(Dist.from_values([1]).probs) == N_BINS
