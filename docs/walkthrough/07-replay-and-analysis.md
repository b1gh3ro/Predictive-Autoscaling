# SLOs, traces, replay and analysis

This page covers replaying recorded production traffic against the real cluster,
with a fixed number of replicas (Stage 4) or under an autoscaling policy, and
comparing the replays. Read it in data-flow order:
`slo.py` (when a request is "too slow"), `trace.py` (which requests to send, and
when), `replay.py` (`pas replay`: send them and judge each one), `analysis.py`
(`pas analyze`: compare finished replays), and the Stage 4 measurement script.
The fixed-replica results are the baseline any autoscaler must beat on cost
versus SLO attainment. `trace.py` also loads whole days of the trace as arrays
for the simulator and the forecaster (pages 11 and 12).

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
window was chosen (NOTES.md, Stage 4, "Choosing a replay window"). A second
loader, `load_workload`, returns the same kind of schedule as numpy arrays for
whole days at a time; the simulator and the forecaster (pages 11 and 12) use it.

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

### Lines 24–35: Imports

```python
from __future__ import annotations

import csv
import math
import random
from dataclasses import asdict, dataclass

import numpy as np

from pas.config import REPO_ROOT, Config
from pas.stats import summarize
from pas.util import PasError
```

The standard library and the shared `summarize` for percentiles serve the replay schedule (`load_trace`). `numpy` serves the second half of the file, `Workload`: whole days of the trace as arrays, for the simulator and the forecaster.

### Lines 38–46: `TraceRequest`: one scheduled request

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

### Lines 49–70: `load_trace`: open the window and filter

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

### Lines 71–86: `load_trace`: spread, clamp, compress, copy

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

### Lines 89–113: `describe`: what the replay will look like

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

### Lines 116–129: `Workload`: many requests as arrays

```python
# ---------------------------------------------------------------- whole days, as arrays (simulator, forecaster)

@dataclass(frozen=True)
class Workload:
    """Many requests as three aligned numpy arrays, sorted by time: the simulator and the
    forecaster handle days of traffic (millions of requests), too many for one object each."""

    t: np.ndarray               # arrival time in seconds from the start of the window
    input_tokens: np.ndarray
    output_tokens: np.ndarray
    duration_s: float           # length of the window (the last arrival may be earlier)

    def __len__(self) -> int:
        return len(self.t)
```

- `load_trace` above returns one Python object per request, which is right for a 20-minute replay of a few hundred requests. The simulator and the forecaster work on whole days: `forecast.train_days` is 40 days. One object per request would be slow and use a lot of memory, so `Workload` holds three numpy arrays instead: element `i` of each array belongs to request `i` ("aligned"), and the requests are sorted by arrival time.
- With arrays, a question about all requests is one operation on a whole column (for example "how many had arrived by each scrape time", in `forecast.offline_grid`) instead of a Python loop.
- `duration_s` is kept separately because the last request may arrive well before the window ends; rates and replica-hours must be computed over the whole window, quiet end included.
- `__len__` makes `len(workload)` the number of requests.

### Lines 132–149: `_trace_columns`: read the file once, then cache it

```python
def _trace_columns(path) -> dict[str, np.ndarray]:
    """The whole trace file as arrays. Parsing 1.4 million CSV rows takes seconds, so the
    result is cached next to the file (rebuilt whenever the CSV is newer than the cache)."""
    cache = path.with_suffix(".npz")
    if cache.exists() and cache.stat().st_mtime >= path.stat().st_mtime:
        with np.load(cache) as z:
            return dict(z)
    ts, tokens_in, tokens_out, model = [], [], [], []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            ts.append(float(row["Timestamp"]))
            tokens_in.append(int(row["Request tokens"]))
            tokens_out.append(int(row["Response tokens"]))
            model.append(row["Model"])
    cols = {"t": np.array(ts), "input_tokens": np.array(tokens_in), "output_tokens": np.array(tokens_out),
            "model": np.array(model)}
    np.savez(cache, **cols)
    return cols
```

