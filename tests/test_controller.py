"""The cluster controller: counters, the Observation it builds, and when it scales."""

import time

import pytest

from pas import controller as ctl
from pas.config import load_config
from pas.interfaces import AutoscalingPolicy, ReplicaPhase


class Wants(AutoscalingPolicy):
    period_s = 5.0

    def __init__(self, *answers):
        self.answers, self.seen = list(answers), []

    def desired_replicas(self, obs):
        self.seen.append(obs)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


@pytest.fixture
def scaled(monkeypatch):
    calls = []
    monkeypatch.setattr(ctl, "scale", lambda cfg, n: calls.append(n))
    return calls


def test_counters_give_requests_in_the_system():
    c = ctl.GatewayCounters()
    c.arrived(100)
    c.arrived(50)
    c.finished(20)
    assert c.read() == {"requests": 2, "prompt_tokens": 150, "completed": 1, "generation_tokens": 20}
    obs = ctl.observation(7.0, c.read(), {"b": {"ready": True, "deleting": True},
                                           "a": {"ready": True, "deleting": False},
                                           "c": {"ready": False, "deleting": False}})
    assert obs.extra["in_system"] == 1 and obs.extra["scrape_s"] == 7.0
    assert [r.phase for r in obs.replicas] == [ReplicaPhase.READY, ReplicaPhase.DRAINING, ReplicaPhase.STARTING]


def test_step_scales_only_on_change_and_within_the_bounds(scaled):
    cfg = load_config()                                  # min 1, max 4
    policy = Wants(3, 3, 99, 0)
    c = ctl.Controller(cfg, policy, ctl.GatewayCounters(), dict)
    decisions = [c.step(float(t))["desired"] for t in range(4)]
    assert decisions == [3, 3, 4, 1]
    assert scaled == [3, 4, 1]                           # the second 3 changed nothing


def test_loop_reports_decisions_and_stop_raises_a_policy_error(scaled):
    cfg = load_config()
    seen = []
    policy = Wants(2)
    c = ctl.Controller(cfg, policy, ctl.GatewayCounters(), dict, on_decision=seen.append)
    policy.period_s = 0.01                               # after the check: the test should not wait 5 s
    c.start()
    deadline = time.monotonic() + 5
    while not seen and time.monotonic() < deadline:
        time.sleep(0.001)
    c.stop()
    assert seen[0]["desired"] == 2 and scaled == [2]

    class Broken(AutoscalingPolicy):
        def desired_replicas(self, obs):
            raise RuntimeError("no forecast")

    Broken.period_s = 5.0
    c = ctl.Controller(cfg, Broken(), ctl.GatewayCounters(), dict)
    c.start()
    while c.error is None and time.monotonic() < deadline:   # let the loop reach its first decision
        time.sleep(0.001)
    with pytest.raises(RuntimeError, match="no forecast"):
        c.stop()


def test_control_period_must_match_the_scrape_interval():
    from pas.util import PasError

    slow = Wants(1)
    slow.period_s = 15.0
    with pytest.raises(PasError, match="control period"):
        ctl.Controller(load_config(), slow, ctl.GatewayCounters(), dict)
