# The simulator, the autoscaling policies and the cluster controller

This page covers the code that decides how many replicas should exist, and the
two places that decision is carried out. Read it in this order: `sim/engine.py`
(a simulated fleet of replicas that replays a trace in seconds instead of days),
`policies.py` (the decision rules: a fixed count, a re-implementation of
Kubernetes' HPA, and our forecast-based controller), and `controller.py` (the
loop that runs the same policy objects against the real cluster). The design
rule that ties them together is in `interfaces.py`: a policy only ever sees an
`Observation` and returns a number. The simulator and the controller are the two
"environments" that build Observations and apply the answer, which is why one
piece of policy code runs in both. Everything the simulator produces is
simulated, and is labelled so.

## `src/pas/sim/engine.py`

**What it's for.** It replays a recorded trace against replicas that exist only
as numbers in memory, under any autoscaling policy, and reports the two things
the project compares policies on: how many requests met the
[SLO](00-index.md#concepts-explained-once-here-pages-link-back) and how many
replica-seconds were paid for. It exists because the laptop cannot answer that
question: its replicas share one CPU, so adding one barely adds capacity (Stage
4). In the simulator each replica has its own capacity and takes `startup_s`
seconds to start, as a GPU replica does.

### Lines 1–33: Module docstring: what is simulated and how

```python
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

One replica (the model is `sim.replica` in configs/base.yaml):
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
```

The docstring is the design in four parts.

- **Why a simulator** (lines 3–8): see above. The policies are the same objects
  that drive the real cluster, so what is simulated is the fleet, not the
  decision logic.
- **Discrete-event simulation** (lines 10–13). A simple simulator would advance
  time in small fixed steps (say 1 ms) and check at each step whether anything
  happened. Most steps nothing does. A discrete-event simulator keeps a list of
  future *events*, each with a time, and repeatedly jumps to the earliest one,
  handles it, and possibly adds new events. Time that contains no event costs
  nothing to simulate.
- **The replica model** (lines 15–23). A replica runs up to `slots` requests
  together; others wait. A request alone needs its prefill time, then `tpot` per
  further token. With `b` requests running together, every one of them is
  slower by the factor `slowdown(b)`.
- **The virtual clock.** This is the trick that keeps the model cheap. The
  obvious way to handle "everything slows down when a request joins" is to
  recompute the finish time of every running request whenever the batch size
  changes. Instead, each replica has a second clock, `V`, that measures *work
  done per request* rather than seconds. It runs at full speed (1 per second)
  with one request and at `1/slowdown(b)` per second with `b`. A request
  admitted when the clock reads `V0` gets its first token when the clock reads
  `V0 + prefill` and is done at `V0 + total work`. Those two readings (its
  *milestones*) are fixed at admission and never change. A change of batch size
  only changes how fast `V` runs. Example with `batch_slowdown: 0.37`: with 4
  requests running `slowdown(4) = 1 + 0.37 × 3 = 2.11`, so one second of real
  time advances `V` by 0.47 s of work.
- **What the policy may see** (lines 25–27): two things, as a real controller
  would. Which replicas exist and their phase, which a real controller reads
  from the Kubernetes API and is therefore current. And the load metrics of
  the last scrape, which can be up to one scrape interval old. A real
  controller reads Prometheus, not the servers' memory, and a simulated policy
  must not be better informed than a real one.
- **Routing** (lines 29–32): every request goes to the ready replica with the
  fewest requests, which is how an LLM gateway routes. A plain Kubernetes
  Service, which the laptop cluster uses, picks a pod per connection and
  spreads load less evenly. So the simulator's routing is better than the
  cluster's; because every policy gets the same router, the comparison between
  policies is not tilted by it.

### Lines 35–50: Imports

```python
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
```

- `heapq` is Python's heap. A *heap* is a list kept in an order such that the
  smallest item is always at position 0, and adding an item or removing the
  smallest costs only about log(n) steps. That is exactly what an event list
  needs: "give me the earliest event" over and over.
- `deque` is a double-ended queue: cheap to append at one end and remove at the
  other. It is used for each replica's waiting line and for the recent scrapes.
- `random` gives the startup jitter; `numpy` holds per-request results as
  arrays, because a trace has millions of requests.
- From the project: the config, the policy interface and the `Observation` it
  receives (`interfaces.py`), the SLO, the percentile summary, the `Workload`
  (a trace as three arrays: arrival time, input tokens, output tokens) and the
  user-facing error.

### Lines 52–54: Event kinds

```python
# Event kinds, in the order they are handled when several fall on the same instant.
_READY, _REPLICA, _SCRAPE, _POLICY = range(4)
_FIRST_TOKEN, _DONE = 0, 1
```

- `range(4)` gives the four names the values 0, 1, 2, 3. Events sit in the heap
  as tuples `(time, kind, ...)`, and Python compares tuples element by element,
  so two events at the same instant come out in the order of their kind number.
  That order is deliberate: a replica that becomes ready and a request that
  finishes are handled before the scrape that should see them, and the scrape
  before the policy decision that should use it.
- `_FIRST_TOKEN` and `_DONE` are the two kinds of milestone inside a replica.
  Because 0 sorts before 1, a one-token request (whose first token and finish
  fall on the same virtual time) records its first token first.

### Lines 57–73: `_Replica`: one simulated replica

```python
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
```

- `__slots__` tells Python the complete list of attributes, so objects take
  less memory and a misspelled attribute name is an error instead of a silently
  created new attribute.
- The four timestamps are the replica's life: `created` (cost starts),
  `ready_at` (can serve), `drain_at` (told to go; gets no new requests),
  `deleted_at` (gone; cost stops). The last three are `None` until they happen.
- `phase` is the same three-value enum the real cluster uses (`STARTING`,
  `READY`, `DRAINING`), so the policy cannot tell which environment it is in.
- `v` is the virtual clock and `last` is the real time at which `v` was last
  brought up to date. `v` is only updated when something happens to the
  replica, not continuously.
- `milestones` is a heap of `(virtual time, request index, kind)`: the
  earliest pending first token or finish is always at position 0.
- `waiting` is the first-come, first-served queue of requests that found all
  slots taken.
- `version` solves a heap limitation: an item cannot be removed from the middle
  of a heap cheaply. When the batch size changes, the already-scheduled "next
  milestone" event has the wrong time. Instead of removing it, the replica's
  version is increased and a new event is pushed; the old event is recognised
  as stale when it comes out, and ignored.
- `util_integral` adds up utilization × seconds. The CPU-based HPA needs average
  utilization over a window; the difference of this running total between two
  moments, divided by the time between them, is exactly that average.

### Lines 76–82: `SimResult`: what a run returns

```python
@dataclass
class SimResult:
    ttft_s: np.ndarray                # per request, in trace order
    tpot_s: np.ndarray                # NaN for one-token outputs
    slo_ok: np.ndarray
    timeline: dict[str, np.ndarray]   # one sample per scrape: t, starting, ready, draining, in_system, desired
    summary: dict
```

- Three arrays with one element per request, in trace order: time to first
  token, time per output token (not defined for a one-token output, so `NaN`,
  "not a number"), and whether the request met the SLO.
- `timeline` has one sample per scrape, for plots of the fleet over time.
- `summary` is the dictionary of headline numbers built in `_result`.

### Lines 85–105: `demand_series`: the load no autoscaler can change

```python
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
```

- *Ideal concurrency* is how many requests would be in the system at each
  moment if every request were served immediately and alone: each request is
  "present" from its arrival for exactly its unloaded service time. It depends
  only on the traffic and the replica's speed, so it is the same for every
  policy. That makes it usable as ground truth: the forecaster is trained to
  predict it and the oracle policy reads its future.
- Lines 93–96: `n` seconds of output. Each request's interval is `start` to
  `end` (cut off at the end of the window); `bs` and `be` are the whole seconds
  in which it begins and ends.
- Lines 97–101: element `k` is an average over second `k`, so a request counts
  for the fraction of that second it was present. A request that begins and
  ends inside one second adds its whole duration there. Otherwise it adds the
  rest of its first second and the used part of its last second.
  `np.add.at(out, idx, values)` is "for each i: `out[idx[i]] += values[i]`",
  and unlike `out[idx] += values` it adds correctly when the same index appears
  several times (many requests in one second).
- Lines 102–105: the full seconds in between each count 1. Adding 1 to every
  second of every request would be slow, so it uses a *difference array*: put
  +1 where the full seconds begin and −1 where they end, and a running sum
  (`cumsum`) then gives, for every second, how many requests cover it fully.
  The two parts are added and cut to `n` elements.

### Lines 108–120: Unloaded request times, and the simulator's SLO

```python
def prefill_s(workload: Workload, model) -> np.ndarray:
    return model.prefill_base_s + model.prefill_s_per_token * workload.input_tokens


def service_s(workload: Workload, model) -> np.ndarray:
    """Seconds each request takes alone on an idle replica: prefill, then one tpot per further token."""
    return prefill_s(workload, model) + model.tpot_s * (workload.output_tokens - 1)


def sim_slo(cfg: Config) -> SloModel:
    """The SLO for simulated requests: in scaled mode, relative to the replica model's own idle TTFT."""
    m = cfg.sim.replica
    return SloModel(cfg, [(n, m.prefill_base_s + m.prefill_s_per_token * n) for n in (0, 1000)])
```

- `prefill_s`: time to the first token on an idle replica, a base plus a cost
  per prompt token. It is computed for the whole trace at once (numpy arrays).
- `service_s`: prefill, then `tpot_s` for each token after the first. The first
  token is produced by the prefill, hence `output_tokens - 1`.
- `sim_slo`: on the real cluster the scaled SLO is "TTFT ≤ scale × the idle
  TTFT for this prompt length", with the idle TTFT fitted from the capacity
  profile. A simulated replica's idle TTFT is known exactly: it is the prefill
  formula. Two points on that line (0 and 1000 tokens) are enough for
  `SloModel`'s straight-line fit to reproduce it, so simulated requests are
  judged relative to the simulated replica's own speed.

### Lines 123–135: `Simulation.__init__`: settings and precomputed tables

```python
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
```

- Scale to zero is refused. With no replica at all, an arriving request has
  nowhere to go, and the router below assumes at least one ready replica.
- `random.Random(seed)` is a private random generator: the same seed gives the
  same jitter and the same first decision time, so a run can be repeated
  exactly.
- `self.slow` and `self.util` are lookup tables indexed by the number of
  running requests (index 0 is a placeholder), so the inner loop does a list
  lookup instead of calling a function millions of times.
- `self.prefill` and `self.total` are each request's two milestones in work
  seconds. `self.demand` is used only to give the oracle policy its view of the
  future.

### Lines 136–150: `Simulation.__init__`: state

```python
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
```

- `first_token_at` and `done_at` start as `NaN` and are filled in as requests
  progress.
- `self.events` is the event heap. Each item is `(time, kind, sequence number,
  payload)`. The sequence number is unique, so when two events have the same
  time and kind the comparison is settled there and Python never tries to
  compare the payloads (replica objects, which cannot be compared).
- `self.replicas` holds every replica ever created (needed for the cost at the
  end); `self.ready` only those that can take requests now.
- The run starts with `initial_replicas` (or the minimum) already serving at
  time 0: a run that began with a 50 s wait for its first replica would mostly
  measure that wait.
- `self.counters` are the four gateway counters a real deployment exports:
  requests arrived, their prompt tokens, requests completed, their output
  tokens. They only go up; rates come from differences.
- `self.scrapes` keeps the most recent scrapes. `deque(maxlen=...)` drops the
  oldest item automatically when full. Its length is chosen so that the oldest
  and newest kept scrape are `utilization_window_s` apart: that is the window
  the rates and the CPU utilization are averaged over.

### Lines 152–161: `_push` and `_create`

```python
    # ------------------------------------------------------------ events and replicas

    def _push(self, t: float, kind: int, payload=None) -> None:
        self.seq += 1
        heapq.heappush(self.events, (t, kind, self.seq, payload))

    def _create(self, now: float) -> _Replica:
        r = _Replica(len(self.replicas), now)
        self.replicas.append(r)
        return r
```

- `_push` adds an event to the heap with the next sequence number.
- `_create` makes a replica in the `STARTING` phase. Its id is its position in
  `self.replicas`.

### Lines 163–176: `_advance` and `_schedule`: keeping the virtual clock

```python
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
```

- `_advance` brings a replica's bookkeeping up to the present. Since the last
  update, `dt` real seconds passed with `r.running` requests in the batch (the
  number did not change in between: that is why it must be called *before*
  changing `running`). So the virtual clock moved `dt / slowdown` and the
  utilization total grew by `dt × utilization`. An idle replica's clock stands
  still.
- `_schedule` answers "when, in real time, does this replica's next milestone
  happen?" The earliest milestone is `r.milestones[0]`; it is
  `milestone − r.v` work seconds away, and at the current batch size each work
  second takes `slowdown` real seconds. The `max(..., 0.0)` guards against a
  tiny negative number from floating-point rounding.
- The version is increased first, which makes every event scheduled earlier for
  this replica stale. The new event carries the new version.

### Lines 178–193: `_admit` and `_arrive`: a request enters

```python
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
```

- `_admit` puts a request into the batch: one more running, and its two
  milestones go on the replica's heap, measured from the clock's current
  reading.
- `_arrive` is the router. It picks the ready replica with the fewest requests
  (running plus waiting). A draining replica is not in `self.ready`, so it gets
  nothing new.
- The arrival counters go up whether or not the request has to wait, as a
  gateway's would.
- With a free slot: advance the clock (at the old batch size), admit, and
  reschedule, because the batch got bigger and everything on this replica now
  progresses more slowly. With no free slot the request joins the queue, and
  nothing about the replica's timing changes.

### Lines 195–210: `_replica_event`: first tokens and completions

```python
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
```

- Called when a replica's scheduled milestone is due. After advancing the
  clock, it handles every milestone the clock has reached (the `1e-9` allows
  for rounding; several can be due at once).
- A first-token milestone only records the time. The request keeps running, so
  the batch size is unchanged.
- A finish records the time, updates the completion counters, frees the slot
  and, if anyone is waiting, admits the longest-waiting request into it. That
  request's milestones start from the clock reading *now*, so its waiting time
  is part of its TTFT.
- A draining replica that has just become empty is deleted: this is the drain
  behaviour, the replica is paid for until its last request finishes.
- Finally the next milestone is rescheduled, since the batch size may have
  changed.

### Lines 212–229: `_scale_to`: applying a decision

```python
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
```

- `active` is what Kubernetes calls the Deployment's replicas: starting or
  ready. Draining ones are already on their way out and don't count.
- **Scale up:** each missing replica is created now and becomes ready
  `startup_s` later, plus or minus a random jitter. Until then it costs and
  serves nothing.
- **Scale down:** which replicas go is *victim selection*. The sort key puts
  not-yet-ready replicas first (`False` sorts before `True`), then the most
  recently ready ones, which is the order Kubernetes' ReplicaSet uses. This is
  one of the places the later architectural work would change (for example:
  remove the replica with the least remaining work).
- For each victim: note when draining began, take it out of the routing list,
  and delete it at once if it has nothing to finish (still starting, or idle).
  Otherwise it stays, in phase `DRAINING`, until `_replica_event` sees it empty.
  A victim that was still starting is marked `DRAINING` too, so its pending
  "ready" event will be ignored.

### Lines 231–242: `_scrape`: what the metrics system records

```python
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
```

- A scrape is the moment Prometheus reads the metrics. The simulator copies the
  same kind of facts: the time, the counters (`dict(...)` makes a copy, because
  the original keeps changing), and per live replica its running count, queue
  length and utilization total.
- Every live replica is advanced first so that `util_integral` is current.
- `in_system` is running plus waiting over all replicas: the signal KEDA scales
  on.
- The `timeline` row (replicas by phase, load, and the count the policy last
  asked for) is for the result, not for the policy.
- `# noqa: E731` silences the linter's rule against assigning a `lambda` to a
  name; here a one-line helper is clearer than a nested `def`.

### Lines 244–265: `_observe`: what the policy is told

```python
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
```

- The policy is given the *last scrape*, not the present: `scrapes[-1]` is the
  newest, `scrapes[0]` the oldest kept, and `span` the time between them.
- Per replica, the running and waiting counts are those of the last scrape. A
  replica created since then has no entry yet and is reported with zeros. The
  phase and the timestamps are current, as a controller reading the Kubernetes
  API would see them.
- `utilization` is the average over the window, from the difference of the
  utilization totals. It is reported only for replicas that were ready for the
  whole window (`ready_at <= t0`, the time of the window's first scrape). A
  replica that was still starting for part of the window did no work then, so
  its average would read too low and pull the fleet's average down just after
  a scale-up. Kubernetes' HPA likewise leaves recently started pods out of its
  CPU average.
- `rate` turns a counter into a per-second rate over the same window:
  (newest − oldest) / seconds. With a single scrape so far the difference is 0,
  and `max(..., 1e-9)` avoids dividing by zero.
- `extra` carries the signals that are not (yet) fields of `Observation`:
  the time of the scrape (so a policy can tell a new sample from a repeated
  one), the load, the raw counters (the forecaster's inputs) and the
  utilization.
- `future_peak` is the highest true demand in the next `horizon_s` seconds:
  the slice takes exactly `horizon` one-second elements of the demand series,
  starting with the current second (`.max(initial=0.0)` gives 0 if the slice is
  empty, at the very end of the trace). It
  is knowledge of the future, marked as such, and only the oracle policy reads
  it.

### Lines 267–283: `run`: the event loop, arrivals

```python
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
```

- Two events start the run: a scrape at time 0, and the policy's first decision
  at a random moment within its first period. A real controller's clock is not
  aligned with Prometheus' scrapes, so the age of the data it sees varies; a
  random offset reproduces that instead of always giving the policy fresh
  data.
- `lo` and `hi` are the fleet's limits; note the upper one is `sim.max_replicas`,
  not the laptop's `cluster.max_replicas`.
- Arrivals are not put in the heap. The trace is already sorted by time, so the
  loop just compares the next arrival's time with the earliest event's time and
  takes whichever is first: a merge of two sorted streams. This keeps millions
  of arrivals out of the heap.
- The loop ends when there are no events left and no arrivals left. Requests
  still running when the trace ends have milestone events, so they finish.

### Lines 284–302: `run`: the event loop, events

```python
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
```

- `heapq.heappop` removes and returns the earliest event. Its time becomes
  "now": this is the jump in time that makes the simulator discrete-event.
- A replica event is handled only if its version is still the replica's
  current version; otherwise it is a stale leftover (see `_Replica`).
- A ready event makes the replica ready and routable, unless it was removed
  while starting.
- Scrapes and decisions run only until the end of the trace, and each schedules
  its own next occurrence. After the end they are dropped without a successor,
  which lets the heap empty and the loop finish.
- The decision: build the observation, ask the policy, clamp the answer into
  `[lo, hi]`, and act only if it differs from the current target.

### Lines 304–315: `_result`: latencies and the SLO verdict

```python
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
```

- TTFT is first token minus arrival, so it includes time in the queue. TPOT is
  the decode time divided by the tokens after the first.
- `np.where(condition, a, b)` computes both `a` and `b` everywhere, so for a
  one-token output it would divide by zero before discarding the result.
  `np.errstate` silences that warning for these lines only.
- The TTFT limit per request: in scaled mode, `ttft_scale` × the idle TTFT for
  its prompt length; otherwise one fixed number for all.
- A `NaN` TPOT (one-token output) is not judged and counts as met, the same
  rule `SloModel.judge` applies on the real cluster.

### Lines 316–326: `_result`: cost

```python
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
```

- The cost of a run is replica-seconds: every second a replica exists, in any
  phase, because a starting or draining GPU is paid for like a serving one.
- `clip(a, b)` is the length of the interval from `a` to `b` that lies before
  the end of the trace, never negative.
- An event that never happened is treated as "at infinity", which makes the
  three intervals fall out without special cases: starting lasts from creation
  to ready or to removal, whichever came first; ready from ready to the start
  of draining; draining from there to deletion. Splitting the cost by phase is
  what later lets waste be attributed to causes (startup time, drain time).

### Lines 327–343: `_result`: the summary

```python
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
```

- `"simulated": True` travels with the numbers, so a report can never present
  them as measured.
- The attainment figures are the fraction of requests that met the limit
  (`max(len(w), 1)` avoids dividing by zero for an empty trace).
- `summarize` gives percentiles; the `NaN` TPOTs are removed first.
- `mean_replicas` is the cost spread over the run; `peak_replicas` is the
  highest count seen at a scrape; `replicas_started` counts every replica
  created, including the initial ones.
- `mean_demand` is the average ideal concurrency: the work an ideal system
  would have had to do, to set the cost against.
- The timeline is turned from a list of rows into one array per column.

## `src/pas/policies.py`

**What it's for.** Each class here is one answer to "how many replicas should
exist right now?". All of them implement `AutoscalingPolicy.desired_replicas`
from `interfaces.py`: they receive an `Observation` and return a count. They
never talk to Kubernetes or to the simulator, which is what lets the simulator
and the real controller share them.

### Lines 1–22: Module docstring: the six policies

```python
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
```

- The policies fall into three groups. `static` does nothing. `keda` and
  `hpa_cpu` are *reactive*: they size the fleet for the load that is present
  now, so capacity arrives one startup time after it was needed. `predictive`,
  `ewma_ucb` and `oracle` are one controller with three different forecasts: it
  sizes the fleet for the load expected one startup time ahead.
- The oracle is given the true future. No real system can have it; its purpose
  is to show how much a perfect forecast would gain, which bounds what any
  better forecaster could still add.
- On the real cluster, `keda` and `hpa_cpu` are run by Kubernetes' own
  controller. The classes here re-implement its documented algorithm so the
  simulator can run it. The three rules named on lines 15–17 are explained at
  `_HpaPolicy` below.
- A policy may remember things between calls, but has no side effects. The
  environment calls it every `period_s` seconds and carries out the answer.

### Lines 24–33: Imports

```python
from __future__ import annotations

import math
from collections import deque

from pas.config import Config
from pas.deploy.autoscalers import K8S_DEFAULT_TOLERANCE, K8S_DEFAULT_UP_PODS
from pas.interfaces import AutoscalingPolicy, Observation, ReplicaPhase
from pas.plugins import params
from pas.util import PasError
```

- The two `K8S_DEFAULT_*` constants (10% tolerance, +4 pods per period) come
  from `deploy/autoscalers.py`, the module that creates the real HPA objects.
  Importing them keeps one definition for both the real and the simulated HPA.
- `params` returns the validated settings block of the selected policy.

### Lines 36–48: `_Window`: a stabilization window

```python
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
```

- Load goes up and down from moment to moment. An autoscaler that followed
  every dip would remove a replica and need it back seconds later, paying a
  full startup each time. A *stabilization window* prevents that: the
  autoscaler acts on the highest recommendation of the last `window_s`
  seconds. Scaling up is not delayed (a higher recommendation is immediately
  the highest), but a replica is only removed once nothing in the whole window
  needed it.
- `highest` records the new recommendation, drops those older than the window
  from the left end of the deque, and returns the largest that remain. The one
  just added is never dropped, so the deque is never empty.
- The price is scale-down lag: capacity stays for `window_s` after the load is
  gone. That is one of the waste causes the project measures.

### Lines 51–60: `_count` and `StaticPolicy`

```python
def _count(obs: Observation, *phases: ReplicaPhase) -> int:
    return sum(r.phase in phases for r in obs.replicas)


class StaticPolicy(AutoscalingPolicy):
    def __init__(self, replicas: int):
        self.replicas = replicas

    def desired_replicas(self, obs: Observation) -> int:
        return self.replicas
```

- `_count` counts the replicas of an observation that are in any of the given
  phases. `r.phase in phases` is `True` or `False`, and `sum` counts `True` as
  1.
- `StaticPolicy` always returns the configured number: the fixed-fleet
  baseline of Stage 4.

### Lines 63–83: `_HpaPolicy`: Kubernetes' algorithm

```python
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
```

- A base class: `recommend` (the metric-specific part) is left to the
  subclasses; the rest is the same for every metric.
- The real HPA also has a stabilization window for scaling up
  (`scale_up_window_s`, 0 by default). This re-implementation does not have
  one, so a non-zero setting is refused with an error. The alternative,
  ignoring it, would produce results for a configuration that was not actually
  simulated.
- `period_s` is the HPA's sync period: it decides every 15 s.
- `current` counts starting and ready replicas, which is the Deployment's
  replica count as the HPA sees it. Draining replicas are no longer part of the
  Deployment.
- `raw` is this moment's recommendation, at least 1. It is recorded in the
  window on every call, also while scaling up, so that after a burst the window
  still remembers the burst's recommendation.
- Scaling up is limited per sync to doubling or adding 4, whichever is more
  (Kubernetes' default). From 1 replica that allows 5; from 8, 16.
- Otherwise the answer is the window's highest recommendation, but never more
  than the current count: the window may only delay a scale-down, not cause a
  scale-up.

### Lines 86–91: `KedaPolicy`: scale on requests in the system

```python
class KedaPolicy(_HpaPolicy):
    def recommend(self, obs: Observation, current: int) -> int:
        total = obs.extra["in_system"]
        if abs(total / (self.p.target_per_replica * current) - 1) <= K8S_DEFAULT_TOLERANCE:
            return current
        return math.ceil(total / self.p.target_per_replica)
```

- KEDA feeds the HPA the number of requests in the system, and the HPA aims for
  `target_per_replica` of them per replica.
- The HPA's formula is `desired = ceil(current × value / target)`, where the
  value is the average per replica, `total / current`. `current` cancels,
  leaving `ceil(total / target)`.
- The *tolerance*: if the average per replica is within 10% of the target, the
  HPA changes nothing. This stops it from reacting to small fluctuations around
  the target.

### Lines 94–108: `HpaCpuPolicy`: scale on CPU utilization

```python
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
```

- `used` maps each ready replica to its average utilization (0 to 1) over the
  metrics window. With no measurement yet, nothing changes.
- `ratio` is average utilization divided by the target: 1 means exactly on
  target, above 1 means too busy. Within the tolerance, nothing changes.
- Below 1 it scales down to `ceil(ratio × replicas measured)`.
- Above 1, Kubernetes is careful about replicas that are still starting: it
  counts them as using 0%. The ratio is recomputed over all `current` replicas
  (the sum only contains the ready ones, so the starting ones add nothing). If
  the replicas already on order would bring the average back under the target,
  it orders no more. Without this rule it would order more at every sync while
  waiting for the first ones to start.
- Why this policy is the weak baseline: utilization cannot exceed 100%, so the
  signal *saturates*. A replica with a full batch and a replica with a full
  batch plus a long queue both read about 100%, and the ratio can never say
  "four times too few".

### Lines 111–130: `_ForecastPolicy`: our controller

```python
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
```

- The controller's rule is one line: replicas = peak load expected within the
  horizon, divided by what one replica should hold, rounded up. The horizon is
  roughly one startup time: a replica ordered now helps only after that long,
  so the load that matters is the load then.
- `forecast_peak` is the part that differs between the three subclasses.
- `max(forecast, in_system)`: the forecast can be wrong. If it is too low, the
  controller still provisions for the load it can already see, which is what a
  reactive autoscaler would do. So a bad forecast costs replicas but cannot
  make it slower to react than KEDA's rule.
- There is no scale-up rate limit: the caution is already in the forecast (its
  quantile, or the `k` of EWMA-UCB). Scale-down goes through a `_Window`,
  shorter than the HPA's default 300 s, because a replica removed too early
  takes a full startup to get back.
- `period_s` is the control period from the settings (5 s here, against the
  HPA's 15 s).

### Lines 133–141: `PredictivePolicy`: the trained forecaster

```python
class PredictivePolicy(_ForecastPolicy):
    def __init__(self, cfg: Config, p):
        from pas.forecast import Forecaster   # loads scikit-learn only when this policy is used

        super().__init__(p)
        self.forecaster = Forecaster.load(cfg, p.variant, p.quantile)

    def forecast_peak(self, obs: Observation) -> float:
        return self.forecaster.observe_and_predict(obs)
```

- The forecaster (`forecast.py`) is a trained model that predicts the peak
  number of requests in the system over the next horizon.
- It is loaded for a *quantile*. A forecast is uncertain, so instead of one
  "best guess" the model can be asked for a value that the real peak stays
  below a given fraction of the time: the 0.9 quantile is a value expected to
  be exceeded only one time in ten. A higher quantile means more replicas and
  fewer late scale-ups; it is this policy's cost-versus-latency knob.
- The import is inside `__init__` so that scikit-learn is loaded only when this
  policy is actually used; the other policies start faster and work without it.

### Lines 144–162: `EwmaUcbPolicy`: a forecast without training

```python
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
```

- An *exponentially weighted moving average* (EWMA) is a running average that
  forgets: `new = (1 − a) × old + a × sample`. With `alpha` 0.3 each new sample
  gets 30% of the weight and older ones fade geometrically. It needs one stored
  number and no history.
- Three such averages are kept of the requests in the system: the `level`
  (smoothed load), the `trend` (smoothed change of the level per sample) and
  the `deviation` (smoothed distance between a sample and the level before it:
  how jumpy the load is).
- They are updated once per new metric sample. The controller may ask more
  often than metrics arrive; comparing `scrape_s` with the last one seen
  prevents counting the same sample twice.
- The forecast is the level, plus the trend extended over the horizon
  (`steps_ahead` is the horizon measured in samples), plus `k` deviations. The
  last term is the *upper confidence bound* (UCB): rather than the expected
  load, provision for a value the load is unlikely to exceed, with `k` setting
  how unlikely. `k` is this policy's cost-versus-latency knob.
- `max(self.trend, 0.0)`: a falling trend is not extrapolated. Predicting a
  drop and being wrong costs SLO violations; ignoring a drop only costs a
  little time, and the scale-down window delays removal anyway.

### Lines 165–169: `OraclePolicy`: the true future

```python
class OraclePolicy(_ForecastPolicy):
    def forecast_peak(self, obs: Observation) -> float:
        if "future_peak" not in obs.extra:
            raise PasError("autoscaler.policy=oracle needs the future: it exists only in the simulator")
        return obs.extra["future_peak"]
```

- It returns the true peak demand of the coming horizon, which only the
  simulator can supply. Run against the real cluster, the key is missing and
  the policy fails with an explanation instead of a `KeyError`.

### Lines 172–187: `build_policy`: from config to object

```python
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
```

- Reads which policy the config selects and that policy's settings, and
  constructs the object. The names are validated when the config is loaded
  (`plugins.POLICIES`). Even so, every name is matched explicitly and anything
  else raises an error: if a policy is added to the registry but not here, the
  run fails with a message instead of silently running a different policy.

## `src/pas/controller.py`

**What it's for.** It is the real-cluster counterpart of the simulator's event
loop: every control period it builds an `Observation` from the live cluster,
asks the policy object for a replica count and sets that count on the
Deployment. `pas replay` starts it for the policies that Kubernetes' own HPA
does not run (`replay.py`).

### Lines 1–16: Module docstring: the second environment

```python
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
```

- Applying a decision means `kubectl scale` on the Deployment, the same field
  the HPA writes. Two controllers writing the same field would fight, so
  `replay.py` removes every HPA before starting this one.
- Where the load numbers come from: the forecaster needs four counters. The
  model server used here (llama.cpp) exports no request counter, so the load
  generator counts instead. It stands where an API gateway would stand in
  production: it sees every request go in and come out.
- Requests in the system is simply arrived minus completed.

### Lines 18–27: Imports

```python
from __future__ import annotations

import threading
import time
from collections.abc import Callable

from pas.config import Config
from pas.deploy.ops import scale
from pas.interfaces import AutoscalingPolicy, Observation, ReplicaPhase, ReplicaState
from pas.util import PasError
```

- `threading` runs the control loop next to the load generator in the same
  process. A *thread* is a second line of execution inside one program,
  sharing its memory.
- `Callable` is the type of "something that can be called", used below for
  function arguments.
- `scale` (from `deploy/ops.py`) is the project's one function that changes the
  Deployment's replica count. `PasError` is the user-facing error type.

### Lines 30–50: `GatewayCounters`: counters shared by two threads

```python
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
```

- Two threads use this object: the load generator updates it, the controller
  reads it. Without protection the reader could see a half-finished update, for
  example a request counted but its prompt tokens not yet.
- A *lock* prevents that. Only one thread can hold it at a time; `with
  self._lock:` takes it, runs the block, and releases it even if an error
  occurs. A thread that wants the lock while another holds it waits.
- `finished` is called for every request that ends, failed ones included.
  Otherwise a failed request would count as "in the system" for ever and the
  controller would provision for load that is gone.
- `read` returns a copy made under the lock: a consistent snapshot that later
  updates cannot change.

### Lines 53–60: `observation`: the cluster as the policy sees it

```python
def observation(now_s: float, counters: dict[str, int], pods: dict[str, dict]) -> Observation:
    """What the policy sees: the counters, and each pod as starting, ready or draining
    (`pods` as in a profiling.reaction snapshot: name -> {"ready", "deleting"})."""
    phase = lambda p: (ReplicaPhase.DRAINING if p["deleting"] else   # noqa: E731
                       ReplicaPhase.READY if p["ready"] else ReplicaPhase.STARTING)
    replicas = tuple(ReplicaState(name, phase(p), created_s=0.0) for name, p in sorted(pods.items()))
    return Observation(now_s, replicas, extra={
        "scrape_s": now_s, "counters": counters, "in_system": counters["requests"] - counters["completed"]})
```

- A pure function (no cluster access): it turns the counters and a snapshot of
  the pods into an `Observation`. Being pure, it can be unit-tested without a
  cluster.
- Each pod's phase: being deleted means draining; otherwise ready or starting
  by its readiness. The three-way `lambda` is two chained conditional
  expressions.
- Pods are sorted by name so the same cluster state always gives the same
  observation.
- `extra` carries the same keys the simulator provides: `scrape_s` (here every
  read is a fresh sample, so it is the current time), the counters and the
  load. It does not carry `utilization` or `future_peak`, so the simulator-only
  policies cannot run here.

### Lines 63–77: `Controller.__init__`

```python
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
```

- The check at the top: on the cluster, each decision reads the counters
  afresh, so the policy receives one metric sample per control period. The
  forecasters measure their history in samples and assume the samples are one
  scrape interval apart (the EWMA trend is "change per sample", extended over
  `horizon / scrape interval` samples). With a control period different from
  the scrape interval those numbers would be silently wrong, so the controller
  refuses to start. `:g` formats the period without trailing zeros (`5`, not
  `5.0`).
- `pods` is a function that returns the latest pod snapshot; `replay.py`
  passes the cluster poller's most recent reading. `on_decision`, if given, is
  called with every decision (the replay saves them to `decisions.jsonl`).
- `self.current` remembers the count last set, so `kubectl scale` runs only
  when the answer changes.
- `threading.Event` is a flag one thread can set and another can wait on; here
  it means "stop".
- `daemon=True` marks the thread as one that must not keep the program alive:
  if the main program exits, the thread ends with it.

### Lines 79–87: `step`: one decision

```python
    def step(self, now_s: float) -> dict:
        """One decision (also what the tests call): returns what was seen and decided."""
        obs = observation(now_s, self.counters.read(), self.pods())
        c = self.cfg.cluster
        desired = min(max(self.policy.desired_replicas(obs), c.min_replicas), c.max_replicas)
        if desired != self.current:
            scale(self.cfg, desired)
            self.current = desired
        return {"t": now_s, "in_system": obs.extra["in_system"], "desired": desired, **obs.extra["counters"]}
```

- The same three steps as the simulator's policy event: observe, ask, apply.
  The answer is clamped to the cluster's limits (`cluster.min_replicas` and
  `max_replicas`, the laptop's).
- It is a separate method, taking the time as an argument, so that tests can
  call one decision directly without threads or sleeping.
- The returned dictionary is the decision record: when, the load seen, the
  count decided and the four counters (`**` unpacks them into it).

### Lines 89–99: `_loop`: the control period

```python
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
```

- `time.monotonic()` is a clock that never jumps (the wall clock can, when the
  system re-syncs it), so it is the right one for measuring intervals.
- The wait is the period *minus the time the step took*, so decisions stay one
  period apart instead of drifting later with every slow `kubectl` call.
- `self._stop.wait(seconds)` is a sleep that ends early if the stop flag is
  set, so stopping does not have to wait out a full period.
- An exception in a background thread does not reach the main program; it
  would only print a traceback while the replay carried on without an
  autoscaler. So it is stored, and `stop` raises it.

### Lines 101–109: `start` and `stop`

```python
    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Stop deciding. Raises the error that ended the loop early, if one did."""
        self._stop.set()
        self._thread.join()
        if self.error:
            raise self.error
```

- `stop` sets the flag, then `join` waits until the loop has actually ended, so
  no decision can be applied after `stop` returns.
- If the loop ended with an error, it is raised here, in the main thread, where
  it fails the run loudly.