- Reads the *whole* trace file into four arrays (time, prompt tokens, output tokens, model name), with no filtering: the window and the filters are applied later, so one cache serves every window.
- A cache is a saved copy of a result that is slow to compute. Parsing 1.4 million CSV rows takes seconds and a benchmark does it in every worker process, so the arrays are saved next to the CSV as `.npz` (numpy's file format for several arrays) and loaded from there next time.
- A cache must never be staler than its source. The check is the files' modification times: the cache is used only if it is at least as new as the CSV; after a new download it is rebuilt.

### Lines 152–188: `load_workload`: a window of the trace as arrays

```python
def load_workload(cfg: Config, start_s: float | None = None, duration_s: float | None = None) -> Workload:
    """A window of the trace as arrays, with the transformations of `load_trace` in the same order.

    The window defaults to the configured one; the forecaster passes whole days
    instead. Random choices (sub-second spread, rate scaling) come from numpy's
    generator, seeded like load_trace's, so the two functions agree on which
    requests exist only when nothing is random (tests/test_trace.py); with
    randomness they agree statistically, not request by request.
    """
    tc = cfg.trace
    if tc.name != "burstgpt":
        raise PasError(f"unknown trace.name {tc.name!r} (available: burstgpt)")
    path = REPO_ROOT / tc.path
    if not path.exists():
        raise PasError(f"trace file missing: {path}\nrun: uv run pas fetch-trace")
    start = tc.window_start_s if start_s is None else start_s
    duration = tc.window_duration_s if duration_s is None else duration_s
    cols = _trace_columns(path)
    keep = (cols["t"] >= start) & (cols["t"] < start + duration)
    if tc.skip_failed:
        keep &= cols["output_tokens"] > 0
    if tc.models:
        keep &= np.isin(cols["model"], tc.models)
    rng = np.random.default_rng(cfg.experiment.seed)
    t = cols["t"][keep] - start
    if tc.spread_within_second:
        t = t + rng.random(len(t))
    tokens_in = np.clip(cols["input_tokens"][keep], 1, tc.max_input_tokens)
    tokens_out = np.clip(cols["output_tokens"][keep], 1, tc.max_output_tokens)
    t = t / tc.time_compression
    # rate_scale 2.4 -> every request twice, and a third copy with probability 0.4.
    copies = math.floor(tc.rate_scale) + (rng.random(len(t)) < tc.rate_scale % 1)
    which = np.repeat(np.arange(len(t)), copies)
    first = np.r_[True, which[1:] != which[:-1]] if len(which) else np.zeros(0, bool)
    t = t[which] + np.where(first, 0.0, rng.uniform(0, tc.duplicate_jitter_s, len(which)))
    order = np.argsort(t, kind="stable")
    return Workload(t[order], tokens_in[which][order], tokens_out[which][order], duration / tc.time_compression)
```

The same transformations as `load_trace`, in the same order, written for arrays:

- **Window.** `start_s` and `duration_s` default to the configured replay window. The forecaster and the benchmark pass whole days instead (`forecast.train_days`, `forecast.test_days`), in seconds from the start of the trace.
- **Filter.** `keep` is a boolean array, one entry per row of the file: inside the window, and (if configured) not a failed request and one of the wanted models. `cols["t"][keep]` then selects those rows. `&=` narrows `keep` with a further condition.
- **Spread, clamp, compress.** As in `load_trace`: a random fraction of a second is added to each whole-second timestamp, lengths are limited to the configured maxima with `np.clip`, and times are divided by `time_compression`.
- **Rate scaling.** `copies` is how many times each request appears: the whole part of `rate_scale`, plus one more with probability equal to its fractional part. `np.repeat(np.arange(n), copies)` lists each request's index that many times, so `which` maps every output row to its original request. `first` marks the first copy of each request (its index differs from the previous row's); only the later copies get a random delay of up to `duplicate_jitter_s`.
- **Sort.** `argsort` gives the order that sorts the times; applying it to all three arrays keeps them aligned. `kind="stable"` keeps requests with equal times in their original order, as `load_trace`'s sort does.
- **Randomness differs from `load_trace`.** Both are seeded with `experiment.seed`, but numpy's generator and Python's `random` produce different numbers, and they are drawn in a different order. So the two functions return exactly the same requests only when nothing is random (no sub-second spread, a whole-number `rate_scale`, no jitter), which `tests/test_trace.py` checks. With randomness they produce the same *kind* of traffic, not the same requests. This is acceptable because the two are not mixed: real replays use `load_trace`; the simulator and the forecaster's training both use `load_workload`.
- `Workload` drops the per-request metadata that `TraceRequest` carries (model, log type, copy number): the simulator needs only time and lengths.

