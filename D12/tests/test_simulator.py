"""The simulator, checked on cases small enough to work out by hand."""

import numpy as np
import pytest

from autoscaler.policies import StaticPolicy
from autoscaler.settings import load_settings
from autoscaler.simulator import Simulation, demand
from autoscaler.trace import Workload

# A replica with round numbers: 1 s to the first token, 0.1 s per token, 2 slots,
# each extra running request slows all by 50%; requests may wait 2x their idle first-token time.
ROUND = ["replica.prefill_base_s=1", "replica.prefill_s_per_token=0", "replica.tpot_s=0.1", "replica.slots=2",
         "replica.batch_slowdown=0.5", "replica.startup_s=50", "replica.startup_jitter_s=0",
         "slo.ttft_scale=2", "slo.tpot_ms=1000"]


def run(times, policy=None, initial=1, out_tokens=11, duration=100.0):
    cfg = load_settings(ROUND)
    workload = Workload(np.array(times, float), np.full(len(times), 10), np.full(len(times), out_tokens), duration)
    return Simulation(cfg, policy or StaticPolicy(initial), workload, initial).run()


class Scripted:
    """Wants `before` replicas until time `at`, then `after`."""
    period_s = 1.0

    def __init__(self, before, after, at):
        self.before, self.after, self.at = before, after, at

    def desired_replicas(self, obs):
        return self.before if obs.now_s < self.at else self.after


def test_one_request_alone_takes_its_idle_times():
    r = run([5.0])
    assert r.ttft_s[0] == pytest.approx(1.0) and r.tpot_s[0] == pytest.approx(0.1)
    assert r.summary["slo_attainment"] == 1.0


def test_two_requests_together_are_each_slowed_down():
    r = run([5.0, 5.0])                              # slowdown(2) = 1.5
    assert r.ttft_s == pytest.approx([1.5, 1.5]) and r.tpot_s == pytest.approx([0.15, 0.15])


def test_a_request_beyond_the_slots_waits_and_misses_its_target():
    r = run([5.0, 5.0, 5.0])
    # The first two finish at 5 + 2 s x 1.5 = 8; the third then runs alone: first token at 9.
    assert r.ttft_s[2] == pytest.approx(4.0)
    assert list(r.slo_ok) == [True, True, False]     # 4 s is over the 2 s limit


def test_a_fixed_fleet_costs_replicas_times_duration():
    assert run([1.0], initial=3).summary["replica_hours"] == pytest.approx(300 / 3600)


def test_a_new_replica_costs_from_the_order_and_serves_after_startup():
    in_time = run([70.0, 70.0, 70.0], policy=Scripted(1, 2, at=10))
    assert in_time.summary["replica_hours_by_phase"]["starting"] == pytest.approx(50 / 3600)
    assert in_time.ttft_s.max() == pytest.approx(1.5)        # the third request found the new replica
    too_early = run([30.0, 30.0, 30.0], policy=Scripted(1, 2, at=10))
    assert too_early.ttft_s.max() == pytest.approx(4.0)      # still starting at t = 30: it queued


def test_a_removed_replica_finishes_its_requests_and_costs_meanwhile():
    r = run([19.0, 19.0], policy=Scripted(2, 1, at=20), initial=2, out_tokens=101)
    assert not np.isnan(r.tpot_s).any()                      # both finished: the removed replica drained
    assert r.summary["replica_hours_by_phase"]["draining"] == pytest.approx(10 / 3600, abs=1.1 / 3600)


def test_demand_is_the_ideal_number_of_requests_per_second():
    cfg = load_settings(ROUND)
    workload = Workload(np.array([0.5, 0.5, 3.25]), np.full(3, 10), np.full(3, 11), 10.0)   # each takes 2 s alone
    d = demand(workload, cfg.replica)
    assert d[:6] == pytest.approx([1.0, 2.0, 1.0, 0.75, 1.0, 0.25])
    assert d.sum() == pytest.approx(6.0)                     # three requests x 2 s
