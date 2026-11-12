"""Trace replay (pas.replay): summaries, cost with a fixed count and with an autoscaler, pre-flight checks."""

import pytest

from pas.config import load_config
from pas.replay import held_replica_seconds, replay, replay_summary
from pas.util import PasError

MAX_LAG = 0.1


def test_replay_summary(record):
    s = replay_summary([record(pod="a", sent=0), record(pod="b", sent=1, slo_ok=False),
                        record(ok=False, sent=2), record(pod="a", sent=3)], replicas=2, max_lag_s=MAX_LAG)
    assert s["slo_attainment"] == 0.5 and s["requests_per_pod"] == {"a": 2, "b": 1}
    assert s["makespan_s"] == pytest.approx(4.0) and s["replica_seconds"] == pytest.approx(8.0)
    assert s["goodput_req_per_s"] == pytest.approx(0.5)


def test_cost_includes_a_trailing_timeout(record):
    s = replay_summary([record(sent=0.0), record(ok=False, sent=1.0, e2e=300.0)], replicas=1, max_lag_s=MAX_LAG)
    assert s["makespan_s"] == pytest.approx(301.0) and s["replica_seconds"] == pytest.approx(301.0)


def test_timeouts_stay_in_the_ttft_tail(record):
    s = replay_summary([record(sent=0.0), record(ok=False, e2e=300.0, error="ReadTimeout: ")],
                       replicas=1, max_lag_s=MAX_LAG)
    assert s["timeouts"] == 1
    assert s["ttft_s"]["n"] == 1 and s["ttft_s"]["max"] == pytest.approx(0.1)        # successes only
    assert s["ttft_incl_failures_s"]["n"] == 2 and s["ttft_incl_failures_s"]["max"] == 300.0


def test_summary_of_an_all_failed_replay_has_every_field(record):
    ok = replay_summary([record()], replicas=1, max_lag_s=MAX_LAG)
    failed = replay_summary([record(ok=False)], replicas=1, max_lag_s=MAX_LAG)
    assert set(ok) == set(failed) and failed["slo_attainment"] == 0.0


def snaps(*counts, start=10.0):
    """One snapshot per second from `start`, with that many pods each."""
    return [{"mono": start + i, "pods": {f"p{k}": {} for k in range(n)}} for i, n in enumerate(counts)]


def test_held_replica_seconds_is_the_area_under_the_pod_count():
    s = snaps(1, 1, 3, 3, 2)                               # at t = 10, 11, 12, 13, 14
    assert held_replica_seconds(s, 10.0, 15.0) == pytest.approx(10.0)
    assert held_replica_seconds(s, 11.5, 13.5) == pytest.approx(0.5 + 3 + 1.5)   # clipped at both ends
    assert held_replica_seconds(s, 14.0, 20.0) == pytest.approx(12.0)            # the last count holds to the end


def test_an_autoscaled_replay_costs_its_pod_seconds(record):
    s = replay_summary([record(sent=10.0, e2e=4.0)], None, MAX_LAG, snaps(1, 1, 3, 3, 2))
    assert s["replica_seconds"] == pytest.approx(8.0) and s["mean_replicas"] == pytest.approx(2.0)
    assert s["replicas"] is None
    # With a tail, the replicas still held after the last request are counted too (the last count holds).
    tail = replay_summary([record(sent=10.0, e2e=4.0)], None, MAX_LAG, snaps(1, 1, 3, 3, 2), tail_s=3.0)
    assert tail["replica_seconds"] == pytest.approx(8.0 + 2 + 2 * 2) and tail["cost_window_s"] == pytest.approx(7.0)


def test_oracle_is_refused_on_the_cluster(monkeypatch):
    cfg = load_config(sets=["autoscaler.policy=oracle", "experiment.require_ac_power=false"])
    monkeypatch.setattr("pas.replay.load_trace", lambda cfg: [object()])     # no trace file or profile needed
    monkeypatch.setattr("pas.replay.SloModel.from_profile", lambda cfg: None)
    monkeypatch.setattr("pas.replay.check_kv_capacity", lambda cfg: None)
    with pytest.raises(PasError, match="only in the simulator"):
        replay(cfg, "cluster")


def test_replay_refuses_a_kv_cache_too_small_for_the_trace(monkeypatch):
    cfg = load_config(sets=["backend.params.ctx_size=4096", "experiment.require_ac_power=false"])
    monkeypatch.setattr("pas.replay.load_trace", lambda cfg: [object()])
    monkeypatch.setattr("pas.replay.SloModel.from_profile", lambda cfg: None)
    with pytest.raises(PasError, match="KV cache too small"):
        replay(cfg, "local")
