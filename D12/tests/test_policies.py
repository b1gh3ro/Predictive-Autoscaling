"""The policies: Kubernetes' HPA rules and our forecast-driven controller."""

import pytest

from autoscaler.policies import Observation, build_policy
from autoscaler.settings import load_settings


def obs(now=0.0, replicas=1, in_system=0, utilization=(), future_peak=None):
    return Observation(now, now, replicas, in_system, {}, list(utilization), future_peak)


def policy(name, *overrides):
    return build_policy(load_settings([f"policy.name={name}", *overrides]))


def test_keda_sizes_for_the_load_in_the_system():
    p = policy("keda")                                   # target 3 per replica
    assert p.desired_replicas(obs(replicas=1, in_system=7)) == 3
    assert p.desired_replicas(obs(replicas=3, in_system=9.8)) == 3     # within the 10% tolerance


def test_hpa_scale_up_is_limited_to_double_or_plus_four():
    p = policy("keda")
    assert p.desired_replicas(obs(replicas=1, in_system=300)) == 5     # 1 + 4
    assert p.desired_replicas(obs(replicas=10, in_system=300)) == 20   # 2 x 10


def test_hpa_scales_down_only_after_its_window():
    p = policy("keda")                                   # 300 s window
    assert p.desired_replicas(obs(0, replicas=1, in_system=9)) == 3
    assert p.desired_replicas(obs(15, replicas=3, in_system=0)) == 3   # the need at t = 0 still counts
    assert p.desired_replicas(obs(299, replicas=3, in_system=0)) == 3
    assert p.desired_replicas(obs(316, replicas=3, in_system=0)) == 1


def test_cpu_hpa_follows_utilization():
    p = policy("hpa_cpu")                                # target 70%
    assert p.desired_replicas(obs(replicas=1, utilization=[0.98])) == 2    # ceil(0.98 / 0.7)
    assert p.desired_replicas(obs(replicas=1, utilization=[0.72])) == 1    # within the tolerance
    assert p.desired_replicas(obs(replicas=2, utilization=[0.98])) == 2    # one more is already starting
    assert p.desired_replicas(obs(replicas=1)) == 1                        # no data: no change


def test_our_controller_never_goes_below_what_the_present_load_needs():
    p = policy("oracle")                                 # target 3
    assert p.desired_replicas(obs(in_system=1, future_peak=10.0)) == 4     # sized for the future
    assert p.desired_replicas(obs(10, in_system=13, future_peak=0.0)) == 5 # ... and never below the present


def test_our_controller_holds_replicas_for_its_window():
    p = policy("oracle")                                 # 60 s window
    assert p.desired_replicas(obs(0, future_peak=9.0)) == 3
    assert p.desired_replicas(obs(30, future_peak=0.0)) == 3
    assert p.desired_replicas(obs(61, future_peak=0.0)) == 1


def test_oracle_exists_only_in_the_simulator():
    with pytest.raises(SystemExit):
        policy("oracle").desired_replicas(obs())


def test_recent_max_forecasts_the_highest_recent_load_plus_the_margin():
    p = policy("recent_max", "policy.recent_max.margin=1", "policy.recent_max.window_s=120")
    assert p.forecast_peak(obs(0, in_system=5)) == 6
    assert p.forecast_peak(obs(60, in_system=2)) == 6             # 5 was seen 60 s ago: still counts
    assert p.forecast_peak(obs(125, in_system=2)) == 3            # now older than the window


def test_live_trained_forecasters_load_with_the_usual_feature_formulas():
    from autoscaler import forecaster
    if not forecaster.model_path(load_settings(), "rate_length_live", 0.9).exists():
        pytest.skip("run: uv run python -m autoscaler train-live")
    p = policy("predictive", "policy.predictive.features=rate_length_live")
    assert p.forecaster.feature_set == "rate_length"
