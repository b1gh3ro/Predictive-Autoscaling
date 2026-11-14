"""The simulator: replay days of traffic against simulated replicas under an autoscaling policy.

Why simulate. Our laptop cannot show what autoscaling saves: its replicas share one CPU, so
four of them deliver far less than four times one. Here every replica has its own capacity
and takes `startup_s` to start, as a GPU replica would. EVERY RESULT OF THIS MODULE IS
SIMULATED.

How it works ("discrete-event"). Time does not advance in small steps. It jumps from one
event to the next: a request arrives, a request gets its first token or finishes, a replica
becomes ready, metrics are read ("scraped"), the policy decides. Two weeks of traffic take
seconds to simulate.

One replica:
  - up to `slots` requests run at once; the rest wait in that replica's queue;
  - a request running ALONE needs `prefill` seconds until its first token (base + per-token
    x prompt tokens), then `tpot_s` per further token;
  - with b requests running, each one progresses 1 / slowdown(b) as fast.
  That last rule is implemented with one "virtual clock" V per replica, which advances
  1 / slowdown(b) seconds per real second. A request admitted when the clock shows V0 gets
  its first token when the clock reaches V0 + prefill, and finishes at V0 + total work.
  When b changes, only the speed of the clock changes; the milestones stay where they are.

What the policy is allowed to see is what a real controller could see: how many replicas
exist (Kubernetes knows that at once) and load metrics as of the last scrape, up to 5 s old.

Requests go to the ready replica with the fewest requests in it, as an LLM gateway routes.
Removed replicas finish their requests first ("drain") and cost money until they are done.
"""

from __future__ import annotations

import heapq
import math
import random
from collections import deque
from dataclasses import dataclass

import numpy as np

from autoscaler.policies import Observation
from autoscaler.trace import Workload

# Event kinds. When several events fall on the same instant they are handled in this order.
READY, REPLICA, SCRAPE, DECIDE = range(4)
FIRST_TOKEN, DONE = 0, 1
STARTING, SERVING, DRAINING = "starting", "serving", "draining"


def slowdown(replica_cfg, running: int) -> float:
    """How much slower each request runs when `running` requests share the replica."""
    return 1 + replica_cfg.batch_slowdown * (running - 1) if running > 1 else 1.0


def utilization(replica_cfg, running: int) -> float:
    """CPU utilization with `running` requests: high with the first one, then it saturates.
    This is why CPU is a poor scaling signal: 62% with one request, 98% with four."""
    return 1 - (1 - replica_cfg.utilization_one_request) ** running


def prefill_s(workload: Workload, replica_cfg) -> np.ndarray:
    """Seconds until the first token, for each request, on an idle replica."""
    return replica_cfg.prefill_base_s + replica_cfg.prefill_s_per_token * workload.input_tokens


def service_s(workload: Workload, replica_cfg) -> np.ndarray:
    """Seconds each request takes from start to finish, alone on an idle replica."""
    return prefill_s(workload, replica_cfg) + replica_cfg.tpot_s * (workload.output_tokens - 1)


def demand(workload: Workload, replica_cfg) -> np.ndarray:
    """The "ideal load": how many requests WOULD be in the system during each second if every
    request were served immediately, alone.

    It depends only on the traffic and on how fast a replica is, not on any autoscaler. That
    makes it the right thing to forecast (forecaster.py trains on it) and what the oracle
    policy looks ahead in. Element k is the average over second k: a request that is present
    for 0.3 s of that second adds 0.3.
    """
    n = int(math.ceil(workload.duration_s)) + 1
    start = workload.t
    end = np.minimum(start + service_s(workload, replica_cfg), n - 1e-9)
    first_second, last_second = start.astype(int), end.astype(int)
    short = first_second == last_second                      # starts and ends within one second
    partial = np.zeros(n + 1)
    np.add.at(partial, first_second[short], (end - start)[short])
    np.add.at(partial, first_second[~short], (first_second + 1 - start)[~short])   # rest of its first second
    np.add.at(partial, last_second[~short], (end - last_second)[~short])           # start of its last second
    steps = np.zeros(n + 2)                                  # the whole seconds in between: +1 ... -1
    np.add.at(steps, first_second[~short] + 1, 1)
    np.add.at(steps, last_second[~short], -1)
    return (partial + np.cumsum(steps)[: n + 1])[:n]


