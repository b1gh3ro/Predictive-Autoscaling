# SLOs, traces, replay and analysis

This page covers Stage 4: replaying recorded production traffic against a fixed
number of replicas, and comparing the replays. Read it in data-flow order:
`slo.py` (when a request is "too slow"), `trace.py` (which requests to send, and
when), `replay.py` (`pas replay`: send them and judge each one), `analysis.py`
(`pas analyze`: compare finished replays), and the Stage 4 measurement script.
The fixed-replica results are the baseline Stage 5's autoscalers must beat on
cost versus SLO attainment.

## `src/pas/slo.py`

**What it's for.** It decides, for one request, whether it met its
[SLO](00-index.md#concepts-explained-once-here-pages-link-back): a TTFT limit and
a TPOT limit. `SloModel` is the one place that defines "meets the SLO"; the
replayer judges each request with it, the capacity profiler uses it for its
verdicts, and `pas analyze` re-judges saved runs with it. In the project's
`scaled` mode the TTFT limit grows with prompt length, because on the laptop
CPU prefill alone already takes seconds for long prompts.

### Lines 1–19: Module docstring: two SLO modes

```python
"""SLOs (service-level objectives): when is a request "too slow"?

Two modes (configs/base.yaml, `slo.mode`):

  fixed   TTFT <= slo.ttft_ms and TPOT <= slo.tpot_ms for every request.
  scaled  TTFT <= slo.ttft_scale x (TTFT of the same prompt length on an idle
          replica), and TPOT <= slo.tpot_ms. Chosen for this project
          (NOTES.md, 2026-10-09): on the laptop CPU a 1024-token prompt takes
          ~4.7 s to process even with no other load, so a fixed 2 s target
          would call every long request a violation regardless of the
          autoscaler. A target relative to the unloaded latency measures what
          an autoscaler can actually influence: queueing and interference.
          Serving papers use the same idea ("SLO scale", e.g. DistServe).

The unloaded TTFT comes from the capacity profile: one point per request
shape (prompt length -> median TTFT at concurrency 1), fitted with a straight
line, idle_ttft(n) = a + b * n. On CPU, prefill time is close to linear in
prompt length, so a line fits well (checked in the tests against the profile).
"""
```

The docstring is the design rationale; the key point is that a scaled limit
measures what an autoscaler can change (queueing, interference), not the raw
speed of the hardware.

### Lines 21–24: Imports

```python
from __future__ import annotations

from pas.config import Config
from pas.util import PasError
```

Standard imports; `PasError` is the user-facing error type.

### Lines 27–40: `fit_line`: least squares

```python
def fit_line(points: list[tuple[float, float]]) -> tuple[float, float]:
    """Least-squares straight line y = a + b*x through the points. One point gives a flat line."""
    if not points:
        raise ValueError("no points to fit")
    if len(points) == 1:
        return points[0][1], 0.0
    n = len(points)
    mx = sum(x for x, _ in points) / n
    my = sum(y for _, y in points) / n
    sxx = sum((x - mx) ** 2 for x, _ in points)
    if sxx == 0:
        return my, 0.0
    b = sum((x - mx) * (y - my) for x, y in points) / sxx
    return my - b * mx, b
```

- Ordinary least squares, written out so the module needs no numpy.
- The two degenerate cases (one point, all x equal) return a flat line at the
  mean instead of dividing by zero. A profile with a single request shape still
  gives a usable, if crude, SLO.

### Lines 43–59: `SloModel`: limits as plain numbers

```python
class SloModel:
    """Per-request latency limits, built from the config (and, in scaled mode, measured idle latencies).

    It keeps only numbers, not the config, so the exact SLO a run was judged
    against can be saved with its results (describe) and rebuilt from them
    later (from_description), even after the config or the profile changed.
    """

    def __init__(self, cfg: Config, idle_ttft_points: list[tuple[float, float]] | None = None):
        self.mode = cfg.slo.mode
        self.tpot_limit_s = cfg.slo.tpot_ms / 1000
        self.ttft_scale = cfg.slo.ttft_scale
        self.fixed_ttft_s = cfg.slo.ttft_ms / 1000
        if self.mode == "scaled":
            if not idle_ttft_points:
                raise PasError("slo.mode=scaled needs idle TTFT measurements; run: uv run pas profile capacity")
            self.idle_a, self.idle_b = fit_line(idle_ttft_points)
```

- It copies the few numbers it needs out of the config instead of keeping the
  config. That is what makes `describe` / `from_description` possible: an SLO
  is fully defined by these numbers.
- Scaled mode without profile points fails at construction, with the command
  that fixes it, rather than later at the first judged request.
- The fitted line is stored as `idle_a` (seconds at zero tokens) and `idle_b`
  (seconds per prompt token).

### Lines 61–71: `from_profile`: the idle TTFT points

```python
    @classmethod
    def from_profile(cls, cfg: Config) -> SloModel:
        """Build from the capacity profile: (prompt tokens, median TTFT at concurrency 1) per shape."""
        from pas.profiling.store import load_profile

        if cfg.slo.mode != "scaled":
            return cls(cfg)
        mixes = load_profile(cfg).get("capacity", {}).get("mixes", {})
        points = [(m["input_tokens"], c["ttft_p50_s"]) for m in mixes.values()
                  for c in m["closed_loop"] if c["concurrency"] == 1 and "ttft_p50_s" in c]
        return cls(cfg, points)
```

- One point per request shape in the capacity profile: (prompt length, median
  TTFT at concurrency 1). Concurrency 1 is the "idle replica" case: no queueing,
  no sharing.
- The import is inside the function to avoid an import cycle with
  `profiling/store.py`.
- Fixed mode never reads the profile, so it works on a machine that has none.

### Lines 73–83: `from_description`: rebuild a saved SLO

```python
    @classmethod
    def from_description(cls, d: dict) -> SloModel:
        """Rebuild the SLO saved with a run (the output of describe)."""
        slo = cls.__new__(cls)
        slo.mode, slo.tpot_limit_s = d["mode"], d["tpot_limit_s"]
        if slo.mode == "scaled":
            slo.ttft_scale = d["ttft_scale"]
            slo.idle_a, slo.idle_b = d["idle_ttft_s"]["intercept"], d["idle_ttft_s"]["per_input_token"]
        else:
            slo.fixed_ttft_s = d["ttft_limit_s"]
        return slo
```

- The inverse of `describe` (below). `pas replay` writes `slo.json` with every
  run; `pas analyze` rebuilds the SLO from it, so each run is judged against
  the SLO it was measured under, even after the profile was re-measured or the
  config changed.
- `cls.__new__(cls)` makes an object without running `__init__` (which needs a
  config). Only the attributes the mode uses are set; `ttft_scale` and
  `fixed_ttft_s` are absent in the mode that doesn't use them.

### Lines 85–98: Idle TTFT and the TTFT limit

```python
    def idle_ttft_s(self, input_tokens: int) -> float:
        """Expected TTFT of a prompt of this length on an idle replica (scaled mode only).

        The line is fitted to the profiled prompt lengths (128-1024 tokens); for
        longer prompts (up to the 2048 clamp) it is an extrapolation.
        """
        if self.mode != "scaled":
            raise PasError("idle TTFT is only modelled in slo.mode=scaled")
        return self.idle_a + self.idle_b * input_tokens

    def ttft_limit_s(self, input_tokens: int) -> float:
        if self.mode == "scaled":
            return self.ttft_scale * self.idle_ttft_s(input_tokens)
        return self.fixed_ttft_s
```

`ttft_limit_s` is the only place the two modes differ: scale times idle TTFT,
or one fixed number. The docstring's caveat matters for long prompts: the trace
allows prompts up to 2048 tokens, but the profile only measured up to 1024, so
those limits rest on the line holding beyond its data (NOTES.md, Stage 4).

### Lines 100–114: `judge`: one request's verdict

```python
    def judge(self, input_tokens: int, ttft_s: float | None, tpot_s: float | None,
              completed: bool = True, ttft_scale: float = 1.0) -> dict[str, bool]:
        """Did one request meet its targets?

        A request that did not complete violates both, even if its first token
        arrived (it may have broken mid-stream, e.g. when its replica was
        removed). A missing TPOT on a completed request (1-token output: no
        gaps between tokens) is not judged. `ttft_scale` multiplies the TTFT
        limit (pas analyze uses it to correct for the machine's speed).
        """
        if not completed or ttft_s is None:
            return {"ttft_ok": False, "tpot_ok": False, "slo_ok": False}
        ttft_ok = ttft_s <= self.ttft_limit_s(input_tokens) * ttft_scale
        tpot_ok = tpot_s is None or tpot_s <= self.tpot_limit_s
        return {"ttft_ok": ttft_ok, "tpot_ok": tpot_ok, "slo_ok": ttft_ok and tpot_ok}
```

- A request that failed counts as a violation of everything. An earlier
  version let failed requests pass TPOT, which overstated TPOT attainment
  (NOTES.md, Stage 4, review fixes). For scale-down research this matters: a
  request cut off when its replica is removed must count against the policy.
- `ttft_scale` multiplies the limit. The replayer leaves it at 1; `pas analyze`
  passes 1 / (machine speed ratio) to correct for how fast the laptop ran that
  day, without a second copy of the judging logic.

### Lines 116–122: `describe`: the SLO as saved data

```python
    def describe(self) -> dict:
        """The SLO in effect, for saving next to results (from_description reads it back)."""
        if self.mode == "scaled":
            return {"mode": "scaled", "ttft_scale": self.ttft_scale,
                    "idle_ttft_s": {"intercept": self.idle_a, "per_input_token": self.idle_b},
                    "tpot_limit_s": self.tpot_limit_s}
        return {"mode": "fixed", "ttft_limit_s": self.fixed_ttft_s, "tpot_limit_s": self.tpot_limit_s}
```

The dict written to `slo.json`; its keys are exactly what `from_description`
reads back. Keep the two in step when adding a field.

## `src/pas/trace.py`

**What it's for.** It turns a window of the BurstGPT trace (real Azure OpenAI
traffic) into a replay schedule: a sorted list of requests, each with a send
time, prompt length and output length. `replay.py` sends that schedule;
`pas trace stats` prints `describe` for a window, which is how the default
window was chosen (NOTES.md, Stage 4, "Choosing a replay window").

