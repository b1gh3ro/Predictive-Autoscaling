# Profilers: replica startup, per-replica capacity, autoscaler reaction

The two Stage 3 measurement tools, and the script that runs them. Read
`profiling/startup.py` first (how long a new replica takes to help), then
`profiling/capacity.py` (how much load one replica takes before it breaks the
SLO), then `scripts/stage3/measure_all.py`. Last, the Stage 5
`profiling/reaction.py`: how fast Kubernetes' own autoscalers add and remove
replicas. The helpers they lean on are on
other pages: `PodWatcher` and `PortForward` in `deploy/kube.py`
([03-cli-and-cluster.md](03-cli-and-cluster.md)); the results folder, prompts,
load generator, profile store and session check
([05-measurement.md](05-measurement.md)).

## `src/pas/profiling/startup.py`

**What it's for.** `pas profile startup` (and `measure_all.py`) call
`profile_startup`. It times a replica's cold start phase by phase, many times
over, and writes the median and spread to the `startup.<condition>` section of
the profile file. Startup time is one of the two numbers an autoscaler needs:
how long after "add a replica" the new replica actually helps (NOTES.md,
Stage 3, "Startup breakdown").

### Lines 1–31: What one run measures

```python
"""Cold-start breakdown: where does the time go between "add a replica" and "it serves a token"?

One run = scale the Deployment from 1 to 2 replicas, follow the new pod until
it has answered two requests, then scale back to 1. Repeated `runs` times,
because single startup measurements varied 3x on this laptop (NOTES.md).

Two sources are combined. Both use the machine's wall clock, so they can be compared:
  1. Kubernetes watch events (pod created, scheduled, init done, running,
     Ready), timestamped by us the moment each event arrives. Kubernetes' own
     timestamps have only 1 s resolution, too coarse for 2 s startups.
  2. The server's log lines, timestamped by the container runtime in
     nanoseconds. The backend says which lines end which phase
     (`startup_log_markers`).

The wall clock can JUMP. WSL re-syncs its clock with Windows now and then,
which once moved it back by ~0.8 s in the middle of a run and produced an
impossible 0.88 s startup (NOTES.md, Stage 3). So every timestamp we take is
paired with the monotonic clock, which never jumps. If (wall - monotonic)
changes during a run, the wall clock jumped: the run is marked invalid and
left out of the statistics.

Phases, in order (each is the time from the previous boundary):
  api               scale command -> pod object exists
  scheduling        -> pod assigned to a node (resources reserved: cost starts)
  init_emulated_delay -> init container done (only with emulated_startup_delay_s)
  container_start   -> server process prints its first log line
  <backend phases>  -> each startup_log_marker (e.g. runtime_init, weights_load, ...)
  ready_detection   -> Kubernetes marks the pod Ready (readiness probe every 1 s)
  first_token       -> first token of the first request to the new replica (its TTFT,
                       excluding our own delay in sending it, which is logged as probe_gap_s)
"""
```