## `src/pas/replay.py`

**What it's for.** `pas replay` sends one trace window, open loop, to the real
cluster under the configured autoscaling policy: a fixed number of replicas
(`static`), one of Kubernetes' autoscalers (`keda`, `hpa_cpu`), or our own
controller (`predictive`, `ewma_ucb`). It judges every request against the SLO
and saves per-request records plus a summary. `scripts/stage4/replay_fixed.py`
calls it once per replica count. `replay_summary` is also reused by
`analysis.py`, so a saved run and a re-analysed run are computed the same way.

### Lines 1–20: Module docstring: what one replay does

```python
"""Replay a trace window against the real cluster, under the configured autoscaling policy.

What one replay does:
  1. Deploy the config. Policy static: scale to `autoscaler.params.static.replicas`.
     Any other policy: start at `cluster.min_replicas` and switch the autoscaler on,
     either Kubernetes' own (keda, hpa_cpu: an HPA object) or ours (predictive,
     ewma_ucb: controller.py, a thread in this process).
  2. Wait until every replica is Ready, scraped by Prometheus, and idle.
  3. Prepare one unique prompt per trace request, of exactly its recorded
     length (before the clock starts, so it doesn't disturb the replay).
  4. Send every request at its trace time (open loop), forcing its recorded
     output length.
  5. Judge each request against the SLO and record which pod served it.

Cost: with a fixed count, N replicas are held for the whole replay, so
replica-seconds = N x duration. With an autoscaler it is the area under the
"pods that exist" curve (starting, serving and draining pods all hold their
CPUs), read from the cluster once per second during the replay and for the
policy's `tail_s` after it, while the autoscaler still holds extra replicas.
"""
```

- Step 1 is where the policies differ. A static run scales to its count and
  nothing changes afterwards. Any other run starts at `cluster.min_replicas`
  and lets an autoscaler change the count while the trace is sent. Kubernetes'
  autoscalers are objects inside the cluster (an HPA). Ours is a thread inside
  the `pas replay` process that decides every few seconds and runs
  `kubectl scale` (`controller.py`, page 11).
