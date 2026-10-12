"""Trace replay (pas.replay): summaries, cost, the static policy and pre-flight checks."""

import pytest

from pas.config import load_config
from pas.replay import replay, replay_summary, replicas_for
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


def test_static_policy():
    assert replicas_for(load_config(sets=["autoscaler.params.static.replicas=3"])) == 3
    with pytest.raises(PasError):                      # autoscalers arrive in Stage 5
        replicas_for(load_config(sets=["autoscaler.policy=keda", "autoscaler.params={}"]))


def test_replay_refuses_a_kv_cache_too_small_for_the_trace(monkeypatch):
    cfg = load_config(sets=["backend.params.ctx_size=4096", "experiment.require_ac_power=false"])
    monkeypatch.setattr("pas.replay.load_trace", lambda cfg: [object()])
    monkeypatch.setattr("pas.replay.SloModel.from_profile", lambda cfg: None)
    with pytest.raises(PasError, match="KV cache too small"):
        replay(cfg, "local")
