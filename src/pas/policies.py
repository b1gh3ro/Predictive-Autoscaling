"""Autoscaling policies: each turns an Observation into a replica count.

  static      a fixed count.
  keda        Kubernetes' HPA fed with requests in the system (what KEDA does). REACTIVE: it
              sizes the fleet for the load that is in the system now.
  hpa_cpu     Kubernetes' HPA on CPU utilization. Reactive, on a signal that saturates.
  predictive  OURS: size the fleet for the load FORECAST one startup time ahead, at a chosen
              quantile, never below what the load in the system needs right now.
  ewma_ucb    the same controller with a forecaster that needs no training.
  oracle      the same controller with the true future (simulator only): the best any
              forecaster could do, so the gap to it is what better forecasting could still win.

On the real cluster keda and hpa_cpu are Kubernetes' own controller
(deploy/autoscalers.py). Here they are a re-implementation of its documented
algorithm, for the simulator: desired = ceil(current x metric / target) unless
within the 10% tolerance, the highest recommendation of the scale-down
window, and at most doubling (or +4) per sync.

A policy keeps memory between calls (recent recommendations, smoothed load)
but touches nothing outside itself: the environment calls
`desired_replicas(obs)` every `period_s` and applies the answer.
"""

from __future__ import annotations

import math
from collections import deque

from pas.config import Config
from pas.deploy.autoscalers import K8S_DEFAULT_TOLERANCE, K8S_DEFAULT_UP_PODS
from pas.interfaces import AutoscalingPolicy, Observation, ReplicaPhase
from pas.plugins import params
from pas.util import PasError


class _Window:
    """The highest recommendation of the last `window_s` seconds (a stabilization window):
    a replica is removed only when nothing in that time needed it."""

    def __init__(self, window_s: float):
        self.window_s = window_s
        self.recent: deque = deque()   # (time, recommendation)

    def highest(self, now: float, recommendation: int) -> int:
        self.recent.append((now, recommendation))
        while self.recent[0][0] < now - self.window_s:
            self.recent.popleft()
        return max(r for _, r in self.recent)


def _count(obs: Observation, *phases: ReplicaPhase) -> int:
    return sum(r.phase in phases for r in obs.replicas)


class StaticPolicy(AutoscalingPolicy):
    def __init__(self, replicas: int):
        self.replicas = replicas

    def desired_replicas(self, obs: Observation) -> int:
        return self.replicas


class _HpaPolicy(AutoscalingPolicy):
    """Kubernetes' Horizontal Pod Autoscaler; subclasses supply the metric's recommendation."""

    def __init__(self, cfg: Config, p):
        if p.scale_up_window_s:
            raise PasError("the simulated HPA has no scale-up stabilization window; set scale_up_window_s to 0")
        self.period_s = cfg.sim.hpa_sync_s
        self.p = p
        self.window = _Window(p.scale_down_window_s)

    def recommend(self, obs: Observation, current: int) -> int:
        raise NotImplementedError

    def desired_replicas(self, obs: Observation) -> int:
        current = _count(obs, ReplicaPhase.STARTING, ReplicaPhase.READY)   # the Deployment's replica count
        raw = max(self.recommend(obs, current), 1)
        held = self.window.highest(obs.now_s, raw)     # every recommendation is remembered, also when scaling up
        if raw > current:
            # Scale-up rate limit per sync: double, or +4, whichever allows more (Kubernetes' default).
            return min(raw, max(2 * current, current + K8S_DEFAULT_UP_PODS))
        return min(current, held)


class KedaPolicy(_HpaPolicy):
    def recommend(self, obs: Observation, current: int) -> int:
        total = obs.extra["in_system"]
        if abs(total / (self.p.target_per_replica * current) - 1) <= K8S_DEFAULT_TOLERANCE:
            return current
        return math.ceil(total / self.p.target_per_replica)