- The cost note is the important design point. With a fixed count, cost is N
  times the duration. With an autoscaler the count changes, so cost is the area
  under the curve of pods that exist over time: a pod that is starting or
  draining serves nothing but still
  [holds resources](00-index.md#concepts-explained-once-here-pages-link-back),
  so it is counted. The curve is sampled by asking the cluster once per second.
- The curve does not end with the last request. When the traffic stops, an
  autoscaler still holds the replicas it added: Kubernetes' HPA waits out its
  300 s scale-down window, and then the pods drain. Those replicas were bought
  for this traffic, so the replay keeps reading the cluster for the policy's
  `tail_s` (360 s in `configs/base.yaml`) after the last request and counts
  that time as cost too. Without the tail, a policy that is slow to scale
  down would look cheaper than it is, most of all in a short replay.

### Lines 22–49: Imports

```python
from __future__ import annotations

import asyncio
import time
from collections import Counter

from pas.backends import get_backend
from pas.config import Config, server_url
from pas.controller import Controller, GatewayCounters
from pas.deploy.autoscalers import HPA_POLICIES
from pas.deploy.ops import (
    apply_autoscaler,
    prepare_replicas,
    remove_autoscalers,
    require_healthy,
    wait_autoscaler_active,
)
from pas.loadgen import Planned, open_loop, step_summary, ttft_or_giveup
from pas.plugins import params
from pas.policies import build_policy
from pas.profiling.reaction import Poller
from pas.profiling.session import session_check
from pas.prompts import PromptFactory
from pas.results import RunDir, require_ac_power
from pas.slo import SloModel
from pas.stats import fmt_summary, summarize
from pas.trace import describe, load_trace
from pas.util import PasError
```

The replayer is glue: it reuses the load generator, prompt factory, session
check, results folder and SLO model rather than having its own versions. For
autoscaled runs it also reuses the reaction profiler's `Poller` (page 6), which
reads the HPA, the Deployment and the pods once per second in a background
thread; `ops.apply_autoscaler` / `remove_autoscalers` for Kubernetes'
autoscalers; and `policies.build_policy` plus `controller.Controller` for ours.

### Lines 52–58: `held_replica_seconds`: cost of a changing replica count

```python
def held_replica_seconds(snapshots: list[dict], start: float, end: float) -> float:
    """Area under the number of existing pods between two monotonic times, from once-a-second
    snapshots (profiling.reaction.Poller): each snapshot's count holds until the next one."""
    total = 0.0
    for a, b in zip(snapshots, [*snapshots[1:], {"mono": end}], strict=True):
        total += len(a["pods"]) * max(min(b["mono"], end) - max(a["mono"], start), 0.0)
    return total
```

- Each snapshot says which pods existed at one moment (`mono`, a
  [monotonic](00-index.md#concepts-explained-once-here-pages-link-back) time).
  The count is assumed to hold until the next snapshot, so the area is a sum of
  rectangles: pods × seconds until the next snapshot.
- `zip` pairs every snapshot with its successor; the last one is paired with a
  stand-in whose time is `end`, so its count holds to the end.
- `max(min(b, end) - max(a, start), 0)` clips each rectangle to the interval
  `[start, end]`: snapshots taken before `start` or after `end` add nothing.
  The caller (`replay_summary`) passes the first request's send time as
  `start` and the end of the tail as `end`.
- `len(a["pods"])` counts every pod in the snapshot, whether starting, ready or
  being deleted. That is the "holding resources" definition of cost.
- The error is at most one polling interval (1 s) per change of the count,
  small against replays that last minutes.

### Lines 61–69: `check_kv_capacity`: refuse configs that can't fit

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

### Lines 72–113: `replay_summary`: one dict per replay

```python
def replay_summary(records: list[dict], replicas: int | None, max_lag_s: float,
                   snapshots: list[dict] | None = None, tail_s: float = 0.0) -> dict:
    """Everything one replay produced, in one dict: load, latency, SLO attainment, placement, cost.

    `replicas`: the fixed count, or None for an autoscaled run, whose cost comes from `snapshots`
    and also covers the `tail_s` seconds after the last request ended: replicas an autoscaler
    still holds then (Kubernetes' HPA: for 300 s) are part of what the traffic cost.
    """
    n = len(records)
    # The replay's span, from the first send until the LAST request ended, successful or not
    # (step_summary's wall_s stops at the last successful one, which suits throughput, not cost).
    ends = [r["sent_mono"] + r["e2e_s"] for r in records if r.get("e2e_s") is not None]
    makespan = (max(ends) - min(r["sent_mono"] for r in records)) if ends else 0.0
    share = (lambda key: sum(r[key] for r in records) / n) if n else (lambda key: 0.0)
    if replicas is None:
        first = min(r["sent_mono"] for r in records)
        cost_window = makespan + tail_s
        replica_seconds = held_replica_seconds(snapshots, first, first + cost_window)
    else:
        cost_window = makespan
        replica_seconds = replicas * makespan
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
        # Over the cost window: from the first send to the last request's end, plus the tail
        # of an autoscaled run. (Deploying and settling before the clock starts are not
        # counted; they are the same for every policy.)
        "replica_seconds": replica_seconds,
        "cost_window_s": cost_window,
        "mean_replicas": replica_seconds / cost_window if cost_window else 0.0,
        "goodput_req_per_s": share("slo_ok") * n / makespan if makespan else 0.0,   # requests meeting the SLO
    }
```

- `makespan` runs to the end of the last request of any outcome. An earlier
  version stopped at the last *successful* one, so trailing timeouts were free
  (NOTES.md, Stage 4, review fixes).
- Cost has two cases, and each has its own `cost_window`, the stretch of time
  the cost is counted over.
  - Fixed count (`replicas` is a number): count × makespan. The window is the
    makespan.
  - Autoscaled (`replicas` is `None`): `held_replica_seconds` from the first
    send until `tail_s` seconds after the last request ended. The window is
    makespan + `tail_s`.
- Why the tail: when the last request ends, an autoscaler has not yet given
  back what it added. Kubernetes' HPA keeps its replicas for the 300 s
  scale-down window, and draining pods still hold their CPUs after that. An
  earlier version stopped the cost clock with the last request, so in a short
  replay a slow scale-down cost nothing. Now the replicas held during the tail
  count against the policy that holds them.
- The `tail_s` argument defaults to 0, so a caller that passes none (a static
  run, `analysis.py`) gets the makespan as before. `replay` passes the policy's
  configured value for autoscaled runs.
- What this means for comparisons: autoscaling policies are comparable with
  each other, because all of them have the same `tail_s` in the config. A
  static run's `replica_seconds` covers a shorter window than an autoscaled
  run's, so compare those two by `mean_replicas`, or look at `cost_window_s`
  first. `cost_window_s` is saved in the summary so nobody has to guess which
  window a number covers.
- `mean_replicas` is the cost divided by the cost window: the average number
  of pods held over the time that was charged. For a static run it equals the
  count.
- The cost window is from the first send to the last request's end, and for
  an autoscaled run `tail_s` longer, as the comment and the docstring say.
- Attainment shares are over all requests, failures included.
- `requests_per_pod` uses the pod identity each response carries; it shows
  whether the Service spread load evenly. Placement is what later scale-down
  work changes (which replica to remove).
- `ttft_incl_failures_s` counts a failed request at its give-up time, so a
  timeout can't vanish from the tail exactly when overload is worst.
- Goodput is requests meeting the SLO per second of makespan (not of the cost
  window: no requests arrive during the tail).

### Lines 116–131: `_print_summary`: console report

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
    print(f"  cost            {s['replica_seconds']:.0f} replica-seconds (mean {s['mean_replicas']:.2f} replicas); goodput {s['goodput_req_per_s']:.2f} req/s")
    print(f"  per pod         {s['requests_per_pod']}")
    if s["generator_lagging"]:
        print("  WARNING: the load generator fell behind the schedule; the trace was not replayed faithfully")
```

Prints the summary for the person watching. The cost line shows the mean
number of replicas next to the replica-seconds, which is the easier number to
read for an autoscaled run. The generator-lag warning matters: if the load
generator fell behind, the server saw a smoother load than the trace, and the
run is not a faithful replay.

### Lines 134–168: `replay`: setup and checks

```python
def replay(cfg: Config, target: str, check: bool = False) -> RunDir:
    """`pas replay`: one trace window against the cluster under the configured policy
    (or, with target local, against the single `pas serve` replica).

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
    policy = cfg.autoscaler.policy
    autoscaled = target == "cluster" and policy != "static"
    own_policy = None
    if autoscaled:
        replicas = None
        if policy not in HPA_POLICIES:
            if policy == "oracle":
                raise PasError("autoscaler.policy=oracle needs the future: it exists only in the simulator")
            own_policy = build_policy(cfg)   # now, so a missing forecaster stops the run before it starts
        remove_autoscalers(cfg)     # only one thing may set the replica count
        prepare_replicas(cfg, cfg.cluster.min_replicas)
    elif target == "cluster":
        replicas = params(cfg, "autoscaler").replicas
        prepare_replicas(cfg, replicas)
    else:
        replicas = 1
        require_healthy(cfg, url, "run: uv run pas serve")
```

- Every check that can fail runs before anything slow: AC power, trace window
  not empty, SLO buildable, KV cache large enough, and (below) a usable
  policy. Only then are replicas deployed and settled (`prepare_replicas`:
  Ready, scraped, idle).
- `target` is `cluster` (Kubernetes) or a local server from `pas serve`
  (always one replica, never autoscaled).
- `autoscaled` is true on the cluster with any policy other than `static`.
  Such a run first deletes every autoscaler object left in the cluster
  (`remove_autoscalers`): two things setting the replica count would fight
  each other, and a leftover HPA from a crashed run would be exactly that.
  It then starts from `cluster.min_replicas`, so every policy begins in the
  same state. `replicas = None` marks the run as "no fixed count" for the
  summary.
- For a policy our own controller runs (anything not in `HPA_POLICIES`), the
  policy object is built here, before the cluster is touched, and kept in
  `own_policy` for later. Two failures are caught this way:
  - `oracle` is refused outright. It reads the true future load, which only
    the simulator has. Before this check, an oracle replay deployed, sent the
    whole trace with a controller whose first decision had failed, and
    reported the error only at the end.
  - `build_policy` loads the forecaster for `predictive`. If the model file is
    missing (no `pas forecast train` yet) or was fitted under other settings,
    it raises now, in the first second, not after replicas were prepared and
    prompts made.
- `own_policy` stays `None` for static runs and for Kubernetes' autoscalers,
  which need no policy object in this process.

### Lines 170–180: `replay`: session check and saved context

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
          f"{f'policy {policy}' if autoscaled else f'{replicas} replica(s)'} on {target}, power={power}\n"
          f"results -> {out.path}")
```

- The optional session check re-measures the profile's reference point first,
  because this laptop's speed varies ~30% between sessions (NOTES.md, Stage 3).
  `pas analyze` uses its ratio to correct SLO attainment. It runs before any
  autoscaler is switched on, so its requests cannot trigger a scale-up.
- `slo.json` saves the exact SLO in effect; see `SloModel.from_description`.
- The printed line names the policy for an autoscaled run and the replica
  count otherwise.

### Lines 182–187: `replay`: prompts and plan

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
  The `input_tokens` tag is also what the arrival counter below reads.

### Lines 189–200: `replay`: counting, judging and sending

```python
    counters = GatewayCounters()

    def judge_and_save(r: dict) -> None:
        # Called as each request ends: a crash mid-replay keeps everything measured so far.
        counters.finished(r.get("completion_tokens") or 0)
        r.update(slo.judge(r["input_tokens"], r["ttft_s"], r["tpot_s"], completed=r["ok"]))
        out.append_jsonl("requests.jsonl", r)

    def send() -> list[dict]:
        return asyncio.run(open_loop(url, backend, plan, timeout_s=cfg.experiment.request_timeout_s,
                                     on_record=judge_and_save, on_send=lambda p: counters.arrived(p.tags["input_tokens"]),
                                     replicas=replicas, policy=policy))
```

- `GatewayCounters` (`controller.py`) holds four running totals: requests
  arrived, their prompt tokens, requests completed, their output tokens. They
  are the inputs of our controller's forecaster; requests in the system is
  arrived minus completed. In production an API gateway or the model server
  would export them. llama.cpp exports no request counter, so the load
  generator, which sees every request leave and return, counts instead.
- The two hooks of `open_loop` feed the counters: `on_send` adds an arrival
  just before a request leaves, and `judge_and_save` (the `on_record` hook)
  adds a completion when it ends. A failed request also counts as completed:
  it has left the system either way, and not counting it would make the load
  look higher forever. `completion_tokens` can be missing on a failure, hence
  `or 0`.
- The counters are kept for every run, also static ones, where nothing reads
  them. That costs nothing and keeps one code path.
- `judge_and_save` still judges and writes each record as its request
  finishes, so a crash mid-replay keeps every record so far (one of the
  2026-10-11 fixes).
- `send` wraps the one call that replays the plan, so the static and the
  autoscaled branch below share it. `open_loop` sends at the scheduled times
  regardless of how the servers keep up
  ([open loop](00-index.md#concepts-explained-once-here-pages-link-back)). Every
  record is tagged with `replicas` (`None` when autoscaled) and `policy`.

### Lines 202–236: `replay`: run it, static or autoscaled

```python
    if not autoscaled:
        print("replaying ...")
        records, snapshots = send(), None
    else:
        # The cluster is read once a second for the whole run: the pods that exist are the cost.
        poller = Poller(cfg, on_snapshot=lambda snap: out.append_jsonl("timeline.jsonl", snap))
        poller.start()
        controller = None
        try:
            if policy in HPA_POLICIES:
                out.write_json("policy.json", apply_autoscaler(cfg))
                wait_autoscaler_active(cfg)
                time.sleep(cfg.cluster.scrape_interval_s * 2)   # let the HPA see the idle state first
            else:
                controller = Controller(cfg, own_policy, counters, lambda: poller.snapshots[-1]["pods"],
                                        on_decision=lambda d: out.append_jsonl("decisions.jsonl", d))
                controller.start()
            print(f"replaying under policy {policy} ...")
            records = send()
            tail_s = params(cfg, "autoscaler").tail_s
            print(f"requests done; recording the autoscaler for {tail_s:g} s more (what it still holds is cost) ...")
            time.sleep(tail_s)
        finally:
            try:
                if controller:
                    controller.stop()        # raises the error that ended its loop, if one did
            finally:                         # either way, leave no autoscaler and no thread behind
                remove_autoscalers(cfg)
                poller.stop()
        snapshots = poller.snapshots
    summary = replay_summary(records, replicas, cfg.experiment.max_generator_lag_s, snapshots,
                             params(cfg, "autoscaler").tail_s if autoscaled else 0.0)
    out.write_json("summary.json", summary)
    _print_summary(summary, session)
    return out
```

- **Static:** just send. No snapshots are needed, because the count is fixed.
- **Autoscaled:** the `Poller` starts first and appends a snapshot of the HPA,
  the Deployment and the pods to `timeline.jsonl` once per second. These
  snapshots are the cost record, and for our controller also its view of the
  pods.
- **Kubernetes' autoscalers** (`HPA_POLICIES`: `keda`, `hpa_cpu`): the
  ScaledObject or HPA is applied and saved as `policy.json`, so the results say
  exactly what object ran. `wait_autoscaler_active` blocks until the HPA can
  read its metric; then two scrape intervals pass so that it sees the idle
  state before load arrives. From there Kubernetes does the scaling by itself.
- **Our controller** (the other policies): `own_policy` is the policy object
  built during setup, the same class the simulator runs. `Controller` gets it,
  the counters and a function returning the pods of the newest snapshot, and
  writes every decision to `decisions.jsonl`. `controller.start()` begins its
  background thread; the replay itself runs in the main thread.
- **The tail.** When `send()` returns, every request has ended, but the
  autoscaler is left running and the poller keeps taking snapshots for
  `tail_s` more seconds (`time.sleep(tail_s)`; the printed line says why the
  run seems to hang). During that time the autoscaler scales down at its own
  pace, and what it still holds is recorded in `timeline.jsonl`. The autoscaler
  must stay switched on for the tail: removing it first would freeze the
  replica count and measure nothing. `params(cfg, "autoscaler").tail_s` works
  for every autoscaling policy, because both shared settings classes in
  `plugins.py` declare it.
- **`try` / `finally`** guarantees the clean-up also when the replay fails or
  is interrupted: the controller stops, autoscaler objects are removed, the
  poller stops. Otherwise a crashed run would leave an HPA scaling the cluster
  during the next experiment.
- **The inner `try` / `finally`.** `controller.stop()` re-raises an error that
  ended the controller's thread early. A background thread cannot interrupt
  the main one, so such an error shows only here, after the trace was sent
  (and the tail waited out) with the replica count frozen where the controller
  died. In an earlier version that error, raised inside the outer `finally`,
  skipped the two clean-up lines after it, leaving the poller's thread
  running. Now those two lines sit in their own `finally`, so they run whether
  `controller.stop()` raises or not; the error then continues upward and no
  summary is written (`requests.jsonl` and `timeline.jsonl` are already on
  disk).
- Nothing scales the cluster back down at the end: the replica count stays
  where the policy left it, and the next run's `prepare_replicas` sets its own.
- The summary is computed from the records (and snapshots) afterwards. An
  autoscaled run passes its `tail_s`, so the cost covers the tail that was
  just recorded; a static run passes 0.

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

### Lines 46–61: `load_run`: one replay folder

```python
def load_run(path: Path) -> dict:
    """One replay folder -> its config, summary, SLO, session check and per-request records."""
    if not (path / "requests.jsonl").exists():
        raise PasError(f"{path} is not a replay results folder (no requests.jsonl)")
    session = path / "session_check.json"
    if json.loads((path / "summary.json").read_text()).get("replicas") is None:
        raise PasError(f"{path} is an autoscaled replay: `pas analyze` compares fixed replica counts; "
                       "use scripts/stage6/summarize_real.py")
    return {
        "name": path.name,
        "config": yaml.safe_load((path / "config.yaml").read_text()),
        "summary": json.loads((path / "summary.json").read_text()),
        "slo": SloModel.from_description(json.loads((path / "slo.json").read_text())),
        "session": json.loads(session.read_text()) if session.exists() else None,
        "records": [json.loads(line) for line in (path / "requests.jsonl").read_text().splitlines()],
    }
```

- An autoscaled replay is refused. Its `summary.json` has `"replicas": null`
  (see `replay_summary`), and everything below groups runs by their fixed
  replica count and recomputes cost as count × makespan, which has no meaning
  for a count that changed during the run. A clear error with the name of the
  script that does handle such runs (`scripts/stage6/summarize_real.py`,
  page 12) is better than a table with wrong numbers.
- `slo` is rebuilt from the run's own `slo.json`, not from today's config.
- The session check is optional (`pas replay` without `--session-check`
  writes none); later code treats a missing one as "not adjusted".

### Lines 64–69: `_attainment`: re-judge every request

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

### Lines 72–101: `run_row`: one row per run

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

### Lines 104–107: `_mean`: average what exists

```python
def _mean(values) -> float | None:
    """Mean of the values that exist (None = not measured, e.g. no session check); None if none do."""
    vals = [v for v in values if v is not None and not (isinstance(v, float) and math.isnan(v))]
    return sum(vals) / len(vals) if vals else None
```

Skips `None` (not measured) and NaN, so a run without a session check doesn't
turn a group's mean into nothing.

### Lines 110–128: `by_setting`: group by replica count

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

### Lines 131–142: `_style`: shared chart look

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

### Lines 145–162: `plot`: setup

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

### Lines 164–176: Chart 1: attainment per replica count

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

### Lines 178–188: Chart 2: cost vs attainment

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

### Lines 190–209: Chart 3: TTFT distribution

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

### Lines 212–229: `_fmt` and `table`: the markdown table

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

### Lines 232–253: `analyze`: the command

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
