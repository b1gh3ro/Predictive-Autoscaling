"""Discrete-event simulator: replay a trace against simulated replicas under an autoscaling policy.

Why a simulator: the laptop cannot show what autoscaling saves, because its
replicas share one CPU (NOTES.md, Stage 4). Here every replica has its own
capacity, as a GPU replica does, and takes `startup_s` to start. The policies
are the same objects that drive the real cluster (src/pas/policies.py): they
see only an `Observation` and return a replica count. EVERYTHING THIS MODULE
PRODUCES IS SIMULATED and is labelled so wherever it is reported.

"Discrete-event" means time jumps from one event to the next (a request
arrives, a request produces its first token or finishes, a replica becomes
ready, metrics are scraped, the policy decides) instead of advancing in small
steps: days of traffic simulate in seconds.

One replica (the model is `sim.replica_models` in configs/base.yaml):
  - up to `slots` requests run at once; the rest wait in the replica's queue;
  - a request alone needs prefill (base + per-token x prompt tokens) until its
    first token, then tpot per further token;
  - with b requests running, each progresses 1/slowdown(b) as fast. So the
    replica keeps one "virtual clock" V that advances at 1/slowdown(b) per
    second: a request admitted at V0 gets its first token when V reaches
    V0 + prefill and finishes at V0 + total work. Changing b only changes how
    fast V runs, never the milestones themselves.

What the policy can see is what a real controller could see: which replicas
exist and their phase (as from the Kubernetes API), and load metrics as of the
last scrape (up to one scrape interval old), never the simulator's own queues.

Requests go to the ready replica with the fewest requests in its system, as an
LLM gateway routes. A plain Kubernetes Service picks a pod per connection and
is less even (measured: NOTES.md, Stage 2); the same router serves every
policy here, so it does not favour one.
"""

from __future__ import annotations

import heapq
import math
import random
from collections import deque
from dataclasses import dataclass

import numpy as np

from pas.config import Config
from pas.interfaces import AutoscalingPolicy, Observation, ReplicaPhase, ReplicaState
from pas.slo import SloModel
from pas.stats import summarize
from pas.trace import Workload
from pas.util import PasError

# Event kinds, in the order they are handled when several fall on the same instant.
_READY, _REPLICA, _SCRAPE, _POLICY = range(4)
_FIRST_TOKEN, _DONE = 0, 1


class _Replica:
    """One simulated replica: its queue, its running requests and what it has cost."""

    __slots__ = ("id", "created", "ready_at", "drain_at", "deleted_at", "phase", "v", "last", "running",
                 "milestones", "waiting", "version", "util_integral")

    def __init__(self, rid: int, created: float):
        self.id, self.created = rid, created
        self.ready_at = self.drain_at = self.deleted_at = None
        self.phase = ReplicaPhase.STARTING
        self.v = 0.0                  # the virtual clock (module docstring)
        self.last = created           # real time up to which v and util_integral are computed
        self.running = 0
        self.milestones: list = []    # heap of (virtual time, request index, _FIRST_TOKEN | _DONE)
        self.waiting: deque = deque()
        self.version = 0              # bumped on every reschedule: older scheduled events are stale
        self.util_integral = 0.0      # integral of utilization over time (for the CPU HPA's signal)


@dataclass
class SimResult:
    ttft_s: np.ndarray                # per request, in trace order
    tpot_s: np.ndarray                # NaN for one-token outputs
    slo_ok: np.ndarray
    timeline: dict[str, np.ndarray]   # one sample per scrape: t, starting, ready, draining, in_system, desired
    summary: dict


def demand_series(workload: Workload, model) -> np.ndarray:
    """Requests that WOULD be in the system each second if every request were served at once, alone.

    This "ideal concurrency" depends only on the traffic and the replica's
    unloaded speed, not on any autoscaler, which makes it the ground truth
    the forecaster is trained on and the oracle looks ahead in. Element k is
    the average over second k (a request present for 0.3 s of it adds 0.3).
    """
    n = int(math.ceil(workload.duration_s)) + 1
    start = workload.t
    end = np.minimum(start + service_s(workload, model), n - 1e-9)
    bs, be = start.astype(int), end.astype(int)
    same = bs == be
    out = np.zeros(n + 1)
    np.add.at(out, bs[same], (end - start)[same])
    np.add.at(out, bs[~same], (bs + 1 - start)[~same])      # the part of its first second
    np.add.at(out, be[~same], (end - be)[~same])            # the part of its last second
    full = np.zeros(n + 2)                                  # the whole seconds in between
    np.add.at(full, bs[~same] + 1, 1)
    np.add.at(full, be[~same], -1)
    return (out + np.cumsum(full)[: n + 1])[:n]


