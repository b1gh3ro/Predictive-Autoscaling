"""The policies: Kubernetes' HPA rules, and our forecast-driven controller."""

import pytest

from pas.config import load_config
from pas.interfaces import Observation, ReplicaPhase, ReplicaState
from pas.policies import (
    EwmaUcbPolicy,
    HpaCpuPolicy,
    KedaPolicy,
    OraclePolicy,
    StaticPolicy,
    build_policy,
)
from pas.util import PasError


def obs(now=0.0, ready=1, starting=0, in_system=0, utilization=None, **extra):
    replicas = tuple(ReplicaState(str(i), ReplicaPhase.READY if i < ready else ReplicaPhase.STARTING, 0.0)
                     for i in range(ready + starting))
    return Observation(now, replicas, extra={"in_system": in_system, "scrape_s": now,
                                             "utilization": utilization or {}, **extra})


def policy(name, *sets):
    return build_policy(load_config(sets=[f"autoscaler.policy={name}", *sets]))


def test_build_policy_returns_each_kind():
    assert isinstance(policy("static"), StaticPolicy)
    assert isinstance(policy("keda"), KedaPolicy)
    assert isinstance(policy("hpa_cpu"), HpaCpuPolicy)
    assert isinstance(policy("ewma_ucb"), EwmaUcbPolicy)
    assert isinstance(policy("oracle"), OraclePolicy)
    assert policy("keda").period_s == 15 and policy("oracle").period_s == 5


def test_keda_sizes_for_the_load_in_the_system():
    p = policy("keda")                                   # target 3 per replica
    assert p.desired_replicas(obs(ready=1, in_system=7)) == 3
    assert p.desired_replicas(obs(ready=2, in_system=6)) == 2


def test_keda_ignores_a_ratio_within_the_tolerance():
    assert policy("keda").desired_replicas(obs(ready=3, in_system=9.8)) == 3   # 9.8 / (3 x 3) = 1.09


def test_hpa_scale_up_is_limited_to_double_or_plus_four():
    p = policy("keda")
    assert p.desired_replicas(obs(ready=1, in_system=300)) == 5      # 1 + 4
    assert p.desired_replicas(obs(ready=10, in_system=300)) == 20    # 2 x 10


def test_hpa_scales_down_only_after_the_window():
    p = policy("keda")                                   # 300 s scale-down window
    assert p.desired_replicas(obs(0, ready=1, in_system=9)) == 3
    assert p.desired_replicas(obs(15, ready=3, in_system=0)) == 3    # the recommendation of t = 0 still counts
    assert p.desired_replicas(obs(299, ready=3, in_system=0)) == 3
    assert p.desired_replicas(obs(316, ready=3, in_system=0)) == 1


def test_cpu_hpa_follows_utilization_and_waits_for_starting_replicas():
    p = policy("hpa_cpu")                                # target 70%
    assert p.desired_replicas(obs(ready=1, utilization={"0": 0.98})) == 2          # ceil(0.98 / 0.7)
    assert p.desired_replicas(obs(ready=1, utilization={"0": 0.72})) == 1          # within the tolerance
    # One replica at 98% with one more already starting: (0.98 + 0) / 2 is under the target.
    assert p.desired_replicas(obs(ready=1, starting=1, utilization={"0": 0.98})) == 2
    assert p.desired_replicas(obs(ready=1)) == 1                                   # no data: no change


def test_oracle_provisions_for_the_future_peak_and_never_below_the_present():
    p = policy("oracle")                                 # target 3
    assert p.desired_replicas(obs(in_system=1, future_peak=10.0)) == 4
    assert p.desired_replicas(obs(10, in_system=13, future_peak=0.0)) == 5
    with pytest.raises(PasError, match="simulator"):
        policy("oracle").desired_replicas(obs())


def test_forecast_controller_holds_replicas_for_its_window():
    p = policy("oracle")                                 # 60 s scale-down window
    assert p.desired_replicas(obs(0, future_peak=9.0)) == 3
    assert p.desired_replicas(obs(30, future_peak=0.0)) == 3
    assert p.desired_replicas(obs(61, future_peak=0.0)) == 1


def test_ewma_ucb_adds_headroom_for_spread_and_trend():
    flat, noisy = policy("ewma_ucb", "autoscaler.params.ewma_ucb.k=0"), policy("ewma_ucb")
    for t, x in enumerate([0, 12, 0, 12, 0, 12]):
        low = flat.desired_replicas(obs(float(5 * t), in_system=x))
        high = noisy.desired_replicas(obs(float(5 * t), in_system=x))
    assert high > low
    rising = policy("ewma_ucb", "autoscaler.params.ewma_ucb.k=0")
    for t in range(6):
        up = rising.desired_replicas(obs(float(5 * t), in_system=3 * t))
    assert up > 5                                        # above ceil(15 / 3): the trend is extrapolated


def test_simulated_hpa_refuses_a_scale_up_window():
    with pytest.raises(PasError, match="scale-up stabilization"):
        policy("keda", "autoscaler.params.keda.scale_up_window_s=30")


def test_a_quantile_without_a_model_is_refused_when_the_config_loads():
    with pytest.raises(PasError, match="has no model"):
        load_config(sets=["autoscaler.params.predictive.quantile=0.85"])