class HpaCpuPolicy(_HpaPolicy):
    def recommend(self, obs: Observation, current: int) -> int:
        used = obs.extra["utilization"]              # per ready replica, averaged over the metrics window
        if not used:
            return current
        target = self.p.target_utilization_pct / 100
        ratio = sum(used.values()) / len(used) / target
        if abs(ratio - 1) <= K8S_DEFAULT_TOLERANCE:
            return current
        if ratio < 1:
            return math.ceil(ratio * len(used))
        # Scaling up, the HPA counts replicas that are still starting as using 0%: it does not
        # order more while the ones already ordered would bring the average under the target.
        ratio = sum(used.values()) / current / target
        return current if ratio <= 1 + K8S_DEFAULT_TOLERANCE else math.ceil(ratio * current)


class _ForecastPolicy(AutoscalingPolicy):
    """Our controller: replicas = ceil(peak load expected within the horizon / target per replica).

    Scale-up is immediate and unlimited (the forecast is the caution). Scale-down
    waits for a short window: a replica removed now takes a full startup to get back.
    """

    def __init__(self, p):
        self.period_s = p.control_period_s
        self.p = p
        self.window = _Window(p.scale_down_window_s)

    def forecast_peak(self, obs: Observation) -> float:
        raise NotImplementedError

    def desired_replicas(self, obs: Observation) -> int:
        # Never below what the load already in the system needs: a wrong forecast must not
        # make the controller worse than a reactive one.
        peak = max(self.forecast_peak(obs), obs.extra["in_system"])
        return self.window.highest(obs.now_s, max(math.ceil(peak / self.p.target_per_replica), 1))


class PredictivePolicy(_ForecastPolicy):
    def __init__(self, cfg: Config, p):
        from pas.forecast import Forecaster   # loads scikit-learn only when this policy is used

        super().__init__(p)
        self.forecaster = Forecaster.load(cfg, p.variant, p.quantile)

    def forecast_peak(self, obs: Observation) -> float:
        return self.forecaster.observe_and_predict(obs)


class EwmaUcbPolicy(_ForecastPolicy):
    """Forecast = smoothed level + trend x horizon + k x smoothed deviation (an upper confidence
    bound), all exponentially weighted moving averages of the requests in the system."""

    def __init__(self, cfg: Config, p):
        super().__init__(p)
        self.steps_ahead = cfg.forecast.horizon_s / cfg.cluster.scrape_interval_s
        self.level = self.trend = self.deviation = 0.0
        self.last_scrape = None

    def forecast_peak(self, obs: Observation) -> float:
        if obs.extra["scrape_s"] != self.last_scrape:      # one update per new metric sample
            self.last_scrape = obs.extra["scrape_s"]
            a, x = self.p.alpha, obs.extra["in_system"]
            previous = self.level
            self.deviation = (1 - a) * self.deviation + a * abs(x - previous)
            self.level = (1 - a) * previous + a * x
            self.trend = (1 - a) * self.trend + a * (self.level - previous)
        return self.level + max(self.trend, 0.0) * self.steps_ahead + self.p.k * self.deviation


class OraclePolicy(_ForecastPolicy):
    def forecast_peak(self, obs: Observation) -> float:
        if "future_peak" not in obs.extra:
            raise PasError("autoscaler.policy=oracle needs the future: it exists only in the simulator")
        return obs.extra["future_peak"]


def build_policy(cfg: Config) -> AutoscalingPolicy:
    """The policy object for `autoscaler.policy`, with its settings from the config."""
    name, p = cfg.autoscaler.policy, params(cfg, "autoscaler")
    if name == "static":
        return StaticPolicy(p.replicas)
    if name == "keda":
        return KedaPolicy(cfg, p)
    if name == "hpa_cpu":
        return HpaCpuPolicy(cfg, p)
    if name == "predictive":
        return PredictivePolicy(cfg, p)
    if name == "ewma_ucb":
        return EwmaUcbPolicy(cfg, p)
    if name == "oracle":
        return OraclePolicy(p)
    raise PasError(f"autoscaler.policy={name!r} has no policy object")
