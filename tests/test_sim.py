"""The simulator: one replica's timing, queueing, startup delay, draining and cost."""

import numpy as np
import pytest

from pas.config import load_config
from pas.interfaces import AutoscalingPolicy
from pas.policies import StaticPolicy
from pas.sim.engine import Simulation, demand_series, service_s
from pas.trace import Workload
from pas.util import PasError

# A replica with round numbers: 1 s prefill, 0.1 s per token, 2 slots, 50% slowdown per extra request.
SETS = ["sim.replica.prefill_base_s=1", "sim.replica.prefill_s_per_token=0", "sim.replica.tpot_s=0.1",
        "sim.replica.slots=2", "sim.replica.batch_slowdown=0.5", "sim.replica.startup_s=50",
        "sim.replica.startup_jitter_s=0", "slo.mode=fixed", "slo.ttft_ms=2000", "slo.tpot_ms=1000"]


def workload(times, out_tokens=11, duration=100.0):
    n = len(times)
    return Workload(np.array(times, float), np.full(n, 10), np.full(n, out_tokens), duration)


def simulate(times, policy=None, initial=None, sets=(), **kw):
    cfg = load_config(sets=[*SETS, *sets])
    return Simulation(cfg, policy or StaticPolicy(initial or 1), workload(times, **kw), initial).run()


class Scripted(AutoscalingPolicy):
    """Wants `before` replicas until time `at`, then `after`."""
    period_s = 1.0

    def __init__(self, before, after, at):
        self.before, self.after, self.at = before, after, at

    def desired_replicas(self, obs):
        return self.before if obs.now_s < self.at else self.after


def test_one_request_alone_takes_its_unloaded_times():
    r = simulate([5.0])
    assert r.ttft_s[0] == pytest.approx(1.0)
    assert r.tpot_s[0] == pytest.approx(0.1)
    assert r.summary["slo_attainment"] == 1.0


def test_two_requests_together_are_each_slowed_down():
    r = simulate([5.0, 5.0])
    assert r.ttft_s == pytest.approx([1.5, 1.5])   # slowdown(2) = 1.5
    assert r.tpot_s == pytest.approx([0.15, 0.15])


def test_a_request_beyond_the_slots_waits_for_one():
    r = simulate([5.0, 5.0, 5.0])
    # The first two finish at 5 + 2 s x 1.5 = 8; the third then runs alone: first token at 9.
    assert r.ttft_s[2] == pytest.approx(4.0)
    assert not r.slo_ok[2] and r.slo_ok[:2].all()   # 4 s > the 2 s limit


def test_a_slowdown_ends_when_the_other_request_finishes():
    r = simulate([0.0, 0.0], out_tokens=11)
    r2 = Simulation(load_config(sets=SETS), StaticPolicy(1),
                    Workload(np.array([0.0, 0.0]), np.array([10, 10]), np.array([11, 21]), 100.0)).run()
    # Both run at 1.5x until the short one ends at 3 s; the long one's last 1 s of work then runs alone.
    assert (r2.ttft_s[1] + r2.tpot_s[1] * 20) == pytest.approx(4.0)
    assert r.summary["tpot_s"]["max"] == pytest.approx(0.15)


def test_static_cost_is_replicas_times_duration():
    r = simulate([1.0], initial=3)
    assert r.summary["replica_seconds"] == pytest.approx(300.0)
    assert r.summary["replica_seconds_by_phase"]["starting"] == 0


def test_a_new_replica_costs_from_the_order_and_serves_after_startup():
    r = simulate([70.0, 70.0, 70.0], policy=Scripted(1, 2, at=10))
    cost = r.summary["replica_seconds_by_phase"]
    assert cost["starting"] == pytest.approx(50, abs=1.1)        # ordered at the first tick after t = 10
    assert r.ttft_s.max() == pytest.approx(1.5)                  # the third request found the new replica
    late = simulate([30.0, 30.0, 30.0], policy=Scripted(1, 2, at=10))
    assert late.ttft_s.max() == pytest.approx(4.0)               # still starting at t = 30: it queued


def test_a_removed_replica_finishes_its_requests_and_costs_meanwhile():
    r = simulate([19.0, 19.0], policy=Scripted(2, 1, at=20), initial=2, out_tokens=101)
    assert not np.isnan(r.tpot_s).any()                          # both finished: the victim drained
    assert r.summary["replica_seconds_by_phase"]["draining"] == pytest.approx(10, abs=1.1)   # 11 s job, 1 s in


def test_demand_is_the_ideal_concurrency_per_second():
    cfg = load_config(sets=SETS)
    w = workload([0.5, 0.5, 3.25], out_tokens=11, duration=10)   # each takes 2 s alone
    assert service_s(w, cfg.sim.replica) == pytest.approx([2, 2, 2])
    d = demand_series(w, cfg.sim.replica)
    assert d[:6] == pytest.approx([1.0, 2.0, 1.0, 0.75, 1.0, 0.25])
    assert d.sum() == pytest.approx(6.0)                         # three requests x 2 s


def test_scale_to_zero_is_refused():
    with pytest.raises(PasError, match="min_replicas"):
        simulate([1.0], sets=["cluster.min_replicas=0", "cluster.initial_replicas=0"])


def test_simulated_verdicts_equal_the_slo_model():
    """The simulator judges all requests at once with arrays; the result must be SloModel.judge's."""
    from pas.sim.engine import sim_slo

    for sets in ([], ["slo.mode=scaled", "slo.ttft_scale=1.2"]):
        cfg = load_config(sets=[*SETS, *sets])
        w = Workload(np.array([0.0, 0.0, 0.0, 50.0]), np.array([10, 10, 10, 10]), np.array([11, 11, 11, 1]), 100.0)
        r = Simulation(cfg, StaticPolicy(1), w).run()
        slo = sim_slo(cfg)
        for i in range(len(w)):
            tpot = None if np.isnan(r.tpot_s[i]) else float(r.tpot_s[i])
            assert r.slo_ok[i] == slo.judge(10, float(r.ttft_s[i]), tpot)["slo_ok"]
        assert not r.slo_ok.all() and r.slo_ok.any()