def prefill_s(workload: Workload, model) -> np.ndarray:
    return model.prefill_base_s + model.prefill_s_per_token * workload.input_tokens


def service_s(workload: Workload, model) -> np.ndarray:
    """Seconds each request takes alone on an idle replica: prefill, then one tpot per further token."""
    return prefill_s(workload, model) + model.tpot_s * (workload.output_tokens - 1)


def sim_slo(cfg: Config) -> SloModel:
    """The SLO for simulated requests: in scaled mode, relative to the replica model's own idle TTFT."""
    m = cfg.sim.replica
    return SloModel(cfg, [(n, m.prefill_base_s + m.prefill_s_per_token * n) for n in (0, 1000)])


class Simulation:
    def __init__(self, cfg: Config, policy: AutoscalingPolicy, workload: Workload, initial_replicas: int | None = None):
        if cfg.cluster.min_replicas < 1:
            raise PasError("the simulator needs cluster.min_replicas >= 1 (no scale to zero)")
        self.cfg, self.policy, self.w = cfg, policy, workload
        self.m = cfg.sim.replica
        self.scrape_s = cfg.cluster.scrape_interval_s
        self.rng = random.Random(cfg.experiment.seed)
        self.slow = [1.0] + [self.m.slowdown(b) for b in range(1, self.m.slots + 1)]
        self.util = [0.0] + [self.m.utilization(b) for b in range(1, self.m.slots + 1)]
        self.prefill = prefill_s(workload, self.m)
        self.total = service_s(workload, self.m)
        self.demand = demand_series(workload, self.m)      # for the oracle policy only
        n = len(workload)
        self.first_token_at = np.full(n, np.nan)
        self.done_at = np.full(n, np.nan)
        self.events: list = []        # heap of (time, kind, sequence number, payload)
        self.seq = 0
        self.replicas: list[_Replica] = []
        self.ready: list[_Replica] = []
        self.target = initial_replicas or cfg.cluster.min_replicas
        for _ in range(self.target):  # the initial replicas are already serving at t = 0
            r = self._create(0.0)
            r.ready_at, r.phase = 0.0, ReplicaPhase.READY
            self.ready.append(r)
        self.counters = {"requests": 0, "prompt_tokens": 0, "completed": 0, "generation_tokens": 0}
        self.scrapes: deque = deque(maxlen=int(cfg.sim.utilization_window_s // self.scrape_s) + 1)
        self.timeline: list[tuple] = []

    # ------------------------------------------------------------ events and replicas

    def _push(self, t: float, kind: int, payload=None) -> None:
        self.seq += 1
        heapq.heappush(self.events, (t, kind, self.seq, payload))

    def _create(self, now: float) -> _Replica:
        r = _Replica(len(self.replicas), now)
        self.replicas.append(r)
        return r

    def _advance(self, r: _Replica, now: float) -> None:
        """Bring the replica's virtual clock and utilization up to `now` (call before changing `running`)."""
        dt = now - r.last
        if dt > 0:
            if r.running:
                r.v += dt / self.slow[r.running]
                r.util_integral += dt * self.util[r.running]
            r.last = now

    def _schedule(self, r: _Replica, now: float) -> None:
        """(Re)schedule the replica's next milestone in real time, given how many requests run now."""
        r.version += 1
        if r.milestones:
            self._push(now + max(r.milestones[0][0] - r.v, 0.0) * self.slow[r.running], _REPLICA, (r, r.version))

    def _admit(self, r: _Replica, i: int) -> None:
        r.running += 1
        heapq.heappush(r.milestones, (r.v + self.prefill[i], i, _FIRST_TOKEN))
        heapq.heappush(r.milestones, (r.v + self.total[i], i, _DONE))

    def _arrive(self, i: int, now: float) -> None:
        # Router: the ready replica with the fewest requests in its system (a draining one gets none).
        r = min(self.ready, key=lambda x: x.running + len(x.waiting))
        self.counters["requests"] += 1
        self.counters["prompt_tokens"] += int(self.w.input_tokens[i])
        if r.running < self.m.slots:
            self._advance(r, now)
            self._admit(r, i)
            self._schedule(r, now)
        else:
            r.waiting.append(i)

    def _replica_event(self, r: _Replica, now: float) -> None:
        self._advance(r, now)
        while r.milestones and r.milestones[0][0] <= r.v + 1e-9:
            _, i, kind = heapq.heappop(r.milestones)
            if kind == _FIRST_TOKEN:
                self.first_token_at[i] = now
                continue
            self.done_at[i] = now
            self.counters["completed"] += 1
            self.counters["generation_tokens"] += int(self.w.output_tokens[i])
            r.running -= 1
            if r.waiting:
                self._admit(r, r.waiting.popleft())
        if r.phase is ReplicaPhase.DRAINING and not r.running:
            r.deleted_at = now          # drained: the replica stops costing here
        self._schedule(r, now)

    def _scale_to(self, n: int, now: float) -> None:
        """Apply a decision: start replicas, or remove some (Kubernetes' order: not yet ready ones
        first, then the most recently ready). A removed replica finishes its requests first (drain)."""
        self.target = n
        active = [r for r in self.replicas if r.phase in (ReplicaPhase.STARTING, ReplicaPhase.READY)]
        for _ in range(n - len(active)):
            r = self._create(now)
            jitter = self.rng.uniform(-self.m.startup_jitter_s, self.m.startup_jitter_s)
            self._push(now + max(self.m.startup_s + jitter, 0.0), _READY, r)
        if len(active) > n:
            victims = sorted(active, key=lambda r: (r.phase is ReplicaPhase.READY, -(r.ready_at or r.created)))
            for r in victims[: len(active) - n]:
                r.drain_at = now
                if r.phase is ReplicaPhase.READY:
                    self.ready.remove(r)
                if r.phase is ReplicaPhase.STARTING or not r.running:
                    r.deleted_at = now
                r.phase = ReplicaPhase.DRAINING

    # ------------------------------------------------------------ what the policy sees

    def _scrape(self, now: float) -> None:
        live = [r for r in self.replicas if r.deleted_at is None]
        for r in live:
            self._advance(r, now)
        per_replica = {r.id: (r.running, len(r.waiting), r.util_integral) for r in live}
        in_system = sum(run + wait for run, wait, _ in per_replica.values())
        self.scrapes.append((now, dict(self.counters), per_replica, in_system))
        count = lambda phase: sum(r.phase is phase for r in live)   # noqa: E731
        self.timeline.append((now, count(ReplicaPhase.STARTING), count(ReplicaPhase.READY),
                              count(ReplicaPhase.DRAINING), in_system, self.target))

    def _observe(self, now: float) -> Observation:
        t, counters, per_replica, in_system = self.scrapes[-1]
        t0, counters0, per_replica0, _ = self.scrapes[0]
        span = max(t - t0, 1e-9)
        states, utilization = [], {}
        for r in self.replicas:
            if r.deleted_at is not None:
                continue
            running, waiting, integral = per_replica.get(r.id, (0, 0, 0.0))
            states.append(ReplicaState(str(r.id), r.phase, r.created, r.ready_at, running, waiting))
            # Only replicas ready for the whole window: one that was still starting during part
            # of it would be averaged with that idle time (Kubernetes also leaves new pods out).
            if r.phase is ReplicaPhase.READY and r.ready_at <= t0:
                utilization[str(r.id)] = (integral - per_replica0[r.id][2]) / span
        rate = lambda key: (counters[key] - counters0[key]) / span   # noqa: E731
        horizon = self.cfg.forecast.horizon_s
        return Observation(
            now_s=now, replicas=tuple(states), arrival_rate=rate("requests"),
            prompt_token_rate=rate("prompt_tokens"), gen_token_rate=rate("generation_tokens"),
            extra={"scrape_s": t, "in_system": in_system, "counters": counters, "utilization": utilization,
                   # ORACLE ONLY: the true peak demand of the coming horizon. No real controller has it.
                   "future_peak": float(self.demand[int(now): int(now) + horizon].max(initial=0.0))})

    # ------------------------------------------------------------ the run

    def run(self) -> SimResult:
        w, end = self.w, self.w.duration_s
        self._push(0.0, _SCRAPE)
        # The controller is not synchronized with the scrapes: it first decides at a random moment.
        self._push(self.rng.uniform(0, self.policy.period_s), _POLICY)
        i, n = 0, len(w)
        lo, hi = self.cfg.cluster.min_replicas, self.cfg.sim.max_replicas
        while True:
            t_arrival = w.t[i] if i < n else math.inf
            if not self.events and i >= n:
                break
            if not self.events or t_arrival <= self.events[0][0]:
                self._arrive(i, float(t_arrival))
                i += 1
                continue
            now, kind, _, payload = heapq.heappop(self.events)
            if kind == _REPLICA:
                r, version = payload
                if version == r.version:
                    self._replica_event(r, now)
            elif kind == _READY:
                if payload.phase is ReplicaPhase.STARTING:     # not removed while starting
                    payload.phase, payload.ready_at, payload.last = ReplicaPhase.READY, now, now
                    self.ready.append(payload)
            elif now <= end:                                   # scrapes and decisions stop with the trace
                if kind == _SCRAPE:
                    self._scrape(now)
                    self._push(now + self.scrape_s, _SCRAPE)
                else:
                    desired = min(max(self.policy.desired_replicas(self._observe(now)), lo), hi)
                    if desired != self.target:
                        self._scale_to(desired, now)
                    self._push(now + self.policy.period_s, _POLICY)
        return self._result()

    def _result(self) -> SimResult:
        w, end = self.w, self.w.duration_s
        ttft = self.first_token_at - w.t
        decode = self.done_at - self.first_token_at
        with np.errstate(divide="ignore", invalid="ignore"):
            tpot = np.where(w.output_tokens > 1, decode / (w.output_tokens - 1), np.nan)
        slo = sim_slo(self.cfg)
        limit = (slo.ttft_scale * (slo.idle_a + slo.idle_b * w.input_tokens) if slo.mode == "scaled"
                 else np.full(len(w), slo.fixed_ttft_s))
        ttft_ok = ttft <= limit
        tpot_ok = np.isnan(tpot) | (tpot <= slo.tpot_limit_s)
        ok = ttft_ok & tpot_ok
        # Cost: every second a replica exists (starting, serving or draining), up to the end of the trace.
        clip = lambda a, b: max(min(b, end) - min(a, end), 0.0)   # noqa: E731
        cost = {"starting": 0.0, "ready": 0.0, "draining": 0.0}
        for r in self.replicas:
            gone = r.deleted_at if r.deleted_at is not None else math.inf
            drain = r.drain_at if r.drain_at is not None else math.inf
            ready = r.ready_at if r.ready_at is not None else math.inf
            cost["starting"] += clip(r.created, min(ready, drain))
            cost["ready"] += clip(ready, drain)
            cost["draining"] += clip(drain, gone)
        replica_s = sum(cost.values())
        n = max(len(w), 1)
        summary = {
            "simulated": True,
            "requests": len(w), "duration_s": end,
            "slo_attainment": float(ok.sum() / n), "ttft_attainment": float(ttft_ok.sum() / n),
            "tpot_attainment": float(tpot_ok.sum() / n),
            "ttft_s": summarize(ttft.tolist()), "tpot_s": summarize(tpot[~np.isnan(tpot)].tolist()),
            "replica_seconds": replica_s, "replica_hours": replica_s / 3600,
            "replica_seconds_by_phase": cost, "mean_replicas": replica_s / end,
            "peak_replicas": max((s[1] + s[2] + s[3] for s in self.timeline), default=0),
            "replicas_started": len(self.replicas),
            # Work an ideal system would need: mean ideal concurrency (demand), for the utilization figure.
            "mean_demand": float(self.demand.mean()),
        }
        names = ("t", "starting", "ready", "draining", "in_system", "desired")
        timeline = {k: np.array([s[j] for s in self.timeline]) for j, k in enumerate(names)}
        return SimResult(ttft, tpot, ok, timeline, summary)