### Lines 1–22: Module docstring: the trace and its transformations

```python
"""Workload traces: when real users sent requests, and how long those requests were.

A trace is a list of requests with a timestamp, a prompt length and an output
length, recorded from a production service. Replaying it reproduces that
service's load pattern, including its bursts, instead of the smooth load a
synthetic generator would produce.

BurstGPT (configs/base.yaml, `trace:`) is 61 days of an Azure OpenAI service:
CSV columns Timestamp (seconds since trace start), Model (ChatGPT / GPT-4),
Request tokens, Response tokens, Total tokens, Log Type. Its arrivals are
extremely bursty (inter-arrival coefficient of variation ~13, where a
Poisson process has 1; NOTES.md, Stage 4).

Transformations, applied in this order (all in `load_trace`):
  window        keep rows with window_start_s <= Timestamp < window_start_s + window_duration_s
  filters       skip failed requests (0 response tokens) and, optionally, other models
  sub-second    spread each request uniformly within its (whole-second) timestamp
  lengths       clamp to [1, max_input_tokens] and [1, max_output_tokens]
  compression   replay time = trace time / time_compression (2 = twice as fast, same burst shape)
  rate scaling  rate_scale < 1 drops requests at random; > 1 adds copies, each shifted by a random
                0..duplicate_jitter_s seconds so copies don't arrive at the identical instant
"""
```

The docstring lists every transformation; the settings live in
`configs/base.yaml` under `trace:`. Note the burstiness figure: a coefficient
of variation of ~13 is far from the Poisson arrivals of synthetic load tests,
which is the reason to replay a real trace at all.

### Lines 24–33: Imports

```python
from __future__ import annotations

import csv
import math
import random
from dataclasses import asdict, dataclass

from pas.config import REPO_ROOT, Config
from pas.stats import summarize
from pas.util import PasError
```

Standard library only, plus the shared `summarize` for percentiles.

### Lines 36–44: `TraceRequest`: one scheduled request

```python
@dataclass(frozen=True)
class TraceRequest:
    t: float              # send time in seconds from the start of the replay (after compression)
    input_tokens: int     # prompt length to send (after clamping)
    output_tokens: int    # output length to force (after clamping)
    trace_t: float        # the original Timestamp in the trace
    model: str            # model in the trace; metadata only (we always serve our own model)
    log_type: str
    copy: int = 0         # 0 = the original row; 1, 2, ... = copies added by rate_scale > 1
```

- `t` is what the replayer uses; `trace_t`, `model`, `log_type` and `copy` are
  carried along so each result record can be traced back to its trace row.
- `frozen=True`: a request can't be changed after loading, so the schedule
  that was described is the schedule that was sent.

### Lines 47–68: `load_trace`: open the window and filter

