"""Benchmark reporting: frontiers and equal-SLO costs; and one tiny end-to-end benchmark."""

import json

import pytest

from pas.sim import bench, report
from pas.util import PasError


def row(family, hours, slo, run=0, role=None):
    return {"family": family, "role": role, "replica_hours": hours, "slo_attainment": slo, "run": run}


def test_frontier_drops_points_beaten_on_both_counts():
    rows = [row("a", 100, 0.90), row("a", 120, 0.89), row("a", 150, 0.99), row("a", 100, 0.85)]
    assert [(r["replica_hours"], r["slo_attainment"]) for r in report.frontier(rows)] == [(100, 0.90), (150, 0.99)]


def test_cost_at_interpolates_and_never_extrapolates():
    front = report.frontier([row("a", 100, 0.96), row("a", 200, 0.98)])
    assert report.cost_at(front, 0.97) == pytest.approx(150)
    assert report.cost_at(front, 0.99) is None           # beyond its best point: no number
    assert report.cost_at(front, 0.95) == 100            # its cheapest point already attains 95%


def test_equal_slo_table_and_markdown():
    rows = [row("a", 100, 0.96), row("a", 200, 0.99), row("b", 50, 0.5)]
    table = report.equal_slo_table(rows)
    assert table["a"]["97%"] == pytest.approx(133.33, abs=0.01) and table["b"]["99%"] is None
    assert "not reached" in report.markdown(rows) and "| a |" in report.markdown(rows)


def test_benchmark_runs_every_grid_point_and_reports(burstgpt, results_root, monkeypatch, tmp_path):
    rows = [(t, "ChatGPT", 100, 20) for t in range(0, 600, 3)]
    burstgpt(rows)   # writes the trace file the sets below point at
    sets = ["trace.path=t.csv", "trace.spread_within_second=false", "forecast.test_days=[0, 1]", "sim.workers=1",
            'sim.benchmark=[{name: static, role: keda, policy: static, grid: {replicas: [1, 2]}}, '
            '{name: oracle, role: oracle, policy: oracle, grid: {target_per_replica: [3]}}]']
    from pas.config import load_config

    out = bench.benchmark(load_config(sets=sets), [], sets)
    runs = report.load_runs(out.path)
    assert [(r["family"], r["settings"]) for r in runs] == [
        ("static", {"replicas": 1}), ("static", {"replicas": 2}), ("oracle", {"target_per_replica": 3})]
    assert all(r["simulated"] and r["requests"] == 200 for r in runs)
    assert runs[1]["replica_hours"] == pytest.approx(48)             # 2 replicas x 24 h
    assert (out.path / "timeline_002.npz").exists()
    assert runs[0]["role"] == "keda" and report.by_role(runs) == {"keda": "static", "oracle": "oracle"}
    assert report.timeline_chart(out.path, [runs[0], runs[2]], tmp_path / "t.png").exists()
    assert report.frontier_chart(runs, ["keda", "ours"], "t", tmp_path / "f.png").exists()   # no "ours": skipped
    assert report.nearest(runs, "keda", 0.5)["family"] == "static"
    with pytest.raises(PasError, match="no family with role"):
        report.nearest(runs, "ours", 0.98)
    assert json.loads((out.path / "runs.jsonl").read_text().splitlines()[0])["run"] == 0
