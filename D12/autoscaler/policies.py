"""The autoscaling policies. Each one answers a single question: how many replicas now?

  static      a fixed number.
  keda        Kubernetes' autoscaler (HPA) fed with the number of requests in the system,
              which is what KEDA does. REACTIVE: it sizes the fleet for the load right now.
  hpa_cpu     Kubernetes' autoscaler on CPU utilization. Reactive, on a signal that saturates.
  predictive  OURS. It sizes the fleet for the load FORECAST one startup time ahead, and
              never for less than the load that is already there.
  ewma_ucb    our controller with a simple forecaster that needs no training.
  oracle      our controller with the true future (possible only in the simulator). It shows
              the best any forecaster could do.

A policy sees only an `Observation` and returns a number. It never talks to Kubernetes or
to the simulator itself. That is why the very same policy object runs in both: the
simulator (simulator.py) and the real cluster (cluster.py) each build Observations and
apply the answers.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

from autoscaler.settings import policy_settings

# Kubernetes' HPA, as documented: it ignores a metric within 10% of its target, and may at
# most double the replicas (or add 4, whichever is more) per decision.
HPA_TOLERANCE = 0.1
HPA_MAX_ADDED = 4


@dataclass
class Observation:
    """Everything a policy may look at."""

    now_s: float
    scrape_s: float                 # when the load metrics below were read (they are a few seconds old)
    replicas: int                   # replicas that exist and are not being removed (starting + serving)
    in_system: int                  # requests running or queued, on all replicas together
    counters: dict                  # totals so far: requests, prompt_tokens, completed, generation_tokens
    utilization: list = field(default_factory=list)   # CPU utilization of each serving replica (0..1)
    future_peak: float | None = None                  # the true peak load ahead: the simulator's oracle only


class RecentHighest:
    """Remembers recent recommendations and returns the highest of the last `window_s` seconds.
    Scaling down on that (a "stabilization window") means a replica is removed only when
    nothing in that time needed it."""

    def __init__(self, window_s: float):
        self.window_s = window_s
        self.recent: deque = deque()            # (time, recommendation)

    def highest(self, now: float, recommendation: int) -> int:
        self.recent.append((now, recommendation))
        while self.recent[0][0] < now - self.window_s:
            self.recent.popleft()
        return max(r for _, r in self.recent)


class StaticPolicy:
    period_s = 15.0                             # how often the policy is asked

    def __init__(self, replicas: int):
        self.replicas = replicas

    def desired_replicas(self, obs: Observation) -> int:
        return self.replicas


class HpaPolicy:
    """Kubernetes' Horizontal Pod Autoscaler. The two subclasses differ only in the metric."""

    def __init__(self, cfg, p):
        self.period_s = cfg.metrics.hpa_sync_s
        self.p = p
        self.window = RecentHighest(p.scale_down_window_s)

    def recommend(self, obs: Observation) -> int:
        raise NotImplementedError

    def desired_replicas(self, obs: Observation) -> int:
        wanted = max(self.recommend(obs), 1)
        held = self.window.highest(obs.now_s, wanted)       # every recommendation is remembered
        if wanted > obs.replicas:
            return min(wanted, max(2 * obs.replicas, obs.replicas + HPA_MAX_ADDED))   # the scale-up limit
        return min(obs.replicas, held)                      # scale down only to the window's highest


class KedaPolicy(HpaPolicy):
    """desired = ceil(requests in the system / target per replica)."""

    def recommend(self, obs: Observation) -> int:
        if abs(obs.in_system / (self.p.target_per_replica * obs.replicas) - 1) <= HPA_TOLERANCE:
            return obs.replicas
        return math.ceil(obs.in_system / self.p.target_per_replica)


class HpaCpuPolicy(HpaPolicy):
    """desired = ceil(replicas x average utilization / target utilization)."""

    def recommend(self, obs: Observation) -> int:
        used = obs.utilization
        if not used:
            return obs.replicas                             # no data yet: change nothing
        target = self.p.target_utilization_pct / 100
        ratio = sum(used) / len(used) / target
        if abs(ratio - 1) <= HPA_TOLERANCE:
            return obs.replicas
        if ratio < 1:
            return math.ceil(ratio * len(used))
        # Scaling up, the HPA counts replicas that are still starting as using 0%: it orders no
        # more while the ones already ordered would bring the average under the target.
        ratio = sum(used) / obs.replicas / target
        return obs.replicas if ratio <= 1 + HPA_TOLERANCE else math.ceil(ratio * obs.replicas)


