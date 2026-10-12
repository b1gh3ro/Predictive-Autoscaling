"""Comparing finished replays (pas.analysis), on synthetic results folders."""

import json

import pytest
import yaml

from pas import analysis
from pas.config import load_config
from pas.slo import SloModel
from pas.util import PasError

# Scaled SLO with an idle TTFT of 0.2 s for every prompt length: TTFT limit 5 x 0.2 = 1.0 s.
SLO = SloModel(load_config(sets=["slo.mode=scaled", "slo.ttft_scale=5"]), [(100, 0.2)])


def _write_run(tmp_path, name, replicas, records, ratio=None):
    d = tmp_path / name
    d.mkdir()
    (d / "config.yaml").write_text(yaml.safe_dump({"autoscaler": {"params": {"static": {"replicas": replicas}}}}))
    (d / "summary.json").write_text(json.dumps({"replicas": replicas}))   # old-style: fields missing on purpose
    (d / "slo.json").write_text(json.dumps(SLO.describe()))
    if ratio:
        (d / "session_check.json").write_text(json.dumps({"ratio": ratio}))
    (d / "requests.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    return d


def test_rows_are_recomputed_from_the_records(tmp_path, record):
    recs = [record(ttft=0.5, pod="a"), record(ttft=0.9, pod="b"), record(ttft=1.5, pod="a"),
            record(ok=False, e2e=300.0, error="ReadTimeout: ")]
    row = analysis.run_row(analysis.load_run(_write_run(tmp_path, "r1", 2, recs, ratio=1.25)), max_lag_s=0.1)
    assert row["timeouts"] == 1                          # recomputed, although summary.json lacks it
    assert row["slo_attainment"] == pytest.approx(0.5)   # 0.5 s and 0.9 s pass; 1.5 s and the timeout fail
    # Machine at 125% -> limit 1.0 / 1.25 = 0.8 s: only the 0.5 s request still passes.
    assert row["slo_attainment_machine_adjusted"] == pytest.approx(0.25)
    assert row["ttft_p99_s"] > 290                       # the timeout is in the tail, not hidden
    assert row["pod_imbalance"] == pytest.approx(4 / 3)  # pod a served 2 of 3: 1.33x an even share (1.5)
    row2 = analysis.run_row(analysis.load_run(_write_run(tmp_path, "r2", 2, [record(ttft=0.5)] * 4)), max_lag_s=0.1)
    g = analysis.by_setting([row, row2])
    assert len(g) == 1 and g[0]["runs"] == 2 and g[0]["slo_attainment_spread"] == pytest.approx(0.5)
    assert g[0]["machine_ratio_mean"] == pytest.approx(1.25)   # the run without a session check is skipped


def test_a_pod_that_served_nothing_counts_as_imbalance(tmp_path, record):
    recs = [record(pod="a")] * 4                        # 2 replicas, but only pod a ever answered
    row = analysis.run_row(analysis.load_run(_write_run(tmp_path, "r", 2, recs)), max_lag_s=0.1)
    assert row["pod_imbalance"] == pytest.approx(2.0)  # busiest pod got twice an even share


def test_a_run_where_every_request_failed(tmp_path, record):
    row = analysis.run_row(analysis.load_run(_write_run(tmp_path, "r", 1, [record(ok=False)] * 3)), max_lag_s=0.1)
    assert row["slo_attainment"] == 0.0 and row["tpot_p95_s"] is None


def test_a_non_replay_folder_is_rejected(tmp_path):
    with pytest.raises(PasError):
        analysis.load_run(tmp_path)


def test_analyze_writes_charts_and_table(tmp_path, results_root, record):
    runs = [_write_run(tmp_path, f"r{n}", n, [record(ttft=0.1 * n, sent=float(i)) for i in range(5)])
            for n in (1, 2)]
    out = analysis.analyze(load_config(), runs)
    for f in ("runs.json", "by_replicas.json", "README.md", "slo_attainment.png", "cost_vs_slo.png", "ttft_cdf.png"):
        assert (out / f).exists(), f
    assert "| r1 | 1 |" in (out / "README.md").read_text()
