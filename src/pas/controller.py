"""Our autoscaling controller on the real cluster: the policy objects of policies.py, driving Kubernetes.

The simulator and this module are the two "environments" of interfaces.py:
both build an Observation, ask the policy for a replica count and apply it.
Here applying means `kubectl scale` on the model-server Deployment, the same
number Kubernetes' own HPA would set. Only one of them may run at a time
(replay.py removes every HPA before starting this controller).

Where the load figures come from. The forecaster needs four counters:
requests arrived, their prompt tokens, requests completed, their output
tokens. A production deployment reads them from its API gateway or from the
model server (vLLM exports all four). llama.cpp exports no request counter,
so here the load generator, standing where a gateway would, counts them
(GatewayCounters), and the controller reads them once per control period,
exactly as it would read a scrape. Requests in the system = arrived - completed.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from pas.config import Config
from pas.deploy.ops import scale
from pas.interfaces import AutoscalingPolicy, Observation, ReplicaPhase, ReplicaState
from pas.util import PasError


class GatewayCounters:
    """The four request counters, updated by the load generator's thread and read by the controller's."""

    def __init__(self):
        self._lock = threading.Lock()
        self._c = {"requests": 0, "prompt_tokens": 0, "completed": 0, "generation_tokens": 0}

    def arrived(self, prompt_tokens: int) -> None:
        with self._lock:
            self._c["requests"] += 1
            self._c["prompt_tokens"] += prompt_tokens

    def finished(self, generation_tokens: int) -> None:
        """Called when a request ends, successfully or not: either way it has left the system."""
        with self._lock:
            self._c["completed"] += 1
            self._c["generation_tokens"] += generation_tokens

    def read(self) -> dict[str, int]:
        with self._lock:
            return dict(self._c)


def observation(now_s: float, counters: dict[str, int], pods: dict[str, dict]) -> Observation:
    """What the policy sees: the counters, and each pod as starting, ready or draining
    (`pods` as in a profiling.reaction snapshot: name -> {"ready", "deleting"})."""
    phase = lambda p: (ReplicaPhase.DRAINING if p["deleting"] else   # noqa: E731
                       ReplicaPhase.READY if p["ready"] else ReplicaPhase.STARTING)
    replicas = tuple(ReplicaState(name, phase(p), created_s=0.0) for name, p in sorted(pods.items()))
    return Observation(now_s, replicas, extra={
        "scrape_s": now_s, "counters": counters, "in_system": counters["requests"] - counters["completed"]})


class Controller:
    """Every `policy.period_s`: observe, ask the policy, and scale the Deployment if the answer changed."""

    def __init__(self, cfg: Config, policy: AutoscalingPolicy, counters: GatewayCounters,
                 pods: Callable[[], dict[str, dict]], on_decision: Callable[[dict], None] | None = None):
        # Here every decision reads the counters afresh, so one control period is one metric
        # sample. The forecasters count history in samples one scrape interval apart.
        if policy.period_s != cfg.cluster.scrape_interval_s:
            raise PasError(f"on the cluster the control period ({policy.period_s:g} s) must equal "
                           f"cluster.scrape_interval_s ({cfg.cluster.scrape_interval_s} s)")
        self.cfg, self.policy, self.counters, self.pods, self.on_decision = cfg, policy, counters, pods, on_decision
        self.current = cfg.cluster.min_replicas      # the replica count last set (the run starts at the minimum)
        self.error: Exception | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def step(self, now_s: float) -> dict:
        """One decision (also what the tests call): returns what was seen and decided."""
        obs = observation(now_s, self.counters.read(), self.pods())
        c = self.cfg.cluster
        desired = min(max(self.policy.desired_replicas(obs), c.min_replicas), c.max_replicas)
        if desired != self.current:
            scale(self.cfg, desired)
            self.current = desired
        return {"t": now_s, "in_system": obs.extra["in_system"], "desired": desired, **obs.extra["counters"]}

    def _loop(self) -> None:
        t0 = time.monotonic()
        try:
            while not self._stop.is_set():
                tick = time.monotonic()
                decision = self.step(tick - t0)
                if self.on_decision:
                    self.on_decision(decision)
                self._stop.wait(max(0.0, self.policy.period_s - (time.monotonic() - tick)))
        except Exception as e:   # kept for stop(): an error in a background thread is otherwise silent
            self.error = e

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Stop deciding. Raises the error that ended the loop early, if one did."""
        self._stop.set()
        self._thread.join()
        if self.error:
            raise self.error