class ForecastPolicy:
    """OUR CONTROLLER.

        replicas = ceil( max(forecast peak, load now) / target per replica )

    - The load now is a floor: a wrong forecast can cost replicas, but can never leave the
      fleet smaller than a reactive autoscaler would make it.
    - Scale-up happens at once. Scale-down waits for a short window (60 s): a replica
      removed now needs a full startup to come back.
    """

    def __init__(self, p):
        self.period_s = p.control_period_s
        self.p = p
        self.window = RecentHighest(p.scale_down_window_s)

    def forecast_peak(self, obs: Observation) -> float:
        raise NotImplementedError

    def desired_replicas(self, obs: Observation) -> int:
        peak = max(self.forecast_peak(obs), obs.in_system)
        wanted = max(math.ceil(peak / self.p.target_per_replica), 1)
        return self.window.highest(obs.now_s, wanted)


class PredictivePolicy(ForecastPolicy):
    """The forecast comes from the trained model (forecaster.py)."""

    def __init__(self, cfg, p):
        from autoscaler.forecaster import Forecaster    # imported here: only this policy needs scikit-learn

        super().__init__(p)
        self.forecaster = Forecaster.load(cfg, p.features, p.quantile)

    def forecast_peak(self, obs: Observation) -> float:
        return self.forecaster.predict(obs)


class EwmaUcbPolicy(ForecastPolicy):
    """A forecaster without training: smoothed load + its recent trend carried forward + k times
    its recent spread. (EWMA = exponentially weighted moving average; UCB = upper confidence bound.)"""

    def __init__(self, cfg, p):
        super().__init__(p)
        self.steps_ahead = cfg.forecast.horizon_s / cfg.metrics.scrape_interval_s
        self.level = self.trend = self.spread = 0.0
        self.last_scrape = None

    def forecast_peak(self, obs: Observation) -> float:
        if obs.scrape_s != self.last_scrape:                # update once per new metric sample
            self.last_scrape = obs.scrape_s
            a, x, previous = self.p.alpha, obs.in_system, self.level
            self.spread = (1 - a) * self.spread + a * abs(x - previous)
            self.level = (1 - a) * previous + a * x
            self.trend = (1 - a) * self.trend + a * (self.level - previous)
        return self.level + max(self.trend, 0.0) * self.steps_ahead + self.p.k * self.spread


class RecentMaxPolicy(ForecastPolicy):
    """A forecaster without training, the fairest simple rival: the highest load of the last
    `window_s` seconds plus a fixed margin. Same controller as ours; only the forecast differs."""

    def __init__(self, cfg, p):
        super().__init__(p)
        self.seen: list[tuple[float, int]] = []             # (scrape time, requests in the system)
        self.last_scrape = None

    def forecast_peak(self, obs: Observation) -> float:
        if obs.scrape_s != self.last_scrape:
            self.last_scrape = obs.scrape_s
            self.seen.append((obs.scrape_s, obs.in_system))
            self.seen = [(t, x) for t, x in self.seen if t > obs.scrape_s - self.p.window_s]
        return max(x for _, x in self.seen) + self.p.margin


class OraclePolicy(ForecastPolicy):
    def forecast_peak(self, obs: Observation) -> float:
        if obs.future_peak is None:
            raise SystemExit("the oracle policy needs the future: it exists only in the simulator")
        return obs.future_peak


def build_policy(cfg):
    """The policy named in `policy.name`, with its settings from config.yaml."""
    name, p = cfg.policy.name, policy_settings(cfg)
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
    if name == "recent_max":
        return RecentMaxPolicy(cfg, p)
    if name == "oracle":
        return OraclePolicy(p)
    raise SystemExit(f"unknown policy {name!r}")