```python
def load_trace(cfg: Config) -> list[TraceRequest]:
    """The configured window of the trace, transformed as described in the module docstring."""
    tc = cfg.trace
    if tc.name != "burstgpt":
        raise PasError(f"unknown trace.name {tc.name!r} (available: burstgpt)")
    path = REPO_ROOT / tc.path
    if not path.exists():
        raise PasError(f"trace file missing: {path}\nrun: uv run pas fetch-trace")
    rng = random.Random(cfg.experiment.seed)   # seeded: the same config gives the same replay
    start, end = tc.window_start_s, tc.window_start_s + tc.window_duration_s
    out: list[TraceRequest] = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            ts = float(row["Timestamp"])
            if ts < start:
                continue
            if ts >= end:
                break   # the file is sorted by time, so nothing later can be inside the window
            if tc.skip_failed and int(row["Response tokens"]) == 0:
                continue
            if tc.models and row["Model"] not in tc.models:
                continue
```

- One random generator, seeded from `experiment.seed`, drives every random
  choice below. The same config therefore always yields the same schedule, so
  replays at different replica counts send identical load.
- `break` at the window's end relies on the CSV being sorted by time; it keeps
  loading a 20-minute window from a 61-day file fast.
- The order in the code is filters first, then the sub-second spread; the
  docstring lists them the other way round. The result is the same, since
  filters don't use the random generator.

### Lines 69–84: `load_trace`: spread, clamp, compress, copy

```python
            # BurstGPT timestamps are whole seconds, so about half the requests of a window
            # share their second with others. Sent as recorded, they'd arrive in perfect
            # sync, which no real users do; spread each one uniformly within its second.
            sent_at = ts + rng.random() if tc.spread_within_second else ts
            base = TraceRequest(
                t=(sent_at - start) / tc.time_compression,
                input_tokens=min(max(int(row["Request tokens"]), 1), tc.max_input_tokens),
                output_tokens=min(max(int(row["Response tokens"]), 1), tc.max_output_tokens),
                trace_t=ts, model=row["Model"], log_type=row["Log Type"])
            # rate_scale = 2.4 -> 2 copies always, a 3rd with probability 0.4; 0.3 -> kept with probability 0.3.
            copies = math.floor(tc.rate_scale) + (rng.random() < tc.rate_scale % 1)
            for k in range(copies):
                jitter = rng.uniform(0, tc.duplicate_jitter_s) if k else 0.0
                out.append(TraceRequest(**{**asdict(base), "t": base.t + jitter, "copy": k}))
    out.sort(key=lambda r: r.t)
    return out
```

- The sub-second spread exists because of a finding: about half the requests
  of the default window share their whole-second timestamp, and sending them in
  perfect sync inflated queueing at every replica count (NOTES.md, Stage 4,
  2026-10-11).
- Clamping to at least 1 token avoids zero-length prompts or outputs; the upper
  clamps keep requests inside the replica's KV cache (see `check_kv_capacity`
  in `replay.py`).
- Rate scaling keeps the trace's shape: fractional parts become a coin flip
  per row, so `rate_scale` is the expected number of copies. Copies are jittered
  so they don't arrive at the same instant as the original.
- The final sort is needed because jitter can move a copy past later rows.

### Lines 87–111: `describe`: what the replay will look like

```python
def describe(cfg: Config, requests: list[TraceRequest]) -> dict:
    """What this replay will look like: rate, burstiness, and request lengths."""
    duration = cfg.trace.window_duration_s / cfg.trace.time_compression
    if not requests:
        return {"requests": 0, "replay_duration_s": duration}
    times = [r.t for r in requests]
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
    # Sized by the last arrival, not the window: copies shifted by jitter may land just past its end.
    per_10s = [0] * (int(max(times) // 10) + 1)
    for t in times:
        per_10s[int(t // 10)] += 1
    mean_gap = sum(gaps) / len(gaps) if gaps else math.nan
    return {
        "requests": len(requests),
        "replay_duration_s": duration,
        "mean_rate_per_s": len(requests) / duration,
        # Peak load over 10-second windows: what an autoscaler has to absorb.
        "peak_rate_per_s_10s": max(per_10s) / 10,
        # Coefficient of variation of the gaps between arrivals: 1 for Poisson, much more for bursty traffic.
        "interarrival_cv": (summarize(gaps)["std"] / mean_gap) if len(gaps) > 1 else math.nan,
        "input_tokens": summarize(r.input_tokens for r in requests),
        "output_tokens": summarize(r.output_tokens for r in requests),
        "clamped_input": sum(r.input_tokens == cfg.trace.max_input_tokens for r in requests),
        "clamped_output": sum(r.output_tokens == cfg.trace.max_output_tokens for r in requests),
    }
```

- Rates use the replay duration (after compression), so they are the rates the
  servers will see.
- Peak rate over 10-second buckets is the number an autoscaler has to absorb;
  the mean hides it. The bucket list is sized from the last arrival because a
  jittered copy can land past the window's end (an earlier edge-case bug).
- `clamped_input` / `clamped_output` count how many requests the length limits
  changed, so a window where clamping distorts the mix is visible.

## `src/pas/replay.py`

**What it's for.** `pas replay` sends one trace window, open loop, to a fixed
number of replicas, judges every request against the SLO, and saves per-request
records plus a summary. `scripts/stage4/replay_fixed.py` calls it once per
replica count. `replay_summary` is also reused by `analysis.py`, so a saved run
and a re-analysed run are computed the same way.

### Lines 1–16: Module docstring: what one replay does

```python
"""Replay a trace window against a fixed number of replicas (Stage 4).

What one replay does:
  1. Deploy the config and scale to `autoscaler.params.static.replicas`
     (the "static" policy: no autoscaling yet; autoscalers arrive in Stage 5).
  2. Wait until every replica is Ready, scraped by Prometheus, and idle.
  3. Prepare one unique prompt per trace request, of exactly its recorded
     length (before the clock starts, so it doesn't disturb the replay).
  4. Send every request at its trace time (open loop), forcing its recorded
     output length.
  5. Judge each request against the SLO and record which pod served it.

Cost here is simple: N replicas held for the whole replay, so
replica-seconds = N x duration. With autoscaling (Stage 5) it becomes the
area under the "holding resources" curve.
"""
```

