"""Reading costs off a policy's curve at equal SLO attainment."""

import pytest

from autoscaler import benchmark


def row(hours, slo):
    return {"family": "a", "replica_hours": hours, "slo_attainment": slo}


def test_frontier_drops_points_beaten_on_both_counts():
    rows = [row(100, 0.90), row(120, 0.89), row(150, 0.99), row(100, 0.85)]
    assert [(r["replica_hours"], r["slo_attainment"]) for r in benchmark.frontier(rows)] == [(100, 0.90), (150, 0.99)]


def test_cost_at_interpolates_and_never_guesses_beyond_the_data():
    front = benchmark.frontier([row(100, 0.96), row(200, 0.98)])
    assert benchmark.cost_at(front, 0.97) == pytest.approx(150)
    assert benchmark.cost_at(front, 0.95) == 100         # its cheapest point already attains 95%
    assert benchmark.cost_at(front, 0.99) is None        # no point reaches 99%