- Log times and watch times can be subtracted because the kind node shares the kernel, and so the clock, with our process.
- "Cost starts" at scheduling: from then on the pod [holds resources](00-index.md#concepts-explained-once-here-pages-link-back) whether or not it can serve. The same holds at the other end: a draining replica still costs.

### Lines 33–52: Imports

```python
from __future__ import annotations

import asyncio
import json
import queue
import re
import time
from datetime import datetime

from pas.backends import get_backend
from pas.client import no_reuse_client, stream_completion
from pas.config import Config, server_url
from pas.deploy.kube import PodWatcher, PortForward
from pas.deploy.manifests import SERVER_CONTAINER
from pas.deploy.ops import drop_page_cache, kubectl, pods, prepare_replicas, scale, scale_and_settle
from pas.profiling.store import update_profile
from pas.prompts import PromptFactory
from pas.results import RunDir, require_ac_power
from pas.stats import fmt_summary, summarize
from pas.util import PasError, Stamp, now, run
```

The clock-jump limit is a setting (`profiling.startup.max_clock_jump_s`, 20 ms). It sits far below the 0.5–0.8 s jumps WSL produced, and far above normal drift: both clocks tick at the same rate, so over a few seconds their offset moves by microseconds.

### Lines 54–89: Following the new pod through its milestones

```python
def _conditions(pod: dict) -> dict[str, str]:
    return {c["type"]: c["status"] for c in pod["status"].get("conditions", [])}


def _follow_new_pod(watcher: PodWatcher, existing: set[str], timeout_s: float) -> tuple[str, dict, list[Stamp]]:
    """Wait for the pod created by the scale-up; return (name, milestone wall times, every stamp seen)."""
    t: dict[str, float] = {}
    stamps: list[Stamp] = []
    name = None
    deadline = time.monotonic() + timeout_s
    while "ready" not in t:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PasError(f"new replica not Ready within {timeout_s:g}s (seen so far: {sorted(t)})")
        try:
            seen, pod = watcher.events.get(timeout=remaining)
        except queue.Empty:
            continue
        pod_name = pod["metadata"]["name"]
        if pod_name in existing or (name and pod_name != name):
            continue
        name = pod_name
        stamps.append(seen)
        t.setdefault("created", seen.wall)
        cond = _conditions(pod)
        if cond.get("PodScheduled") == "True":
            t.setdefault("scheduled", seen.wall)
        inits = pod["status"].get("initContainerStatuses") or []
        if inits and all("terminated" in s["state"] for s in inits):
            t.setdefault("init_done", seen.wall)
        statuses = pod["status"].get("containerStatuses") or []
        if statuses and "running" in statuses[0]["state"]:
            t.setdefault("running", seen.wall)
        if cond.get("Ready") == "True":
            t["ready"] = seen.wall
    return name, t, stamps
```

- Each watch event is a full snapshot of the pod. `setdefault` keeps the time a state was *first* seen; later snapshots showing the same state don't move it.
- Two state changes arriving in one event get the same time, so the phase between them measures 0: an honest lower bound, not an error.
- The deadline uses the monotonic clock, so a wall-clock jump cannot shorten the wait. On timeout the error lists the milestones reached, which says where startup got stuck (only `created` = never scheduled, e.g. not enough free CPUs).

### Lines 92–108: Phase ends from the server's own log

```python
def _log_times(cfg: Config, pod: str, markers: list[tuple[str, str]]) -> dict[str, float]:
    """Wall-clock time of the server's first log line and of each startup marker line."""
    out = run(kubectl(cfg, "-n", cfg.cluster.namespace, "logs", pod, "-c", SERVER_CONTAINER, "--timestamps"),
              echo=False, capture=True).stdout
    found: dict[str, float] = {}
    for line in out.splitlines():
        ts, _, message = line.partition(" ")
        # RFC 3339 with nanoseconds ("2026-10-05T20:17:12.128141163Z"); Python parses up to microseconds.
        when = datetime.fromisoformat(re.sub(r"(\.\d{6})\d*", r"\1", ts)).timestamp()
        found.setdefault("process_start", when)
        for phase, marker in markers:
            if phase not in found and marker in message:
                found[phase] = when
    missing = [p for p, _ in markers if p not in found]
    if missing:
        raise PasError(f"startup log of {pod} lacks markers for {missing}; check backend.startup_log_markers")
    return found
```

- The marker texts come from the backend (`startup_log_markers`, e.g. llama.cpp's `"llama_server: listening on"`), so this file knows nothing about any one server's log wording. vLLM in Phase 2 brings its own list.
- A missing marker fails loudly. A new server version that rewords one log line would otherwise give wrong phases silently.

### Lines 111–119: One probe request

```python
async def _probe(url: str, cfg: Config, prompt: str) -> tuple[Stamp, dict]:
    """Send one request; return (time of sending, result dict)."""
    backend = get_backend(cfg)
    async with no_reuse_client(cfg.experiment.request_timeout_s) as client:
        sent = now()
        res = await stream_completion(client, url, backend, prompt, cfg.profiling.startup.probe_output_tokens)
    if not res.ok:
        raise PasError(f"probe request to new replica failed: {res.error}")
    return sent, res.to_dict()
```

A Ready replica that cannot answer is a real problem, so a failed probe aborts the profile. Probes are short (16-token prompts): they test *when* the replica can answer, not how fast under load.

### Lines 122–137: Milestones to phase durations

```python
def _phases(t: dict[str, float], logs: dict[str, float], markers: list[tuple[str, str]],
            first_token_at: float) -> dict[str, float]:
    """Consecutive phase durations (seconds) from the milestone times."""
    points = [("api", t["created"]), ("scheduling", t["scheduled"])]
    if "init_done" in t:
        points.append(("init_emulated_delay", t["init_done"]))
    points.append(("container_start", logs["process_start"]))
    points += [(phase, logs[phase]) for phase, _ in markers]
    points += [("ready_detection", t["ready"]), ("first_token", first_token_at)]
    out, prev = {}, t["scale"]
    for name, when in points:
        out[name] = when - prev
        prev = when
    out["total_to_ready"] = t["ready"] - t["scale"]
    out["total_to_first_token"] = first_token_at - t["scale"]
    return out
```

- Watch times and log times alternate in `points`; that is why both must be wall-clock times.
- Consecutive differences always sum exactly to the total (a telescoping sum); a unit test checks this.
- The init phase is named `init_emulated_delay` so every result file says the time is artificial (`cluster.emulated_startup_delay_s`, standing in for a GPU replica's ~50 s weight load).

### Lines 140–172: One run, 1 → 2 replicas

```python
def _one_run(cfg: Config, watcher: PodWatcher, prompts: list[str], condition: str, i: int) -> dict:
    """Start one extra replica (1 -> 2) and time every phase until its first token."""
    sp = cfg.profiling.startup
    markers = get_backend(cfg).startup_log_markers
    scale_and_settle(cfg, 1)
    existing = {p["metadata"]["name"] for p in pods(cfg)}
    if sp.drop_page_cache:
        drop_page_cache(cfg)
    time.sleep(1)          # let the watch report the settled state, then discard it
    watcher.drain()
    start = now()
    t = {"scale": start.wall}
    scale(cfg, 2)
    pod, seen, stamps = _follow_new_pod(watcher, existing, sp.ready_timeout_s + cfg.cluster.emulated_startup_delay_s)
    t.update(seen)
    forward = PortForward(cfg, pod, cfg.backend.port)
    try:
        sent1, first = asyncio.run(_probe(forward.url, cfg, prompts[0]))
        sent2, second = asyncio.run(_probe(forward.url, cfg, prompts[1]))
    finally:
        forward.close()
    logs = _log_times(cfg, pod, markers)
    # First token = Ready + the first request's TTFT. Our own delay between
    # Ready and sending (port-forward setup) is measurement overhead, not the
    # server's, so it is excluded here and reported as probe_gap_s.
    phases = _phases(t, logs, markers, t["ready"] + first["ttft_s"])
    offsets = [x.offset for x in (start, *stamps, sent1, sent2, now())]
    clock_jump = max(offsets) - min(offsets)
    return {"run": i, "pod": pod, "condition": condition, "valid": clock_jump <= sp.max_clock_jump_s,
            "clock_jump_s": clock_jump, "phases_s": phases,
            "events": t, "log_times": logs,
            "probe_gap_s": sent1.wall - t["ready"],   # our own delay between Ready and sending
            "first_request": first, "second_request": second}
```

- Each run starts by settling at 1 replica. Which pod Kubernetes removes is its own choice; a scale-down victim policy would make it ours.
- The probes go through `PortForward` straight to the new pod. Through the Service, kube-proxy might send them to the old replica.
- Two probes: the second shows whether the first paid a warm-up penalty (81 vs 78 ms p50; NOTES.md, Stage 3).
- `first_token` once included our port-forward setup (~0.3 s); it is now Ready + TTFT (NOTES.md, Stage 3, method problem 3).
- The clock-jump check spans every stamp in the run. An invalid run is still written to `runs.jsonl`; it is only left out of the statistics.

### Lines 175–203: Set up and repeat

```python
def profile_startup(cfg: Config) -> RunDir:
    """`pas profile startup`: measure `runs` replica startups and summarize each phase."""
    power = require_ac_power(cfg)
    sp = cfg.profiling.startup
    delay = cfg.cluster.emulated_startup_delay_s
    condition = ("cold" if sp.drop_page_cache else "warm") + "_page_cache" + (f"_emulated_{delay:g}s" if delay else "")
    # Deploy exactly this config (e.g. with or without the emulated delay). Client-side
    # timing only, so no need to wait for Prometheus or for idle replicas.
    prepare_replicas(cfg, 1, scraped=False, idle=False)
    out = RunDir(cfg, "startup", power=power)
    print(f"startup profile: {sp.runs} runs, condition={condition}, power={power}, results -> {out.path}")
    prompts = PromptFactory(server_url(cfg, "cluster"), get_backend(cfg), cfg.experiment.seed).make_many(
        sp.probe_prompt_tokens, 2)
    watcher = PodWatcher(cfg)
    try:
        for i in range(sp.runs):
            if not watcher.alive:
                watcher = PodWatcher(cfg)   # the API server ended the watch: start a new one
            r = _one_run(cfg, watcher, prompts, condition, i)
            out.append_jsonl("runs.jsonl", r)
            ph = r["phases_s"]
            print(f"  run {i + 1}/{sp.runs}: ready {ph['total_to_ready']:.2f}s, "
                  f"first token {ph['total_to_first_token']:.2f}s "
                  f"(first-request TTFT {r['first_request']['ttft_s'] * 1000:.0f} ms, "
                  f"second {r['second_request']['ttft_s'] * 1000:.0f} ms)"
                  + ("" if r["valid"] else f"  INVALID: wall clock jumped {r['clock_jump_s']:.3f}s"))
    finally:
        watcher.close()
        scale(cfg, cfg.cluster.initial_replicas)
```

- `condition` names the profile section (e.g. `warm_page_cache`, `warm_page_cache_emulated_45s`), so results under different conditions sit side by side instead of overwriting each other.
- The `finally` closes the watch process and returns the cluster to its base replica count even after an error.

### Lines 205–228: Summarize the valid runs

```python
    all_runs = [json.loads(line) for line in (out.path / "runs.jsonl").read_text().splitlines()]
    runs = [r for r in all_runs if r["valid"]]
    if not runs:
        raise PasError("every run was invalid (wall clock jumped); see runs.jsonl")
    names = list(runs[0]["phases_s"])
    summary = {
        "condition": condition,
        "runs": len(runs),
        "invalid_runs": len(all_runs) - len(runs),   # excluded: the wall clock jumped during them
        "phases_s": {n: summarize(r["phases_s"][n] for r in runs) for n in names},
        "first_request_ttft_s": summarize(r["first_request"]["ttft_s"] for r in runs),
        "second_request_ttft_s": summarize(r["second_request"]["ttft_s"] for r in runs),
        "probe_gap_s": summarize(r["probe_gap_s"] for r in runs),
    }
    out.write_json("summary.json", summary)
    print(f"\n{'phase':24s} median and spread over {len(runs)} valid runs"
          + (f" ({summary['invalid_runs']} invalid, excluded)" if summary["invalid_runs"] else ""))
    for n in names:
        print(f"  {n:22s} {fmt_summary(summary['phases_s'][n])}")
    print(f"  {'first-request TTFT':22s} {fmt_summary(summary['first_request_ttft_s'], 1000, 'ms')}")
    print(f"  {'second-request TTFT':22s} {fmt_summary(summary['second_request_ttft_s'], 1000, 'ms')}")
    path = update_profile(cfg, ["startup", condition], {k: v for k, v in summary.items() if k != "condition"}, out.path)
    print(f"\nprofile updated: {path}")
    return out
```

- Every phase gets a full spread (`summarize`), never one number: single startups varied 3× (NOTES.md, Stage 1).
- The number of excluded runs is kept in the summary, so a reader can see how much the clock problem cost (2 of 20 in the final Stage 3 run).

## `src/pas/profiling/capacity.py`

**What it's for.** `pas profile capacity` (and `measure_all.py`) call
`profile_capacity`. It finds how much load one replica can take: the
throughput curve under closed-loop load, and the highest open-loop arrival
rate at which p95 latency still meets the SLO. That "usable rate" is what an
autoscaler divides demand by to get a replica count; it is written to the
`capacity` section of the profile, which the SLO model and the session check
read later (NOTES.md, Stage 3, "Capacity of one replica").

### Lines 1–19: The method

```python
"""Per-replica capacity: how much load can ONE replica take, and where does latency break?

For each request shape ("mix" = input tokens, output tokens):
  1. Closed loop at each concurrency (1, 2, 4, ...): throughput and latency
     when N requests are always in flight. Gives the throughput curve and the
     best request rate the replica can sustain.
  2. Open loop (Poisson arrivals) at fractions of that best rate: p95 TTFT and
     p95 TPOT as arrival rate grows. The highest rate that meets the SLO is the
     replica's usable capacity, the number an autoscaler divides demand by.

A reference point (first mix, concurrency 1) is measured at the very start
and at the very end. If they differ by more than profiling.session_tolerance,
the machine drifted during the sweep (heat, background load) and the numbers
in between are suspect. Later experiments re-measure the same point to compare
their session with this one (profiling/session.py).

Everything is recorded per request in requests.jsonl; steps.jsonl and the
profile file hold the summaries.
"""
```

A [closed loop](00-index.md#concepts-explained-once-here-pages-link-back) cannot overload the server, so it finds maximum throughput. An [open loop](00-index.md#concepts-explained-once-here-pages-link-back) behaves like real users and shows queueing: here p95 TTFT doubled between 75% and 90% of that maximum.

### Lines 21–36: Imports

```python
from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Coroutine

from pas.backends import get_backend
from pas.config import Config, server_url
from pas.deploy.ops import prepare_replicas, require_healthy
from pas.loadgen import closed_loop, compact_step, open_loop, poisson_arrivals, same_shape, step_line, step_summary
from pas.profiling.store import update_profile
from pas.prompts import PromptFactory
from pas.results import RunDir, require_ac_power
from pas.slo import SloModel
from pas.util import PasError
```

The load generators and step summaries come from `loadgen.py` ([05-measurement.md](05-measurement.md)); the SLO from `slo.py`.

### Lines 39–60: The SLO for one shape, and the step verdict

```python
def mix_slo(cfg: Config, mix: dict) -> SloModel:
    """The SLO for one request shape. In scaled mode its idle TTFT is this shape's own
    concurrency-1 median, measured in the same sweep."""
    if cfg.slo.mode != "scaled":
        return SloModel(cfg)
    idle = next((c.get("ttft_p50_s") for c in mix["closed_loop"] if c["concurrency"] == 1), None)
    if idle is None:
        raise PasError(f"shape with {mix['input_tokens']} prompt tokens has no concurrency-1 TTFT "
                       "(every request failed?); the scaled SLO needs it as the idle reference")
    return SloModel(cfg, [(mix["input_tokens"], idle)])


def _meets_slo(slo: SloModel, input_tokens: int, entry: dict) -> bool:
    """A step (compact entry) meets the SLO if p95 TTFT and p95 TPOT are within the limits and nothing failed.

    TPOT is undefined for 1-token outputs (no gaps between tokens; stored as NaN); then only TTFT is checked.
    """
    if "ttft_p95_s" not in entry or entry["errors"]:
        return False
    tpot = entry["tpot_p95_s"]
    return (entry["ttft_p95_s"] <= slo.ttft_limit_s(input_tokens)
            and (math.isnan(tpot) or tpot <= slo.tpot_limit_s))
```

- Scaled mode: the TTFT limit is a multiple of the shape's own idle TTFT. The fixed 2 s limit was impossible for prompts of 512+ tokens on this CPU even with no load (NOTES.md, Stage 3 and Stage 4, "SLO model").
- One point builds a flat line, so the limit is exactly `ttft_scale` × this shape's own median, from the same sweep (same machine speed).
- A step is judged on its p95, not per request (contrast `SloModel.judge`, used in replay): the question here is "can the replica sustain this rate", and SLOs are written against the tail.
- A step whose requests all failed has no `ttft_p95_s` key (see `compact_step`) and fails the SLO.

### Lines 63–84: Usable capacity, recomputable

```python
def judge_capacity(cfg: Config, mixes: dict) -> dict:
    """(Re)compute `meets_slo` and `max_rate_meeting_slo` for every shape under the configured SLO.

    The profile keeps the raw percentiles, so the verdicts can be recomputed
    from stored numbers under a new SLO without re-measuring. Usable
    capacity = the highest rate such that it and every lower rate met the SLO
    (conservative: a lucky pass above an unlucky fail doesn't count), and never
    more than the closed-loop maximum: above it the queue grows without bound,
    just too slowly for a ~30-request step to show it under a generous TTFT
    limit (seen for 512-token prompts, NOTES.md Stage 4).
    """
    for mix in mixes.values():
        slo = mix_slo(cfg, mix)
        max_ok, all_ok = 0.0, True
        for entry in sorted(mix["open_loop"], key=lambda e: e["rate_per_s"]):   # lowest rate first
            entry["meets_slo"] = _meets_slo(slo, mix["input_tokens"], entry)
            all_ok = all_ok and entry["meets_slo"]
            if all_ok:
                max_ok = entry["rate_per_s"]
        mix["ttft_limit_s"] = round(slo.ttft_limit_s(mix["input_tokens"]), 3)
        mix["max_rate_meeting_slo"] = min(max_ok, mix["max_req_per_s"])
    return mixes
```

- `all_ok` turns false at the first failing rate and stays false, so a pass above a fail is ignored.
- The cap at the closed-loop maximum matters because the sweep goes to 120% of it: a short open-loop step above the maximum can look fine while its queue is slowly growing.
- A usable rate of 0 means "no load at all meets the SLO"; an autoscaler needs to treat that shape specially.

### Lines 87–107: Set up: one replica, exact-length prompts

```python
def profile_capacity(cfg: Config, target: str) -> RunDir:
    """`pas profile capacity`: closed- and open-loop sweeps on one replica."""
    power = require_ac_power(cfg)
    cp = cfg.profiling.capacity
    if 1 not in cp.concurrency:   # checked before measuring anything, not minutes into the sweep
        raise PasError("profiling.capacity.concurrency must include 1 (it is the idle reference for the SLO)")
    backend = get_backend(cfg)
    url = server_url(cfg, target)
    if target == "cluster":
        # Exactly one replica: the Service then has a single backend. The profile itself is
        # measured on the client side, but the idle check (no leftover requests) reads
        # Prometheus, so it also waits until the replica is being scraped.
        prepare_replicas(cfg, 1, scraped=False)
    require_healthy(cfg, url, "for --target local run: uv run pas serve")
    min_n = cp.min_requests_per_step

    out = RunDir(cfg, "capacity", power=power)
    print(f"capacity profile on {target} ({url}), power={power}, results -> {out.path}")
    factory = PromptFactory(url, backend, cfg.experiment.seed)
    print("preparing prompts of exact token lengths ...")
    prompts = {(i, o): factory.make_many(i, cp.prompts_per_mix) for i, o in cp.mixes}
```

- `prepare_replicas` here waits for the replica to be idle (the default), unlike the startup profiler: leftover requests would distort the first step. The idle check reads Prometheus, so it also waits until the new replica is scraped (the code comment says so).
- Prompts are built once per shape, with exact token counts, before any timing starts.

### Lines 109–128: One step, and the reference point

```python
    def run_step(mode: str, mix: tuple[int, int], load: Coroutine, **tags) -> dict:
        """Run one load step (`load` = a closed_loop/open_loop coroutine), log it, rest, return its summary."""
        records = asyncio.run(load)
        tags = {"mode": mode, "input_tokens": mix[0], "output_tokens": mix[1], **tags}
        for r in records:
            out.append_jsonl("requests.jsonl", {**tags, **r})
        step = {**tags, **step_summary(records, cfg.experiment.max_generator_lag_s)}
        out.append_jsonl("steps.jsonl", step)
        time.sleep(cp.settle_s)
        return step

    def reference(label: str) -> dict:
        mix = tuple(cp.mixes[0])
        step = run_step("reference", mix, closed_loop(url, backend, prompts[mix], mix[1], 1, *limits, timeout_s=timeout), when=label)
        print(step_line(f"reference ({label})", step))
        return step

    limits = (cp.min_step_s, cp.max_step_s, cp.min_requests_per_step)   # closed-loop step length rules
    timeout = cfg.experiment.request_timeout_s
    ref_start = reference("start")
```

- `settle_s` of idle time between steps keeps one step's queue from leaking into the next.
- `reference` uses `limits` before the line that defines it. That works because a nested function looks names up when it is *called*, and it is first called after `limits` exists.
- Steps run until at least `min_requests_per_step` requests (within `min_step_s`..`max_step_s`): the first version used fixed durations and some "p95s" came from 1–4 requests (NOTES.md, Stage 3, method problem 2).

### Lines 129–160: The sweep per shape

```python
    results = {}
    for i, o in cp.mixes:
        mix = (i, o)
        print(f"\nmix: {i} input tokens, {o} output tokens")
        closed = []
        for c in cp.concurrency:
            step = run_step("closed", mix, closed_loop(url, backend, prompts[mix], o, c, *limits, timeout_s=timeout), concurrency=c)
            print(step_line(f"closed, concurrency {c}", step))
            closed.append({"concurrency": c, **compact_step(step, min_n)})
        best = max((s.get("req_per_s", 0) for s in closed), default=0)
        if best <= 0:
            raise PasError(f"mix {mix}: no request succeeded in the closed-loop sweep")
        slo = mix_slo(cfg, {"input_tokens": i, "closed_loop": closed})
        opened = []
        for f in cp.rate_fractions:
            rate = best * f
            # At least min_requests_per_step arrivals and min_step_s seconds, at most max_step_s.
            arrivals = poisson_arrivals(rate, cfg.experiment.seed, min_s=cp.min_step_s, max_s=cp.max_step_s,
                                        min_count=cp.min_requests_per_step)
            step = run_step("open", mix, open_loop(url, backend, same_shape(arrivals, prompts[mix], o), timeout_s=timeout),
                            rate_per_s=rate, fraction_of_best=f)
            entry = {"rate_per_s": round(rate, 3), "fraction_of_best": f, **compact_step(step, min_n)}
            ok = _meets_slo(slo, i, entry)
            print(step_line(f"open, {rate:.2f} req/s ({f:.0%})", step) + ("" if ok else "  <- misses SLO"))
            opened.append(entry)
        results[f"in{i}_out{o}"] = {
            "input_tokens": i, "output_tokens": o,
            "max_req_per_s": round(best, 3),
            "max_output_tok_per_s": max(s.get("output_tok_per_s", 0) for s in closed),
            "closed_loop": closed, "open_loop": opened,
        }
    judge_capacity(cfg, results)
```

- Open-loop rates are fractions of this shape's best closed-loop rate, so every shape is probed around its own limit.
- The same seed at every rate gives the same arrival pattern, only rescaled ([common random numbers](00-index.md#concepts-explained-once-here-pages-link-back)); arrivals are generated by *count*, because duration-based steps all held exactly 23 arrivals (NOTES.md, Stage 3).
- The printed "misses SLO" is only a live hint; the stored verdicts come from `judge_capacity` at the end, the one place the rule lives.

### Lines 161–177: Drift check and save

```python
    ref_end = reference("end")

    drift, tol = None, cfg.profiling.session_tolerance
    if ref_start["ok"] and ref_end["ok"]:
        drift = ref_end["output_tok_per_s"] / ref_start["output_tok_per_s"] - 1
        print(f"\ndrift check: reference throughput changed by {drift:+.1%} between start and end"
              + (f"  <- more than {tol:.0%}: treat results with care" if abs(drift) > tol else ""))
    summary = {"target": target, "slo": cfg.slo.model_dump(), "mixes": results,
               # The reference point, kept so later sessions can check the machine against it (profiling/session.py).
               "reference": {"input_tokens": cp.mixes[0][0], "output_tokens": cp.mixes[0][1],
                             "start": compact_step(ref_start, min_n),
                             "end": compact_step(ref_end, min_n)},
               "reference_drift": None if drift is None else round(drift, 4)}
    out.write_json("summary.json", summary)
    path = update_profile(cfg, ["capacity"], summary, out.path)
    print(f"profile updated: {path}")
    return out
```

- Drift only warns; the results are still saved, with `reference_drift` recorded so a reader can judge them. The final Stage 3 sweep drifted +2.2%.
- Within one session the laptop drifts 2–5%, but between sessions it varied ~30%. That is why the reference point is stored: later experiments re-measure it ([session check](00-index.md#concepts-explained-once-here-pages-link-back), `profiling/session.py`).

## `scripts/stage3/measure_all.py`

**What it's for.** The batch that produced the recorded Stage 3 numbers: the
startup profile, then the capacity profile, in one unattended run of about
1.5 hours. It shows how a measurement script is meant to look: config built
with explicit overrides, wrapped in `measurement_session`.

### Lines 1–27: Two steps in one session

```python
"""Run every Stage 3 measurement in sequence: replica startup, then single-replica capacity.

Takes about 1.5 hours. Keep the laptop plugged in and otherwise idle: anything
else using the CPU becomes part of the numbers. Each step writes its own
results folder and updates profiles/<hardware>/<model>.yaml.

Usage (cluster up):  uv run python scripts/stage3/measure_all.py
"""

from pas.config import load_config
from pas.deploy.ops import measurement_session
from pas.profiling.capacity import profile_capacity
from pas.profiling.startup import profile_startup

steps = [
    # 20 runs: some get excluded when the WSL wall clock jumps (NOTES.md, Stage 3).
    # No "cold page cache" step here: on WSL, Windows caches the virtual disk,
    # so dropping Linux's cache does not produce a real disk read (NOTES.md).
    ("replica startup", lambda: profile_startup(load_config(sets=[
        "experiment.name=stage3", "profiling.startup.runs=20"]))),
    ("capacity of one replica, via the Service", lambda: profile_capacity(load_config(sets=[
        "experiment.name=stage3"]), "cluster")),
]
with measurement_session():
    for i, (title, step) in enumerate(steps, 1):
        print(f"\n=== [{i}/{len(steps)}] {title} ===")
        step()
```

- Overrides go through `load_config(sets=...)`, exactly like `--set` on the command line, so each step's saved `config.yaml` records them.
- `measurement_session` ([03-cli-and-cluster.md](03-cli-and-cluster.md)) line-buffers output for log files and restores the base cluster afterwards, even after a crash. A crash in step 1 stops the batch; step 2 does not run.

## `src/pas/profiling/reaction.py`

**What it's for.** `pas profile reaction` (Stage 5). It measures, step by step, how long KEDA and the
CPU HPA take to react to a load step: to decide, to create a pod, to have it serving, and later to
remove it. These are control-plane delays, the same Kubernetes code on a laptop as on a GPU cluster,
which is why they are worth measuring here even though laptop replicas add little capacity (Stage 4).
The simulator will use them to model a reactive autoscaler. Results go to `results/<ts>_reaction_<name>/`
and to the `reaction` section of the profile file.

### Lines 1–26: module docstring

```python
"""Autoscaler reaction time: how long Kubernetes' own autoscalers take to add and remove replicas (Stage 5).

Why measure this on a laptop: replicas here barely add capacity (Stage 4),
but the control loop is the same Kubernetes code as on a GPU cluster. These
delays are what the simulator needs to model a reactive autoscaler; how fast
a GPU replica serves comes from elsewhere.

One run, for one policy (keda or hpa_cpu):
  1. Remove any autoscaler, get cluster.min_replicas ready and idle, apply the
     policy, and wait until its HPA is active.
  2. Hold a constant load: `concurrency` clients sending back to back (closed
     loop), so the number of requests in the system is a clean step 0 -> N.
  3. Stop the load (requests still running finish) and keep watching until
     the replicas that were added are gone again.
Meanwhile a background thread reads the HPA, the Deployment and the pods
every `poll_s` (one kubectl call, so one consistent snapshot) and logs each one.

Milestones (the first snapshot where each is true), and the delays between them:
  scale-up    load starts -> [keda only: Prometheus shows the load above the target]
              -> HPA wants more replicas -> new pod exists -> new pod Ready
  scale-down  load ends -> HPA wants fewer -> a pod is deleting (draining) -> back at min
A change seen in snapshot k happened between snapshots k-1 and k, so each time
is known to within poll_s plus one kubectl call (the call time is recorded).
Delays use the monotonic clock (the wall clock can jump; NOTES.md, Stage 3).
Only the comparison with Prometheus, whose timestamps are wall time, needs it.
"""
```
The docstring is the method: one run per policy is a clean load step (a closed loop keeps exactly
`concurrency` requests in the system), and a background thread records the cluster's state every second.
Each milestone is "the first snapshot where X is true", so it is known to within one poll. Durations use
the monotonic clock; wall time is needed only to line the run up with Prometheus.

### Lines 28–62: imports, and the timeout margin

```python
from __future__ import annotations

import asyncio
import json
import subprocess
import threading
import time
from collections import Counter

from pas.backends import get_backend
from pas.config import Config, server_url
from pas.deploy.autoscalers import HPA_POLICIES, K8S_DEFAULT_TOLERANCE, hpa_name
from pas.deploy.manifests import APP
from pas.deploy.monitoring import replica_queries, requests_in_system_query
from pas.deploy.ops import (
    apply_autoscaler,
    is_ready,
    kubectl,
    measurement_session,
    prepare_replicas,
    remove_autoscalers,
    wait_autoscaler_active,
)
from pas.loadgen import closed_loop
from pas.plugins import params
from pas.profiling.store import update_profile
from pas.prom import Prometheus
from pas.prompts import PromptFactory
from pas.results import RunDir, require_ac_power
from pas.stats import fmt_summary, summarize
from pas.util import PasError, Stamp, now, run, wait_until

# After the load ends: the scale-down window, then up to one drain timeout, plus this
# much for HPA syncs, pod shutdown and polling, before the run is declared stuck.
BACK_TO_MIN_MARGIN_S = 180
```
The profiler reuses the shared pieces: `ops` for the cluster (prepare, apply, remove, wait), `loadgen`'s
closed loop for the load, `Prometheus.query_range` for the series, `RunDir` and the profile store for
results. `BACK_TO_MIN_MARGIN_S` is an operational wait: after the scale-down window and a possible drain
timeout, how much longer to wait before calling the run stuck.

### Lines 65–96: reading the HPA, Deployment and pods

```python
# ---------------------------------------------------------------- reading the cluster

def quantity(q: str) -> float:
    """A Kubernetes quantity as a number: '2667m' (milli) -> 2.667, '3' -> 3.0."""
    return float(q[:-1]) / 1000 if q.endswith("m") else float(q)


def hpa_metric(status: dict) -> float | None:
    """The metric value the HPA last read: requests per pod (keda) or CPU % of the request (hpa_cpu)."""
    for m in status.get("currentMetrics") or []:
        if m["type"] == "External":
            return quantity(m["external"]["current"]["averageValue"])
        if m["type"] == "Resource":
            return float(m["resource"]["current"]["averageUtilization"])
    return None


def snapshot(items: list[dict], hpa: str) -> dict:
    """The parts of `kubectl get hpa,deployment,pods -o json` that matter here."""
    snap: dict = {"hpa_desired": None, "hpa_current": None, "hpa_metric": None, "spec_replicas": None, "pods": {}}
    for o in items:
        kind, meta = o["kind"], o["metadata"]
        if kind == "HorizontalPodAutoscaler" and meta["name"] == hpa:
            status = o.get("status", {})
            snap.update(hpa_desired=status.get("desiredReplicas"), hpa_current=status.get("currentReplicas"),
                        hpa_metric=hpa_metric(status))
        elif kind == "Deployment" and meta["name"] == APP:
            snap["spec_replicas"] = o["spec"]["replicas"]
        elif kind == "Pod" and meta.get("labels", {}).get("app") == APP:
            # ready excludes a deleting pod: it may still pass its probe, but it is on its way out.
            snap["pods"][meta["name"]] = {"ready": is_ready(o), "deleting": "deletionTimestamp" in meta}
    return snap

```
- Kubernetes writes numbers as **quantities**: `2667m` means 2.667 ("milli"). `quantity` handles the two
  forms the HPA uses here; anything else raises, so an unexpected unit can't be misread.
- `hpa_metric` is the value the HPA itself last read: for KEDA, the average requests per pod (an
  `External` metric); for the CPU HPA, CPU as a percentage of the request (a `Resource` metric).
  It shows what the controller saw, which can lag behind what Prometheus shows.
- `snapshot` keeps only what the analysis needs from one `kubectl get hpa,deployment,pods`: what the HPA
  wants, what the Deployment is set to, and per pod whether it is ready and whether it is being deleted
  (draining). Objects of other names or labels are ignored.

### Lines 99–138: `Poller`: a snapshot every second, in the background

```python
class Poller:
    """Takes a snapshot every `poll_s` in a background thread; keeps them all and calls `on_snapshot`."""

    def __init__(self, cfg: Config, on_snapshot=None):
        self.cfg = cfg
        self.on_snapshot = on_snapshot
        self.snapshots: list[dict] = []
        self.failed_calls = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        cmd = kubectl(self.cfg, "-n", self.cfg.cluster.namespace, "get", "hpa,deployment,pods", "-o", "json")
        poll_s = self.cfg.profiling.reaction.poll_s
        while not self._stop.is_set():
            before = now()
            try:
                items = json.loads(run(cmd, echo=False, capture=True).stdout)["items"]
            except (subprocess.CalledProcessError, ValueError):
                self.failed_calls += 1   # e.g. the API server briefly busy: try again next tick
                items = None
            after = now()
            if items is not None:
                snap = snapshot(items, hpa_name(self.cfg))
                # The state was read somewhere during the call: stamp it at the middle.
                snap.update(mono=(before.mono + after.mono) / 2, wall=(before.wall + after.wall) / 2,
                            call_s=after.mono - before.mono)
                self.snapshots.append(snap)
                if self.on_snapshot:
                    self.on_snapshot(snap)
            self._stop.wait(max(0.0, poll_s - (after.mono - before.mono)))

    def start(self) -> None:
        self._thread.start()
        if not wait_until(lambda: bool(self.snapshots), 30, interval_s=0.1):
            raise PasError("could not read the HPA, Deployment and pods with kubectl")

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()
```
- A thread, because the main thread is busy running the load (an asyncio loop) and later waiting.
- One kubectl call per tick reads all three object kinds at once, so a snapshot is consistent: the HPA,
  Deployment and pods are from the same moment. A kubectl call takes ~0.3 s on the laptop; the snapshot
  is stamped at the middle of the call, and `call_s` is kept so the timing resolution can be reported.
- The wait between ticks subtracts the call's own duration, so ticks stay about `poll_s` apart.
- A failed call (the API server briefly busy) is counted, not fatal: the next tick tries again.
- `on_snapshot` lets the caller write each snapshot to disk as it arrives, so a crash keeps the timeline.
- `start` waits for the first snapshot: the analysis treats the first snapshot's pods as "the ones that
  were there before the load".

### Lines 141–151: back at min, and first point above a threshold

```python
# ---------------------------------------------------------------- analysis (pure functions, unit-tested)

def at_min(snap: dict, min_replicas: int) -> bool:
    """Back where the run started: exactly min_replicas pods, all ready, none draining."""
    pods = snap["pods"].values()
    return len(pods) == min_replicas and all(p["ready"] and not p["deleting"] for p in pods)


def first_above(points: list[tuple[float, float]], after: float, threshold: float) -> float | None:
    """Time of the first (time, value) point at or after `after` whose value exceeds `threshold`."""
    return next((t for t, v in points if t >= after and v > threshold), None)

```
- `at_min` is the end condition of a run: exactly `min_replicas` pods, all ready, none draining.
- `first_above` finds when a Prometheus series first exceeded a threshold after a given time.

### Lines 154–195: `milestones`

```python
def milestones(snaps: list[dict], load_start: float, load_end: float, min_replicas: int) -> dict:
    """Monotonic time of each milestone (None: it never happened), plus the peak desired count.

    "New" pods are the ones absent from the first snapshot, which is taken
    before the load starts. The scale-down decision is the first drop below
    the highest count wanted *so far*: an HPA that reads its metric late
    (CPU) may still be scaling up after the load has ended, so the overall
    peak can come after load_end. `last_up` is the last increase.
    """
    initial = set(snaps[0]["pods"]) if snaps else set()

    def first(pred, after: float) -> float | None:
        return next((s["mono"] for s in snaps if s["mono"] >= after and pred(s)), None)

    def new(s: dict) -> list[str]:
        return [n for n in s["pods"] if n not in initial]

    peak = max((s["hpa_desired"] or 0 for s in snaps), default=0)
    scaled = peak > min_replicas
    decision_down = last_up = None
    so_far = 0
    for s in snaps:
        want = s["hpa_desired"]
        if want is None:
            continue
        if want > so_far and so_far:
            last_up = s["mono"]
        if decision_down is None and s["mono"] >= load_end and want < so_far:
            decision_down = s["mono"]
        so_far = max(so_far, want)
    return {
        "peak_desired": peak,
        "decision_up": first(lambda s: (s["hpa_desired"] or 0) > min_replicas, load_start),
        "pod_created": first(lambda s: bool(new(s)), load_start),
        "pod_ready": first(lambda s: any(s["pods"][n]["ready"] for n in new(s)), load_start),
        "all_ready": first(lambda s: sum(p["ready"] for p in s["pods"].values()) >= peak, load_start)
        if scaled else None,
        "last_up": last_up,
        "decision_down": decision_down,
        "deletion": first(lambda s: any(p["deleting"] for p in s["pods"].values()), load_end),
        "back_to_min": first(lambda s: at_min(s, min_replicas), load_end) if scaled else None,
    }
```
- `first(pred, after)` is "the time of the first snapshot at or after `after` where `pred` holds".
- **New pods** are those not in the first snapshot. `pod_created` and `pod_ready` are the first new pod
  existing and serving; `all_ready` is when as many pods are ready as the HPA ever wanted.
- **The scale-down decision is the first drop below the highest count wanted so far.** The first version
  compared with the overall peak, and the pilot showed why that is wrong: the CPU HPA was *still scaling
  up* after the load had ended (CPU reaches it late), so its peak came after `load_end`, and a drop
  below that peak was "found" at the first snapshot after the load. `last_up` records the last increase,
  so a late scale-up is reported instead of hidden.
- A run where the HPA never wanted more than `min_replicas` has no scale milestones (`None`, not 0).

### Lines 198–209: `drain_times`

```python
def drain_times(snaps: list[dict]) -> dict[str, float]:
    """{pod: seconds from first seen deleting to first seen gone} for every pod that was removed."""
    deleting: dict[str, float] = {}
    gone: dict[str, float] = {}
    for s in snaps:
        for name, p in s["pods"].items():
            if p["deleting"]:
                deleting.setdefault(name, s["mono"])
        for name in deleting:
            if name not in s["pods"]:
                gone.setdefault(name, s["mono"])
    return {name: gone[name] - t for name, t in deleting.items() if name in gone}
```
For each pod that was deleted: from the first snapshot where it was deleting to the first where it was
gone. With `request_action: drain`, this is the preStop hook waiting for in-flight requests (here none,
because the load has ended) plus the pod's shutdown.

### Lines 212–234: `delays`

```python
def delays(m: dict, load_start: float, load_end: float, signal: float | None = None) -> dict[str, float | None]:
    """The delays between milestones (seconds; None if either end is missing).

    `signal`: when Prometheus first showed the load above the target (keda only,
    as a monotonic time), which splits the decision delay into metric pipeline
    and waiting for the HPA's next sync.
    """
    def d(a: float | None, b: float | None) -> float | None:
        return b - a if a is not None and b is not None else None

    return {
        "up_signal_s": d(load_start, signal),            # load -> visible in Prometheus (scrape interval)
        "up_sync_s": d(signal, m["decision_up"]),        # visible -> HPA acts (15 s sync period)
        "up_decision_s": d(load_start, m["decision_up"]),    # load -> HPA wants more replicas
        "up_actuation_s": d(m["decision_up"], m["pod_created"]),   # decision -> new pod exists
        "up_startup_s": d(m["pod_created"], m["pod_ready"]),       # new pod -> Ready
        "up_reaction_s": d(load_start, m["pod_ready"]),  # load -> the first extra replica can serve
        "up_full_s": d(load_start, m["all_ready"]),      # load -> all replicas the HPA wanted are ready
        "up_last_after_end_s": d(load_end, m["last_up"]),   # > 0: still scaling up after the load was gone
        "down_decision_s": d(load_end, m["decision_down"]),   # load gone -> HPA wants fewer (window + sync)
        "down_actuation_s": d(m["decision_down"], m["deletion"]),
        "down_total_s": d(load_end, m["back_to_min"]),   # load gone -> extra replicas gone (incl. draining)
    }
```
The milestones turned into the numbers the simulator needs; the comments name what each one is made of.
Two are worth spelling out:

- `up_signal_s` and `up_sync_s` exist only for KEDA, whose metric goes through Prometheus. They split the
  decision delay into "Prometheus hasn't scraped it yet" (up to the 5 s scrape interval) and "the HPA
  hasn't run its next 15 s sync yet". The CPU HPA's metric goes through metrics-server, which Prometheus
  doesn't see, so its decision delay can't be split this way.
- `up_last_after_end_s` > 0 means the HPA was still adding replicas after the load was gone: capacity
  paid for and never used.

### Lines 237–249: `_signal_time`: when did Prometheus see the load?

```python
# ---------------------------------------------------------------- one run

def _signal_time(cfg: Config, start: Stamp, end_wall: float) -> tuple[float | None, list]:
    """keda: (monotonic time Prometheus first showed the load above the target, the series)."""
    prom = Prometheus(cfg)
    series = prom.query_range(requests_in_system_query(cfg), start.wall - 30, end_wall, step_s=1)
    points = series[0][1] if series else []
    if cfg.autoscaler.policy != "keda":
        return None, points
    # The HPA acts once total / (target x replicas) exceeds 1 by more than its tolerance.
    threshold = params(cfg, "autoscaler").target_per_replica * cfg.cluster.min_replicas * (1 + K8S_DEFAULT_TOLERANCE)
    t = first_above(points, start.wall, threshold)
    return (t - start.offset if t is not None else None), points   # wall -> monotonic
```
The `requests_in_system` series at a 1 s step, saved for every policy. For KEDA, the HPA scales up once
total / (target × replicas) exceeds 1 by more than the 10% tolerance, so the threshold is
3 × 1 × 1.1 = 3.3 requests. Prometheus timestamps are wall time; `start.offset` converts to monotonic time.

### Lines 252–308: `_one_run`

```python
def _one_run(cfg: Config, out: RunDir, prompts: list[str], i: int) -> dict:
    """One load step against one policy; returns the run's milestones and delays."""
    rp = cfg.profiling.reaction
    policy = cfg.autoscaler.policy
    tag = f"run{i:02d}_{policy}"
    min_replicas = cfg.cluster.min_replicas
    remove_autoscalers(cfg)
    prepare_replicas(cfg, min_replicas)   # deployed from cfg, settled, scraped, idle
    out.write_json(f"{tag}_policy.json", apply_autoscaler(cfg))
    wait_autoscaler_active(cfg)
    prom = Prometheus(cfg)
    time.sleep(prom.settle_s)   # let Prometheus and the HPA see the idle state first

    poller = Poller(cfg, on_snapshot=lambda s: out.append_jsonl(f"{tag}_timeline.jsonl", s))
    poller.start()
    try:
        start = now()
        records = asyncio.run(closed_loop(
            server_url(cfg, "cluster"), get_backend(cfg), prompts, rp.output_tokens, rp.concurrency,
            min_s=rp.load_s, max_s=rp.load_s, min_requests=0, timeout_s=cfg.experiment.request_timeout_s))
        ends = [r["sent_mono"] + r["e2e_s"] for r in records if r.get("e2e_s") is not None]
        load_end = max(ends) if ends else now().mono
        print(f"    load done ({len(records)} requests); waiting for scale-down ...")
        p = params(cfg, "autoscaler")
        timeout = p.scale_down_window_s + params(cfg, "request_action").timeout_s + BACK_TO_MIN_MARGIN_S

        def settled() -> bool:   # a snapshot taken after the load: at min, and the HPA wants no more
            last = poller.snapshots[-1]
            return last["mono"] > load_end and at_min(last, min_replicas) and (last["hpa_desired"] or 0) <= min_replicas

        back = wait_until(settled, timeout, interval_s=rp.poll_s)
    finally:
        poller.stop()
    end = now()

    time.sleep(prom.settle_s)   # Prometheus holds data up to a scrape old
    signal, in_system = _signal_time(cfg, start, end.wall)
    holding = prom.query_range(replica_queries(cfg)["holding"], start.wall - 30, end.wall, step_s=1)
    out.write_json(f"{tag}_prom.json", {"requests_in_system": in_system,
                                        "holding": holding[0][1] if holding else []})
    remove_autoscalers(cfg)

    m = milestones(poller.snapshots, start.mono, load_end, min_replicas)
    offsets = [start.offset, end.offset, *(s["wall"] - s["mono"] for s in poller.snapshots)]
    return {
        "run": i, "policy": policy, "back_to_min": back,
        "load_start_wall": start.wall,
        "load_s": load_end - start.mono,
        "requests": len(records), "ok": sum(r["ok"] for r in records),
        "per_pod": dict(Counter(r.get("served_by") or "unknown" for r in records if r["ok"])),
        "milestones": {k: (v - start.mono if isinstance(v, float) else v) for k, v in m.items()},   # s after load start
        "delays_s": delays(m, start.mono, load_end, signal),
        "drain_s": drain_times(poller.snapshots),
        "snapshots": len(poller.snapshots), "failed_calls": poller.failed_calls,
        "call_s": summarize(s["call_s"] for s in poller.snapshots),   # timing resolution beyond poll_s
        "clock_drift_s": max(offsets) - min(offsets),   # wall-clock jumps (affect only the Prometheus split)
    }
```
One load step, in order:

1. **Clean start:** remove any autoscaler, `prepare_replicas` to `min_replicas` (deployed from this config,
   settled, scraped, idle), apply the policy and save the applied object, wait until the HPA is active,
   then wait two scrape intervals so the HPA has seen the idle state.
2. **Load:** start the poller, then `closed_loop` for exactly `load_s` (`min_requests=0`). Requests running
   at the end finish; `load_end` is when the last one did, i.e. when the system became empty.
3. **Scale-down:** wait until a snapshot taken after `load_end` shows the cluster back at min with the HPA
   wanting no more. The timeout is the scale-down window, plus one drain timeout, plus the margin.
4. **Export:** wait two scrape intervals, then save the in-system and holding series (`_prom.json`).
   Remove the autoscaler, so nothing changes the replica count between runs.

The run's record keeps milestones as seconds after load start, the delays, drain times, requests per
pod, the poller's call times and failures, and the wall-clock drift (a jump would only affect the
Prometheus split, since everything else is monotonic).

### Lines 311–324: printing one run

```python
# ---------------------------------------------------------------- the command

def _print_run(r: dict) -> None:
    d = r["delays_s"]

    def f(k: str) -> str:
        return "-" if d[k] is None else f"{d[k]:.1f}s"

    print(f"    up: decision {f('up_decision_s')} (signal {f('up_signal_s')}, sync {f('up_sync_s')}), "
          f"pod {f('up_actuation_s')}, startup {f('up_startup_s')} -> serving {f('up_reaction_s')}, "
          f"all {f('up_full_s')} (peak {r['milestones']['peak_desired']})")
    print(f"    down: decision {f('down_decision_s')}, delete {f('down_actuation_s')}, "
          f"back at min {f('down_total_s')}; drains {[round(x, 1) for x in r['drain_s'].values()]}"
          + ("" if r["back_to_min"] else "  WARNING: did not return to min_replicas"))
```
Two lines per run, scale-up and scale-down, with `-` for a delay that doesn't apply.

### Lines 327–371: `profile_reaction`

```python
def profile_reaction(cfg: Config) -> RunDir:
    """`pas profile reaction`: `runs` load steps per policy, in ABBA order; summary per policy."""
    rp = cfg.profiling.reaction
    unknown = [p for p in rp.policies if p not in HPA_POLICIES]
    if unknown:
        raise PasError(f"profiling.reaction.policies: {unknown} are not Kubernetes autoscalers "
                       f"(available: {', '.join(HPA_POLICIES)})")
    power = require_ac_power(cfg)
    delay = cfg.cluster.emulated_startup_delay_s
    condition = f"emulated_{delay:g}s" if delay else "laptop_startup"
    out = RunDir(cfg, "reaction", power=power)
    print(f"reaction profile: {rp.runs} runs x {rp.policies}, {rp.concurrency} requests for {rp.load_s:g}s, "
          f"condition={condition}, power={power}\nresults -> {out.path}")
    prompts = PromptFactory(server_url(cfg, "cluster"), get_backend(cfg), cfg.experiment.seed).make_many(
        rp.input_tokens, rp.concurrency)
    # ABBA: alternate the order each round, so slow drift of the machine hits both policies alike.
    order = [p for i in range(rp.runs) for p in (rp.policies if i % 2 == 0 else rp.policies[::-1])]
    runs = []
    with measurement_session():   # removes the autoscaler and restores the base config, even after a crash
        for i, policy in enumerate(order):
            pcfg = cfg.model_copy(update={"autoscaler": cfg.autoscaler.model_copy(update={"policy": policy})})
            print(f"  run {i + 1}/{len(order)}: {policy}")
            r = _one_run(pcfg, out, prompts, i)
            out.append_jsonl("runs.jsonl", r)
            _print_run(r)
            runs.append(r)

    summary = {}
    for policy in rp.policies:
        mine = [r for r in runs if r["policy"] == policy]
        summary[policy] = {
            "runs": len(mine),
            "peak_desired": sorted(r["milestones"]["peak_desired"] for r in mine),
            "delays_s": {k: summarize(r["delays_s"][k] for r in mine) for k in mine[0]["delays_s"]},
            "drain_s": summarize(x for r in mine for x in r["drain_s"].values()),
        }
    out.write_json("summary.json", summary)
    for policy, s in summary.items():
        print(f"\n{policy}: median and spread over {s['runs']} runs (peak desired {s['peak_desired']})")
        for k, v in s["delays_s"].items():
            print(f"  {k:18s} {fmt_summary(v)}")
        print(f"  {'drain':18s} {fmt_summary(s['drain_s'])}")
        path = update_profile(cfg, ["reaction", condition, policy], s, out.path)
    print(f"\nprofile updated: {path}")
    return out
```
- Policy names are checked first, before anything changes: `static` has no Kubernetes object to time.
- The condition label separates laptop startup (~2–3 s) from the emulated GPU-like startup; both kinds of
  results may exist side by side in the profile.
- **ABBA order** (keda, hpa_cpu, hpa_cpu, keda, …): slow drift of the machine during a session affects
  both policies alike.
- `measurement_session` restores the base config at the end, even after a crash. That removes the
  autoscaler too (`ops.restore_base_config`), so no HPA is left running.
- The summary per policy is the spread over runs of every delay, never one run; it is written to
  `summary.json` and to `profile["reaction"][condition][policy]`.