The cost note is the important design point: with a static replica count, cost
is simply N times the duration. Stage 5 will replace it with the area under the
[holding resources](00-index.md#concepts-explained-once-here-pages-link-back)
curve, which also counts replicas that are starting or draining.

### Lines 18–34: Imports

```python
from __future__ import annotations

import asyncio
from collections import Counter

from pas.backends import get_backend
from pas.config import Config, server_url
from pas.deploy.ops import prepare_replicas, require_healthy
from pas.loadgen import Planned, open_loop, step_summary, ttft_or_giveup
from pas.plugins import params
from pas.profiling.session import session_check
from pas.prompts import PromptFactory
from pas.results import RunDir, require_ac_power
from pas.slo import SloModel
from pas.stats import fmt_summary, summarize
from pas.trace import describe, load_trace
from pas.util import PasError
```

The replayer is glue: it reuses the load generator, prompt factory, session
check, results folder and SLO model rather than having its own versions.

### Lines 37–42: `replicas_for`: only the static policy

```python
def replicas_for(cfg: Config) -> int:
    """The replica count to replay with. Only the static policy exists so far (autoscalers: Stage 5)."""
    if cfg.autoscaler.policy != "static":
        raise PasError(f"autoscaler.policy={cfg.autoscaler.policy!r}: replays support only a fixed "
                       "replica count (policy static) so far")
    return params(cfg, "autoscaler").replicas
```

Autoscaling policies are refused loudly until Stage 5 implements them, so a
config that names one can't silently be replayed at a fixed count.

### Lines 45–53: `check_kv_capacity`: refuse configs that can't fit

```python
def check_kv_capacity(cfg: Config) -> None:
    """Each replica must fit max_concurrency requests of the largest allowed size at once;
    otherwise long requests fail or stall because of the KV-cache size, not the load."""
    backend = get_backend(cfg)
    need = backend.max_concurrency * (cfg.trace.max_input_tokens + cfg.trace.max_output_tokens)
    if backend.kv_capacity_tokens < need:
        raise PasError(f"KV cache too small: {backend.kv_capacity_tokens} token positions per replica, but "
                       f"{backend.max_concurrency} requests x ({cfg.trace.max_input_tokens} + "
                       f"{cfg.trace.max_output_tokens}) tokens may run at once ({need})")
```

- If every slot on a replica got a maximum-size request at once, the KV cache
  must hold them all; otherwise long requests fail for memory reasons and the
  replay would blame the load.
- Added after the first Stage 4 run, where 4 × (2048 + 512) tokens exceeded the
  8192-token cache (NOTES.md, Stage 4, 2026-10-11).

### Lines 56–81: `replay_summary`: one dict per replay

```python
def replay_summary(records: list[dict], replicas: int, max_lag_s: float) -> dict:
    """Everything one replay produced, in one dict: load, latency, SLO attainment, placement, cost."""
    n = len(records)
    # The replay's span, from the first send until the LAST request ended, successful or not
    # (step_summary's wall_s stops at the last successful one, which suits throughput, not cost).
    ends = [r["sent_mono"] + r["e2e_s"] for r in records if r.get("e2e_s") is not None]
    makespan = (max(ends) - min(r["sent_mono"] for r in records)) if ends else 0.0
    share = (lambda key: sum(r[key] for r in records) / n) if n else (lambda key: 0.0)
    return {
        **step_summary(records, max_lag_s),
        "replicas": replicas,
        # SLO attainment over ALL requests (a failed request counts as a violation).
        "slo_attainment": share("slo_ok"),
        "ttft_attainment": share("ttft_ok"),
        "tpot_attainment": share("tpot_ok"),
        "requests_per_pod": dict(sorted(Counter(r.get("served_by") or "unknown" for r in records if r["ok"]).items())),
        "timeouts": sum("Timeout" in (r.get("error") or "") for r in records),
        # The TTFT percentiles of step_summary cover successful requests only; this one counts
        # failures at their give-up time, so they can't vanish from the tail.
        "ttft_incl_failures_s": summarize(ttft_or_giveup(r) for r in records),
        "makespan_s": makespan,
        # Static policy: N replicas are held for the whole replay. (Deploying and settling
        # before the clock starts are not counted; they are the same for every replica count.)
        "replica_seconds": replicas * makespan,
        "goodput_req_per_s": share("slo_ok") * n / makespan if makespan else 0.0,   # requests meeting the SLO
    }
```

- `makespan` runs to the end of the last request of any outcome. An earlier
  version stopped at the last *successful* one, so trailing timeouts were free
  (NOTES.md, Stage 4, review fixes).
- Attainment shares are over all requests, failures included.
- `requests_per_pod` uses the pod identity each response carries; it shows
  whether the Service spread load evenly. Placement is what later scale-down
  work changes (which replica to remove).
- `ttft_incl_failures_s` counts a failed request at its give-up time, so a
  timeout can't vanish from the tail exactly when overload is worst.
- Goodput is requests meeting the SLO per second of makespan.

### Lines 84–99: `_print_summary`: console report

```python
def _print_summary(s: dict, session: dict | None) -> None:
    print(f"\n  requests        {s['ok']}/{s['requests']} ok" + (f", {s['errors']} errors" if s["errors"] else ""))
    print(f"  SLO attainment  {s['slo_attainment']:.1%}  (TTFT {s['ttft_attainment']:.1%}, "
          f"TPOT {s['tpot_attainment']:.1%})")
    if session:
        print(f"  machine         {session['ratio']:.0%} of the profile's reference throughput")
    if s["ok"]:
        print(f"  TTFT            {fmt_summary(s['ttft_s'], 1000, 'ms')}   p99 {s['ttft_s']['p99'] * 1000:.0f}ms"
              "  (successful requests)")
        print(f"  TTFT, all       {fmt_summary(s['ttft_incl_failures_s'], 1000, 'ms')}  "
              f"(failures counted at give-up time; {s['timeouts']} timeouts)")
        print(f"  TPOT            {fmt_summary(s['tpot_s'], 1000, 'ms')}")
    print(f"  cost            {s['replica_seconds']:.0f} replica-seconds; goodput {s['goodput_req_per_s']:.2f} req/s")
    print(f"  per pod         {s['requests_per_pod']}")
    if s["generator_lagging"]:
        print("  WARNING: the load generator fell behind the schedule; the trace was not replayed faithfully")
```

Prints the summary for the person watching. The generator-lag warning matters:
if the load generator fell behind, the server saw a smoother load than the
trace, and the run is not a faithful replay.

### Lines 102–124: `replay`: setup and checks

```python
def replay(cfg: Config, target: str, check: bool = False) -> RunDir:
    """`pas replay`: one trace window against a fixed replica count.

    check=True first re-measures the profile's reference point (session check)
    and saves it with the results, so each replay records how the machine was
    performing at that moment: the laptop varies ~30% between sessions
    (NOTES.md, Stage 3). With idle replicas, the one-request-at-a-time check
    behaves like the single replica the profile used.
    """
    power = require_ac_power(cfg)
    backend = get_backend(cfg)
    url = server_url(cfg, target)
    trace = load_trace(cfg)
    if not trace:
        raise PasError("the configured trace window holds no requests; check trace.window_start_s")
    slo = SloModel.from_profile(cfg)
    check_kv_capacity(cfg)
    if target == "cluster":
        replicas = replicas_for(cfg)
        prepare_replicas(cfg, replicas)
    else:
        replicas = 1
        require_healthy(cfg, url, "run: uv run pas serve")
```

- Every check that can fail runs before anything slow: AC power, trace window
  not empty, SLO buildable, KV cache large enough. Only then are replicas
  deployed and settled (`prepare_replicas`: Ready, scraped, idle).
- `target` is `cluster` (Kubernetes, N replicas) or a local server from
  `pas serve` (always one replica).

### Lines 126–135: `replay`: session check and saved context

```python
    session = session_check(cfg, url) if check else None
    out = RunDir(cfg, "replay", power=power)
    window = describe(cfg, trace)
    out.write_json("trace_window.json", window)
    out.write_json("slo.json", slo.describe())
    if session:
        out.write_json("session_check.json", session)
    print(f"replay: {window['requests']} requests over {window['replay_duration_s']:g} s "
          f"({window['mean_rate_per_s']:.2f} req/s, peak {window['peak_rate_per_s_10s']:.1f} req/s), "
          f"{replicas} replica(s) on {target}, power={power}\nresults -> {out.path}")
```

- The optional session check re-measures the profile's reference point first,
  because this laptop's speed varies ~30% between sessions (NOTES.md, Stage 3).
  `pas analyze` uses its ratio to correct SLO attainment.
- `slo.json` saves the exact SLO in effect; see `SloModel.from_description`.

### Lines 137–142: `replay`: prompts and plan

```python
    print("preparing prompts of exact token lengths ...")
    prompts = PromptFactory(url, backend, cfg.experiment.seed).make_each([r.input_tokens for r in trace])
    plan = [Planned(r.t, prompt, r.output_tokens,
                    tags={"trace_t": r.trace_t, "trace_model": r.model, "log_type": r.log_type, "copy": r.copy,
                          "input_tokens": r.input_tokens, "output_tokens": r.output_tokens})
            for r, prompt in zip(trace, prompts, strict=True)]
```

- Prompts of exact token lengths are made before the clock starts (making them
  calls the server's tokenizer), so preparation doesn't disturb the replay.
- Each request's trace metadata rides along as tags and ends up in its record.

### Lines 144–156: `replay`: send, judge, save

```python
    print("replaying ...")

    def judge_and_save(r: dict) -> None:
        # Called as each request ends: a crash mid-replay keeps everything measured so far.
        r.update(slo.judge(r["input_tokens"], r["ttft_s"], r["tpot_s"], completed=r["ok"]))
        out.append_jsonl("requests.jsonl", r)

    records = asyncio.run(open_loop(url, backend, plan, timeout_s=cfg.experiment.request_timeout_s,
                                       on_record=judge_and_save, replicas=replicas))
    summary = replay_summary(records, replicas, cfg.experiment.max_generator_lag_s)
    out.write_json("summary.json", summary)
    _print_summary(summary, session)
    return out
```

- `judge_and_save` runs as each request finishes, so a crash mid-replay keeps
  every record so far (one of the 2026-10-11 fixes).
- `open_loop` sends at the scheduled times regardless of how the servers keep
  up ([open loop](00-index.md#concepts-explained-once-here-pages-link-back)).
- The summary is computed from the records afterwards; `pas analyze` can
  recompute it the same way.

## `src/pas/analysis.py`

**What it's for.** `pas analyze <folders>` compares finished replays: one row
per run, a summary per replica count (with the spread between repeats), three
charts and a markdown table. It recomputes everything from the saved
per-request records and judges each run against its own saved SLO. It is how
the Stage 4 results (attainment and cost per replica count) are read.

### Lines 1–23: Module docstring: the two corrections

```python
"""Compare finished replays: one row per run, a summary per setting, and charts.

`pas analyze <results folders...>` reads the replay folders written by
`pas replay` (requests.jsonl, summary.json, session_check.json, config.yaml)
and recomputes everything from the per-request records, so the numbers never
depend on what a replay happened to print.

Two corrections it makes visible instead of hiding:

  Failed requests in the latency tail.  TTFT percentiles over successful
      requests look best exactly when overload is worst (timed-out requests
      vanish). Here a failed request counts with the time it was given up at,
      a lower bound on its TTFT.
  Machine speed.  The SLO's TTFT limits come from the capacity profile,
      measured on another day. If the session check says the machine now runs
      at 125% of the profile's speed, "5x the idle TTFT" must shrink by the
      same factor (1/1.25: 20% lower limits) to mean the same thing.
      Attainment is reported both as measured and with TTFT limits divided by
      the session ratio (the TPOT limit is a fixed number and not scaled).

Each run is judged against the SLO saved with it (slo.json), so a later
profile or config change never silently re-judges old runs.
"""
```

The machine-speed correction is approximate: it assumes TTFT scales with the
session check's throughput ratio. It is reported alongside the raw number, never
instead of it.

### Lines 25–38: Imports

```python
from __future__ import annotations

import json
import math
from collections import defaultdict
from pathlib import Path

import yaml

from pas.config import Config
from pas.loadgen import ttft_or_giveup
from pas.replay import replay_summary
from pas.slo import SloModel
from pas.util import PasError
```

Note the reuse of `replay_summary` and `ttft_or_giveup`: analysis computes the
same quantities with the same code as the replayer.

### Lines 40–43: Chart palette

```python
# Reference categorical palette (validated: CVD-safe on a light surface; the two
# low-contrast slots get direct labels and the runs table carries every value).
SERIES = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100"]
SURFACE, INK, INK_2, GRID = "#fcfcfb", "#0b0b0b", "#52514e", "#e6e5e1"
```

Fixed colors for all charts, chosen to stay distinguishable for colour-blind
readers; the table carries every value as text as well.

### Lines 46–58: `load_run`: one replay folder

```python
def load_run(path: Path) -> dict:
    """One replay folder -> its config, summary, SLO, session check and per-request records."""
    if not (path / "requests.jsonl").exists():
        raise PasError(f"{path} is not a replay results folder (no requests.jsonl)")
    session = path / "session_check.json"
    return {
        "name": path.name,
        "config": yaml.safe_load((path / "config.yaml").read_text()),
        "summary": json.loads((path / "summary.json").read_text()),
        "slo": SloModel.from_description(json.loads((path / "slo.json").read_text())),
        "session": json.loads(session.read_text()) if session.exists() else None,
        "records": [json.loads(line) for line in (path / "requests.jsonl").read_text().splitlines()],
    }
```

- `slo` is rebuilt from the run's own `slo.json`, not from today's config.
- The session check is optional (`pas replay` without `--session-check`
  writes none); later code treats a missing one as "not adjusted".

### Lines 61–66: `_attainment`: re-judge every request

```python
def _attainment(records: list[dict], slo: SloModel, ttft_scale: float = 1.0) -> float:
    """Fraction of all requests meeting the SLO, with TTFT limits multiplied by ttft_scale."""
    if not records:
        return math.nan
    return sum(slo.judge(r["input_tokens"], r["ttft_s"], r["tpot_s"], completed=r["ok"],
                         ttft_scale=ttft_scale)["slo_ok"] for r in records) / len(records)
```

Re-judges from the raw TTFT and TPOT, so attainment can be recomputed under a
different `ttft_scale` without re-running anything.

### Lines 69–98: `run_row`: one row per run

```python
def run_row(run: dict, max_lag_s: float) -> dict:
    """The numbers that describe one replay, recomputed from its per-request records with the
    same replay_summary the replayer uses (summaries saved by older code may lack fields)."""
    recs, slo = run["records"], run["slo"]
    s = replay_summary(recs, run["summary"]["replicas"], max_lag_s)
    ttft_all = s["ttft_incl_failures_s"]
    tpot = s["tpot_s"]
    ratio = run["session"]["ratio"] if run["session"] else None
    pods = s["requests_per_pod"]
    return {
        "run": run["name"],
        "replicas": s["replicas"],
        "machine_ratio": ratio,
        "requests": len(recs),
        "failed": sum(not r["ok"] for r in recs),
        "timeouts": s["timeouts"],
        "slo_attainment": _attainment(recs, slo),
        # Same, with TTFT limits tightened (or loosened) by the machine's speed today.
        "slo_attainment_machine_adjusted": _attainment(recs, slo, 1 / ratio) if ratio else None,
        "ttft_p50_s": ttft_all.get("p50"), "ttft_p95_s": ttft_all.get("p95"), "ttft_p99_s": ttft_all.get("p99"),
        "tpot_p50_s": tpot.get("p50"), "tpot_p95_s": tpot.get("p95"),
        "replica_seconds": s["replica_seconds"],
        "goodput_req_per_s": s["goodput_req_per_s"],
        # Placement balance: the busiest pod's requests / an even share (1.0 = perfectly even).
        # Against an even share, not the least-busy pod: a pod that served nothing doesn't
        # appear in requests_per_pod at all, and must still count as imbalance.
        "pod_imbalance": max(pods.values()) / (sum(pods.values()) / s["replicas"]) if pods else None,
        "lag_p95_s": s["lag_s"].get("p95"),
        "generator_lagging": s["generator_lagging"],
    }
```

- The machine-adjusted attainment passes `1 / ratio`: a faster machine than the
  profile (ratio > 1) gets tighter TTFT limits.
- TTFT percentiles come from `ttft_incl_failures_s`, so the table never shows
  a flattering tail.
- `pod_imbalance` is the busiest pod's successful requests divided by an even
  share (successes / replicas): 1.0 is perfectly even. Dividing by the quietest
  pod instead would miss a pod that served nothing, since such a pod never
  appears in `requests_per_pod`.

### Lines 101–104: `_mean`: average what exists

```python
def _mean(values) -> float | None:
    """Mean of the values that exist (None = not measured, e.g. no session check); None if none do."""
    vals = [v for v in values if v is not None and not (isinstance(v, float) and math.isnan(v))]
    return sum(vals) / len(vals) if vals else None
```

Skips `None` (not measured) and NaN, so a run without a session check doesn't
turn a group's mean into nothing.

### Lines 107–125: `by_setting`: group by replica count

```python
def by_setting(rows: list[dict], key: str = "replicas") -> list[dict]:
    """Group runs by a setting: mean of each metric, and the spread (max - min) of SLO attainment."""
    groups: dict = defaultdict(list)
    for r in rows:
        groups[r[key]].append(r)
    out = []
    for value, rs in sorted(groups.items()):
        att = [r["slo_attainment"] for r in rs]
        out.append({
            key: value, "runs": len(rs),
            "slo_attainment_mean": _mean(att),
            "slo_attainment_spread": max(att) - min(att),   # e.g. the two ABBA passes
            "slo_attainment_machine_adjusted_mean": _mean(r["slo_attainment_machine_adjusted"] for r in rs),
            "machine_ratio_mean": _mean(r["machine_ratio"] for r in rs),
            "replica_seconds_mean": _mean(r["replica_seconds"] for r in rs),
            "ttft_p95_s_mean": _mean(r["ttft_p95_s"] for r in rs),
            "timeouts_total": sum(r["timeouts"] for r in rs),
        })
    return out
```

- Means per replica count, plus the spread (max − min) of SLO attainment. With
  the ABBA order each count has an early and a late run, so the spread shows how
  much the machine drifted (CLAUDE.md: report spread, not just a mean).
- `key` is a parameter so later experiments can group by another setting.

### Lines 128–139: `_style`: shared chart look

```python
def _style(ax, title: str, xlabel: str, ylabel: str) -> None:
    ax.set_facecolor(SURFACE)
    ax.set_title(title, loc="left", color=INK, fontsize=11)
    ax.set_xlabel(xlabel, color=INK_2)
    ax.set_ylabel(ylabel, color=INK_2)
    ax.tick_params(colors=INK_2)
    ax.grid(color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
```

Cosmetic: same background, grid and muted axes on every chart.

### Lines 142–159: `plot`: setup

```python
def plot(runs: list[dict], rows: list[dict], out_dir: Path) -> list[Path]:
    """Three PNG charts. Light mode only: they go into the lab notebook and the repo."""
    import matplotlib

    matplotlib.use("Agg")   # draw to files, no window
    import matplotlib.pyplot as plt

    paths = []
    counts = sorted({r["replicas"] for r in rows})

    def new_chart():
        return plt.subplots(figsize=(6, 3.6), facecolor=SURFACE)

    def save(fig, name: str) -> None:
        fig.tight_layout()
        paths.append(out_dir / name)
        fig.savefig(paths[-1], dpi=150)
        plt.close(fig)
```

- matplotlib is imported inside the function, and with the `Agg` backend, so
  the rest of `pas` loads fast and works without a display.
- `new_chart` and `save` keep the three charts consistent.

### Lines 161–173: Chart 1: attainment per replica count

```python
    # 1. SLO attainment per replica count, one dot per run.
    fig, ax = new_chart()
    for r in rows:
        ax.scatter(r["replicas"], 100 * r["slo_attainment"], s=64, color=SERIES[0], zorder=3,
                   edgecolors=SURFACE, linewidths=2)
    for g in by_setting(rows):
        ax.annotate(f"{100 * g['slo_attainment_mean']:.0f}%", (g["replicas"], 100 * g["slo_attainment_mean"]),
                    textcoords="offset points", xytext=(10, 0), va="center", color=INK, fontsize=9)
    ax.set_xticks(counts)
    ax.set_xlim(counts[0] - 0.5, counts[-1] + 0.5)   # keep the outer dots off the plot edge
    ax.set_ylim(0, 105)
    _style(ax, "SLO attainment by replica count (one dot per run)", "replicas", "requests meeting the SLO (%)")
    save(fig, "slo_attainment.png")
```

One dot per run, labelled with the group mean: repeats are visible as separate
dots rather than averaged away.

### Lines 175–185: Chart 2: cost vs attainment

```python
    # 2. Cost vs SLO attainment: what each replica count buys.
    fig, ax = new_chart()
    for r in rows:
        ax.scatter(r["replica_seconds"], 100 * r["slo_attainment"], s=64, color=SERIES[0], zorder=3,
                   edgecolors=SURFACE, linewidths=2)
    for g in by_setting(rows):   # one label per replica count (its runs overlap), at their mean
        ax.annotate(f"{g['replicas']}", (g["replica_seconds_mean"], 100 * g["slo_attainment_mean"]),
                    textcoords="offset points", xytext=(8, -3), color=INK, fontsize=9)
    ax.set_ylim(0, 105)
    _style(ax, "Cost vs SLO attainment (labels: replicas)", "cost (replica-seconds)", "requests meeting the SLO (%)")
    save(fig, "cost_vs_slo.png")
```

The trade-off the whole project is about: what attainment each cost buys. Repeat
runs of one count overlap, so the count label is placed once, at their mean. An
autoscaler's runs will later go on the same axes; a good one sits above and to
the left of the static points.

### Lines 187–206: Chart 3: TTFT distribution

```python
    # 3. TTFT distribution per replica count, failures counted at their give-up time.
    # One color per replica count; the palette has 4, and a 5th hue would not be
    # distinguishable, so further counts are left out of this chart (with a warning).
    if len(counts) > len(SERIES):
        print(f"note: TTFT chart shows the first {len(SERIES)} replica counts only; the table has all")
    fig, ax = new_chart()
    for i, n in enumerate(counts[:len(SERIES)]):
        vals = sorted(v for run in runs if run["summary"]["replicas"] == n
                      for v in map(ttft_or_giveup, run["records"]) if v is not None)
        if not vals:
            continue
        ys = [(k + 1) / len(vals) for k in range(len(vals))]
        # Identity comes from the legend (curves often cross near the middle, where direct labels collide).
        ax.step(vals, ys, where="post", color=SERIES[i], linewidth=2, label=f"{n} replica{'s' * (n > 1)}")
    ax.set_xscale("log")
    ax.set_ylim(0, 1.02)
    ax.legend(frameon=False, labelcolor=INK, fontsize=9, loc="upper left")   # curves crowd the lower right
    _style(ax, "Time to first token (failures at give-up time)", "TTFT (s, log scale)", "fraction of requests")
    save(fig, "ttft_cdf.png")
    return paths
```

- An empirical CDF per replica count, pooled over its runs, with failures at
  their give-up time.
- Log scale on TTFT because the values span from sub-second to timeouts.

### Lines 209–226: `_fmt` and `table`: the markdown table

```python
def _fmt(v, pct: bool = False) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "-"
    if pct:
        return f"{100 * v:.1f}%"
    return f"{v:.3g}" if isinstance(v, float) else str(v)


def table(rows: list[dict]) -> str:
    """Markdown table of the runs (the accessible form of the charts)."""
    cols = [("run", "run", False), ("replicas", "replicas", False), ("machine", "machine_ratio", True),
            ("SLO", "slo_attainment", True), ("SLO adj.", "slo_attainment_machine_adjusted", True),
            ("TTFT p50 s", "ttft_p50_s", False), ("p95", "ttft_p95_s", False), ("p99", "ttft_p99_s", False),
            ("TPOT p95 s", "tpot_p95_s", False), ("timeouts", "timeouts", False),
            ("replica-s", "replica_seconds", False), ("pod imbalance", "pod_imbalance", False)]
    lines = ["| " + " | ".join(c[0] for c in cols) + " |", "|" + "---|" * len(cols)]
    lines += ["| " + " | ".join(_fmt(r[k], pct) for _, k, pct in cols) + " |" for r in rows]
    return "\n".join(lines)
```

`_fmt` shows missing values as `-`; `table` builds the same columns for the
console and the README. The table is the accessible form of the charts.

### Lines 229–250: `analyze`: the command

```python
def analyze(cfg: Config, paths: list[Path]) -> Path:
    """`pas analyze`: tables and charts for the given replay folders."""
    from pas.results import RunDir

    if not paths:
        raise PasError("give one or more replay results folders, e.g. results/*_replay_stage4")
    runs = [load_run(p) for p in sorted(paths)]
    rows = [run_row(r, cfg.experiment.max_generator_lag_s) for r in runs]
    groups = by_setting(rows)
    out = RunDir(cfg, "analysis")
    out.write_json("runs.json", rows)
    out.write_json("by_replicas.json", groups)
    charts = plot(runs, rows, out.path)
    slos = {json.dumps(r["slo"].describe(), sort_keys=True) for r in runs}
    if len(slos) > 1:
        print(f"note: these runs were judged against {len(slos)} different SLOs (see each run's slo.json)")
    (out.path / "README.md").write_text(
        f"# Analysis of {len(runs)} replays\n\nSLO: {'; '.join(sorted(slos))}\n\n"
        + table(rows) + "\n\n" + "\n".join(f"![{c.stem}]({c.name})" for c in charts) + "\n")
    print(table(rows))
    print(f"\nresults -> {out.path}")
    return out.path
```

- Inputs are sorted so the output order doesn't depend on shell globbing.
- Results go into their own `RunDir`, like every other command, so an
  analysis is saved with its config and environment.
- If the runs were judged against different SLOs, it says so and lists them
  all in the README, rather than mixing them silently.

## `scripts/stage4/replay_fixed.py`

**What it's for.** The Stage 4 measurement: replays the default trace window
at 1, 2, 3 and 4 fixed replicas in one session, each with a session check. Its
output folders are what `pas analyze` compares.

### Lines 1–14: Docstring: ABBA order and run conditions

```python
"""Stage 4 measurement: replay the default trace window against 1, 2, 3 and 4 fixed replicas, in one session.

Order 1, 2, 3, 4, 4, 3, 2, 1 ("ABBA"): every replica count runs once early and
once late in the session, so a slow steady drift of the machine (heat,
background load) affects all counts alike instead of looking like an effect of
the replica count. Every replay first re-measures the profile's reference point
(session check), so each result also records how fast the machine was at that
moment: this laptop varies ~30% between sessions (NOTES.md, Stage 3).

Takes about 3 hours (8 replays of ~20 min plus checks): run it overnight,
plugged in, Windows power mode "Best performance", nothing else running.

Usage (cluster up):  uv run python scripts/stage4/replay_fixed.py
"""
```

The ABBA order is the main design choice: each count runs once early and once
late, so slow drift (heat, background load) averages out across counts instead
of looking like a replica-count effect. Its spread is reported by `by_setting`.

### Lines 16–27: The loop

```python
from pas.config import load_config
from pas.deploy.ops import measurement_session
from pas.replay import replay

COUNTS = [1, 2, 3, 4]               # 4 x 4 CPUs is all the laptop can host
ORDER = COUNTS + COUNTS[::-1]       # ABBA: 1, 2, 3, 4, 4, 3, 2, 1

with measurement_session():
    for i, n in enumerate(ORDER, 1):
        print(f"\n=== [{i}/{len(ORDER)}] replay with {n} replica(s) ===")
        cfg = load_config(sets=["experiment.name=stage4", f"autoscaler.params.static.replicas={n}"])
        replay(cfg, "cluster", check=True)
```

- `measurement_session()` line-buffers the output (so an overnight log shows
  progress) and restores the base config afterwards, even after a crash, so 4
  replicas aren't left holding 16 CPUs.
- The config is reloaded per replay with `--set`-style overrides, so each
  run's saved `config.yaml` records its own replica count.
- Four replicas of 4 CPUs each fill the laptop; they also share its memory
  bandwidth, so more replicas need not mean proportionally more throughput.

## `scripts/stage4/server_side.py`

**What it's for.** The replayer only sees the client side. This script asks Prometheus what the servers did
during each finished replay: average CPU cores per pod, and tokens processed. Those numbers back two Stage 4
findings (NOTES.md): more replicas added little capacity, and some prompt processing went to requests that
were later given up. It writes `server_side.json` next to each replay's data, so the numbers are traceable
instead of read off a dashboard by hand.

### Lines 1–15: docstring

```python
"""Server-side view of finished replays: CPU used per pod and tokens the servers processed.

The replayer measures on the client side. This script asks Prometheus what the
servers themselves did during each replay, which answers two questions the
client can't (NOTES.md, Stage 4 results):
  - Did more replicas use more CPU? (average cores per pod over the replay)
  - How much work went to requests whose client gave up? (server token counters
    vs the tokens of successful requests)

Prometheus keeps data for 3 days (`retention` in deploy/monitoring.py), so run
this soon after a measurement. Writes server_side.json into each replay folder
and prints one line per replay.

Usage (cluster up):  uv run python scripts/stage4/server_side.py results/*_replay_stage4
"""
```

Prometheus keeps only 3 days of data, so this has to run soon after a measurement.

### Lines 17–31: imports and the queries' building blocks

```python
import json
import sys
from pathlib import Path

from pas.backends import get_backend
from pas.backends.base import Metric
from pas.config import load_config
from pas.deploy.manifests import SERVER_CONTAINER
from pas.prom import Prometheus, namespace_selector

cfg = load_config()
prom = Prometheus(cfg)
sel = namespace_selector(cfg)
m = get_backend(cfg).metric_map
gen, prompt = m[Metric.GENERATION_TOKENS_TOTAL], m[Metric.PROMPT_TOKENS_TOTAL]
```

Metric names come from the backend and the container name from `manifests`, so the queries follow the
config like the dashboard does.

### Lines 33–57: one replay at a time

```python
for folder in map(Path, sys.argv[1:]):
    recs = [json.loads(line) for line in (folder / "requests.jsonl").read_text().splitlines()]
    ok = [r for r in recs if r["ok"]]
    # The replay's span in wall-clock time (Prometheus' clock): first send to last end.
    start = min(r["sent_at"] for r in recs)
    end = max(r["sent_at"] + (r["e2e_s"] or 0) for r in recs)
    span = f"{round(end - start)}s"
    at = end + 2 * cfg.cluster.scrape_interval_s   # let the last scrapes land
    cores = prom.query_by(f'sum by (pod) (increase(container_cpu_usage_seconds_total{{{sel},container="{SERVER_CONTAINER}"}}[{span}]))',
                          "pod", at)
    out = {
        "span_s": end - start,
        "cpu_cores_per_pod": {p: v / (end - start) for p, v in sorted(cores.items())},   # average over the replay
        "server_generated_tokens": prom.query_scalar(f"sum(increase({gen}{{{sel}}}[{span}]))", at),
        "server_prompt_tokens": prom.query_scalar(f"sum(increase({prompt}{{{sel}}}[{span}]))", at),
        "client_received_tokens": sum(r["completion_tokens"] for r in ok),
        "client_ok_prompt_tokens": sum(r["prompt_tokens"] for r in ok),
        "queries_evaluated_at": at,
    }
    (folder / "server_side.json").write_text(json.dumps(out, indent=2) + "\n")
    cpu = out["cpu_cores_per_pod"]
    print(f"{folder.name}: {len(cpu)} pod(s), {sum(cpu.values()):.2f} cores total "
          f"({', '.join(f'{v:.2f}' for v in cpu.values())}); generated {out['server_generated_tokens']:.0f} "
          f"(client got {out['client_received_tokens']}); prompt {out['server_prompt_tokens']:.0f} "
          f"(of successful requests {out['client_ok_prompt_tokens']})")
```

- The span is taken from the requests' **wall-clock** send times (`sent_at`), because Prometheus timestamps
  are wall-clock too.
- Queries are evaluated as of the span's end plus two scrape intervals (`at`), so the last scrapes are in.
- `increase(...[span])` over the CPU counter, divided by the span, is the average number of cores used:
  an average over the whole replay, not a snapshot.
- Comparing `server_generated_tokens` with what clients received shows whether the server keeps generating
  for clients that gave up; comparing prompt tokens with those of *successful* requests shows how much
  prefill went to requests that were given up.