class Replica:
    """One simulated replica: its queue, its running requests, and when it existed (= what it cost)."""

    def __init__(self, number: int, created: float):
        self.number = number
        self.created = created          # cost starts here
        self.ready_at = None            # when it could first serve
        self.drain_at = None            # when it was told to go
        self.deleted_at = None          # when it was gone (cost ends here)
        self.phase = STARTING
        self.clock = 0.0                # the virtual clock V (see the module docstring)
        self.updated = created          # real time up to which `clock` and `busy` are computed
        self.running = 0                # requests running now
        self.milestones: list = []      # heap of (virtual time, request, FIRST_TOKEN or DONE)
        self.waiting: deque = deque()   # requests queued on this replica
        self.version = 0                # raised on every reschedule, so older scheduled events are ignored
        self.busy = 0.0                 # utilization added up over time (for the CPU HPA's signal)


@dataclass
class Result:
    ttft_s: np.ndarray                  # time to first token, per request
    tpot_s: np.ndarray                  # time per output token, per request (NaN for one-token outputs)
    slo_ok: np.ndarray                  # did the request meet both targets?
    timeline: dict[str, np.ndarray]     # one sample per scrape: t, starting, serving, draining, in_system, desired
    summary: dict


class Simulation:
    def __init__(self, cfg, policy, workload: Workload, initial_replicas: int | None = None):
        self.cfg, self.policy, self.w = cfg, policy, workload
        self.rc = cfg.replica
        self.rng = random.Random(cfg.seed)
        self.slow = [1.0] + [slowdown(self.rc, b) for b in range(1, self.rc.slots + 1)]
        self.util = [0.0] + [utilization(self.rc, b) for b in range(1, self.rc.slots + 1)]
        self.prefill = prefill_s(workload, self.rc)
        self.total = service_s(workload, self.rc)
        self.demand = demand(workload, self.rc)          # read by the oracle policy only
        self.first_token_at = np.full(len(workload), np.nan)
        self.done_at = np.full(len(workload), np.nan)
        self.events: list = []                           # heap of (time, kind, sequence number, payload)
        self.sequence = 0
        self.replicas: list[Replica] = []
        self.ready: list[Replica] = []
        self.target = initial_replicas or cfg.fleet.min_replicas
        for _ in range(self.target):                     # the first replicas are already serving at t = 0
            r = self._create(0.0)
            r.ready_at, r.phase = 0.0, SERVING
            self.ready.append(r)
        self.counters = {"requests": 0, "prompt_tokens": 0, "completed": 0, "generation_tokens": 0}
        keep = int(cfg.metrics.utilization_window_s // cfg.metrics.scrape_interval_s) + 1
        self.scrapes: deque = deque(maxlen=keep)         # the last few scrapes (rates need two)
        self.timeline: list[tuple] = []

    # ------------------------------------------------------------ replicas and requests

    def _push(self, t: float, kind: int, payload=None) -> None:
        self.sequence += 1
        heapq.heappush(self.events, (t, kind, self.sequence, payload))

    def _create(self, now: float) -> Replica:
        r = Replica(len(self.replicas), now)
        self.replicas.append(r)
        return r

    def _advance(self, r: Replica, now: float) -> None:
        """Bring the replica's virtual clock up to `now`. Call before changing `running`."""
        dt = now - r.updated
        if dt > 0:
            if r.running:
                r.clock += dt / self.slow[r.running]
                r.busy += dt * self.util[r.running]
            r.updated = now

    def _schedule(self, r: Replica, now: float) -> None:
        """Schedule the replica's next milestone in real time, at its current speed."""
        r.version += 1
        if r.milestones:
            wait = max(r.milestones[0][0] - r.clock, 0.0) * self.slow[r.running]
            self._push(now + wait, REPLICA, (r, r.version))

    def _admit(self, r: Replica, request: int) -> None:
        r.running += 1
        heapq.heappush(r.milestones, (r.clock + self.prefill[request], request, FIRST_TOKEN))
        heapq.heappush(r.milestones, (r.clock + self.total[request], request, DONE))

    def _arrive(self, request: int, now: float) -> None:
        r = min(self.ready, key=lambda x: x.running + len(x.waiting))   # the least loaded ready replica
        self.counters["requests"] += 1
        self.counters["prompt_tokens"] += int(self.w.input_tokens[request])
        if r.running < self.rc.slots:
            self._advance(r, now)
            self._admit(r, request)
            self._schedule(r, now)
        else:
            r.waiting.append(request)

    def _replica_event(self, r: Replica, now: float) -> None:
        """One or more requests on this replica reached a milestone."""
        self._advance(r, now)
        while r.milestones and r.milestones[0][0] <= r.clock + 1e-9:
            _, request, kind = heapq.heappop(r.milestones)
            if kind == FIRST_TOKEN:
                self.first_token_at[request] = now
                continue
            self.done_at[request] = now
            self.counters["completed"] += 1
            self.counters["generation_tokens"] += int(self.w.output_tokens[request])
            r.running -= 1
            if r.waiting:
                self._admit(r, r.waiting.popleft())
        if r.phase == DRAINING and not r.running:
            r.deleted_at = now                           # drained: it stops costing here
        self._schedule(r, now)

    def _scale_to(self, n: int, now: float) -> None:
        """Apply a decision. Scale up: order replicas, ready after the startup time. Scale down:
        remove replicas in Kubernetes' order (those still starting first, then the most
        recently ready); a removed replica finishes its requests before it is gone."""
        self.target = n
        active = [r for r in self.replicas if r.phase in (STARTING, SERVING)]
        for _ in range(n - len(active)):
            r = self._create(now)
            jitter = self.rng.uniform(-self.rc.startup_jitter_s, self.rc.startup_jitter_s)
            self._push(now + max(self.rc.startup_s + jitter, 0.0), READY, r)
        if len(active) > n:
            victims = sorted(active, key=lambda r: (r.phase == SERVING, -(r.ready_at or r.created)))
            for r in victims[: len(active) - n]:
                r.drain_at = now
                if r.phase == SERVING:
                    self.ready.remove(r)
                if r.phase == STARTING or not r.running:
                    r.deleted_at = now
                r.phase = DRAINING

    # ------------------------------------------------------------ what the policy sees

    def _scrape(self, now: float) -> None:
        """Record the load metrics, as a metrics system reading every server would."""
        alive = [r for r in self.replicas if r.deleted_at is None]
        for r in alive:
            self._advance(r, now)
        busy = {r.number: r.busy for r in alive}
        in_system = sum(r.running + len(r.waiting) for r in alive)
        self.scrapes.append((now, dict(self.counters), busy, in_system))
        count = lambda phase: sum(r.phase == phase for r in alive)   # noqa: E731
        self.timeline.append((now, count(STARTING), count(SERVING), count(DRAINING), in_system, self.target))

    def _observe(self, now: float) -> Observation:
        t, counters, busy, in_system = self.scrapes[-1]              # the newest scrape
        t0, _, busy0, _ = self.scrapes[0]                            # the oldest one kept (15 s earlier)
        span = max(t - t0, 1e-9)
        alive = [r for r in self.replicas if r.deleted_at is None]
        # CPU utilization per replica, averaged over the window; only replicas that were ready
        # for the whole window (one still starting would be averaged with its idle time).
        used = [(busy[r.number] - busy0[r.number]) / span
                for r in alive if r.phase == SERVING and r.ready_at <= t0 and r.number in busy]
        horizon = self.cfg.forecast.horizon_s
        return Observation(
            now_s=now, scrape_s=t,
            replicas=sum(r.phase in (STARTING, SERVING) for r in alive),
            in_system=in_system, counters=counters, utilization=used,
            # ORACLE ONLY: the true peak load of the coming minute. No real controller has it.
            future_peak=float(self.demand[int(now): int(now) + horizon].max(initial=0.0)))

    # ------------------------------------------------------------ the run

    def run(self) -> Result:
        w, end = self.w, self.w.duration_s
        self._push(0.0, SCRAPE)
        # The controller is not synchronized with the scrapes: its first decision comes at a random moment.
        self._push(self.rng.uniform(0, self.policy.period_s), DECIDE)
        i, n = 0, len(w)
        lowest, highest = self.cfg.fleet.min_replicas, self.cfg.fleet.max_replicas
        while True:
            next_arrival = w.t[i] if i < n else math.inf
            if not self.events and i >= n:
                break
            if not self.events or next_arrival <= self.events[0][0]:
                self._arrive(i, float(next_arrival))
                i += 1
                continue
            now, kind, _, payload = heapq.heappop(self.events)
            if kind == REPLICA:
                r, version = payload
                if version == r.version:                 # otherwise it was rescheduled since
                    self._replica_event(r, now)
            elif kind == READY:
                if payload.phase == STARTING:            # unless it was removed while starting
                    payload.phase, payload.ready_at, payload.updated = SERVING, now, now
                    self.ready.append(payload)
            elif now <= end:                             # scrapes and decisions stop when the trace ends
                if kind == SCRAPE:
                    self._scrape(now)
                    self._push(now + self.cfg.metrics.scrape_interval_s, SCRAPE)
                else:
                    desired = min(max(self.policy.desired_replicas(self._observe(now)), lowest), highest)
                    if desired != self.target:
                        self._scale_to(desired, now)
                    self._push(now + self.policy.period_s, DECIDE)
        return self._result()

    def _result(self) -> Result:
        w, end = self.w, self.w.duration_s
        ttft = self.first_token_at - w.t
        with np.errstate(divide="ignore", invalid="ignore"):
            tpot = np.where(w.output_tokens > 1, (self.done_at - self.first_token_at) / (w.output_tokens - 1), np.nan)
        ttft_ok = ttft <= ttft_limit_s(self.cfg, w.input_tokens)
        tpot_ok = np.isnan(tpot) | (tpot <= self.cfg.slo.tpot_ms / 1000)
        ok = ttft_ok & tpot_ok
        # Cost: every second a replica exists (starting, serving or draining), up to the end of the trace.
        within = lambda a, b: max(min(b, end) - min(a, end), 0.0)   # noqa: E731
        cost = {STARTING: 0.0, SERVING: 0.0, DRAINING: 0.0}
        for r in self.replicas:
            ready = r.ready_at if r.ready_at is not None else math.inf
            drain = r.drain_at if r.drain_at is not None else math.inf
            gone = r.deleted_at if r.deleted_at is not None else math.inf
            cost[STARTING] += within(r.created, min(ready, drain))
            cost[SERVING] += within(ready, drain)
            cost[DRAINING] += within(drain, gone)
        replica_s = float(sum(cost.values()))
        n = max(len(w), 1)
        percentiles = lambda values: {f"p{p}": float(np.percentile(values, p)) for p in (50, 95, 99)}   # noqa: E731
        summary = {
            "simulated": True,
            "requests": len(w), "duration_s": end,
            "slo_attainment": float(ok.sum() / n),
            "ttft_attainment": float(ttft_ok.sum() / n), "tpot_attainment": float(tpot_ok.sum() / n),
            "ttft_s": percentiles(ttft), "tpot_s": percentiles(tpot[~np.isnan(tpot)]),
            "replica_hours": replica_s / 3600,
            "replica_hours_by_phase": {k: float(v) / 3600 for k, v in cost.items()},
            "mean_replicas": replica_s / end,
            "peak_replicas": int(max((s[1] + s[2] + s[3] for s in self.timeline), default=0)),
        }
        names = ("t", "starting", "serving", "draining", "in_system", "desired")
        timeline = {name: np.array([sample[j] for sample in self.timeline]) for j, name in enumerate(names)}
        return Result(ttft, tpot, ok, timeline, summary)


def ttft_limit_s(cfg, input_tokens) -> np.ndarray:
    """The first-token target for a prompt of this length: `ttft_scale` times what the prompt
    takes on an idle replica. A fixed limit would call every long prompt a violation, whatever
    the autoscaler does; a relative one measures what an autoscaler can influence: waiting."""
    return cfg.slo.ttft_scale * (cfg.replica.prefill_base_s + cfg.replica.prefill_s_per_token * input_tokens)
