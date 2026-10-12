# Stage 4: SLOs, traces and trace replay

This page covers Stage 4, replaying recorded production traffic against a fixed number of replicas. The files come in this order: `src/pas/slo.py` (when a request counts as "too slow": length-scaled TTFT limits and a TPOT limit), `src/pas/trace.py` (loading a window of the BurstGPT trace and transforming it into a replay schedule), `src/pas/replay.py` (`pas replay`: deploy N replicas, send the trace open loop, judge every request, and summarize SLO attainment, placement and cost), `scripts/stage4/replay_fixed.py` (the Stage 4 measurement: replays at 1, 2, 3, 4, 4, 3, 2 and 1 replicas, each with its own session check) and `tests/test_stage4.py` (unit tests for all of it, no cluster needed). Stage 4 is the baseline that Stage 5's autoscalers will be compared against: if a static deployment of N replicas meets the SLO for X% of requests at a cost of N x duration replica-seconds, an autoscaler has to beat that trade-off.

## `src/pas/slo.py`

**What this file is for.** It decides, for one request, whether it met its service-level objectives (SLOs). The two numbers judged are **TTFT** (time to first token: how long the user waits before anything appears; dominated by queueing plus *prefill*, the processing of the whole prompt) and **TPOT** (time per output token: the average gap between streamed tokens after the first; dominated by *decode* speed and by other requests sharing the replica). It offers two modes: `fixed` (one TTFT limit for every request) and `scaled` (the TTFT limit is a multiple of how long a prompt of that length takes on an idle replica). The project uses `scaled` (user decision of 2026-10-09 in NOTES.md). The class `SloModel` turns the config plus measured idle latencies into per-request limits and verdicts, and can describe itself so the SLO used is saved next to every result.

**Where it fits.** `replay.py` builds one with `SloModel.from_profile(cfg)` and calls `judge` on every request record. `profiling/capacity.py` builds one per request shape (`mix_slo`) to re-judge the stored capacity measurements (`judge_capacity`), which is how the profile's "usable rate per replica" was recomputed under the new SLO without re-measuring. The numbers come from `configs/base.yaml` (`slo:` block: `mode`, `ttft_scale` 5, `ttft_ms` 2000, `tpot_ms` 100) and, in scaled mode, from the capacity section of the profile file (`profiles/<hardware>/<model>.yaml`, loaded through `profiling/store.py`).

### Lines 1–13: Docstring: what an SLO is, and the two modes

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
```

- An **SLO** (service-level objective) is a promise about latency, e.g. "first token within 2 s". A request either meets it or violates it; the share of requests that meet it is the **SLO attainment**. Autoscaling research measures exactly this trade-off: fewer replicas save money but more requests violate the SLO.
- `fixed` mode: one TTFT limit (`slo.ttft_ms`) and one TPOT limit (`slo.tpot_ms`) for every request. This is what most product SLOs look like.
- `scaled` mode: the TTFT limit is `slo.ttft_scale` times the TTFT a prompt *of the same length* gets on an idle replica. TPOT keeps a fixed limit, because the time per output token doesn't depend much on prompt length when the replica is idle.
- Why scaled was chosen: on this laptop's CPU a 1024-token prompt needs ~4.7 s of prefill even with no other load. A fixed 2 s limit would call every long request a violation *whatever the autoscaler does*, so the metric would measure the hardware, not the policy. A limit relative to the unloaded latency only counts the extra delay an autoscaler can influence: waiting in a queue (too few replicas) and interference from other requests on the same replica.
- "SLO scale": serving papers such as DistServe (OSDI 2024) express SLOs the same way, as a multiple of the latency on an unloaded system, so results transfer between hardware of different speed. The same rule will be used on GPUs in Phase 2.

### Lines 15–19: Docstring: where the idle TTFT comes from

```python
The unloaded TTFT comes from the capacity profile: one point per request
shape (prompt length -> median TTFT at concurrency 1), fitted with a straight
line, idle_ttft(n) = a + b * n. On CPU, prefill time is close to linear in
prompt length, so a line fits well (checked in the tests against the profile).
"""
```

- The idle TTFT per prompt length comes from the capacity profile measured in Stage 3: for each request shape (e.g. 128, 512 or 1024 prompt tokens) the median TTFT at concurrency 1, i.e. one request at a time, so nothing queues.
- Only a few prompt lengths were measured, but trace requests have any length from 1 to 2048 tokens. So the points are fitted with a straight line `idle_ttft(n) = a + b * n`: `a` is a fixed overhead per request (HTTP, scheduling, sampling the first token), `b` the cost of one more prompt token.
- Why a line fits on CPU: prefill does a fixed amount of matrix work per prompt token, and on a CPU that work is compute-bound and already uses all threads at any prompt length, so twice the tokens takes about twice the time. (Attention cost grows with the square of the length, but at these lengths and this small model it is a minor part; on GPUs a short prompt also doesn't fill the hardware, so the curve is flatter at the start. That's why the fit is "checked against the profile" and not assumed.) The fit from the Stage 3 profile is 0.19 s + 4.56 ms per prompt token (NOTES.md, Stage 4), i.e. ~220 prompt tokens/s.

### Lines 21–24: Imports

```python
from __future__ import annotations

from pas.config import Config
from pas.util import PasError
```

- `from __future__ import annotations` makes type hints lazy strings. That lets `from_profile` say it returns `SloModel` inside the class body, before the class name exists.
- `Config` is the validated configuration (pydantic, `pas/config.py`); `PasError` is the project's user-facing error type (printed as a clean message, not a traceback).

### Lines 27–40: `fit_line`: ordinary least squares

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

- **Least squares** picks the line that minimizes the sum of squared vertical distances between the points and the line. It is the standard way to fit a line through noisy measurements, and it has a closed-form answer, computed here by hand (no numpy needed for a handful of points).
- No points: nothing to fit, so `ValueError` (a programming error, not a user error: callers make sure there are points).
- One point: any line through it would fit perfectly, so return the flattest: intercept = that point's y, slope 0. That means "the idle TTFT is this value for every length". `capacity.mix_slo` relies on this: it judges one request shape with its own single measured point.
- `n`, `mx`, `my`: the number of points and the mean x and mean y.
- `sxx`: the sum of squared x deviations, i.e. how spread out the x values are. If every point has the same x (e.g. two shapes with the same prompt length), the slope is undefined (division by zero), so the answer is a flat line at the mean y.
- `b = sum((x - mx)(y - my)) / sxx`: the slope. The numerator (the covariance, up to a factor) is large and positive when y tends to be above its mean exactly where x is above its mean.
- `my - b * mx`: the intercept. The least-squares line always passes through the point of means `(mx, my)`, so `a = my - b * mx`. The function returns `(a, b)`.

### Lines 43–53: `SloModel.__init__`: read the config, fit the line in scaled mode

```python
class SloModel:
    """Turns the config (and, in scaled mode, measured idle latencies) into per-request limits."""

    def __init__(self, cfg: Config, idle_ttft_points: list[tuple[float, float]] | None = None):
        self.cfg = cfg
        self.mode = cfg.slo.mode
        self.tpot_limit_s = cfg.slo.tpot_ms / 1000
        if self.mode == "scaled":
            if not idle_ttft_points:
                raise PasError("slo.mode=scaled needs idle TTFT measurements; run: uv run pas profile capacity")
            self.idle_a, self.idle_b = fit_line(idle_ttft_points)
```

- The class turns config plus measurements into per-request limits. Keeping that logic in one class means the replay and the capacity profiler judge requests by exactly the same rules (one source of truth).
- `idle_ttft_points`: optional list of `(prompt tokens, idle TTFT in seconds)`. Fixed mode doesn't need it.
- `self.mode`: `"fixed"` or `"scaled"` (the schema `SloCfg` only allows these two, as a `Literal`).
- `self.tpot_limit_s`: the config is in milliseconds (easier to read), internal times are in seconds, so divide by 1000 once here.
- In scaled mode, no points is a user-facing error that says what to run (`pas profile capacity`). Without measurements there is no idle TTFT, and silently falling back to a fixed limit would make results incomparable. Fail loudly.
- `self.idle_a, self.idle_b`: intercept and slope of the fitted line.

### Lines 55–65: `from_profile`: the points come from the capacity profile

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

- A `@classmethod` is a second constructor: `SloModel.from_profile(cfg)` builds the model from the profile file instead of from points passed in.
- `load_profile` is imported inside the function (a *lazy import*: it runs only when `from_profile` is called). Today a top-level import would also work, because `profiling/store.py` imports only `pas.config` (and `profiling/__init__.py` is empty), so there is no import cycle to avoid. The lazy import is a precaution: `profiling/capacity.py` imports `slo.py`, so if `store.py` ever imported `capacity.py`, a top-level import here would create a circle. It also means fixed mode never touches the profiling package.
- Fixed mode needs no measurements, so return `cls(cfg)` right away (and don't require a profile to exist).
- `load_profile(cfg).get("capacity", {}).get("mixes", {})`: the `capacity` section, then its request shapes ("mixes"). The `.get(..., {})` chain means a missing profile gives an empty dict, so `__init__` raises the clear "run: uv run pas profile capacity" error instead of a `KeyError`.
- The comprehension collects one point per mix: `m["input_tokens"]` (the shape's prompt length) and the `ttft_p50_s` (median TTFT) of the closed-loop step with `concurrency == 1`. Concurrency 1 means one client sending back to back, so no request ever waits behind another: that is "idle". The `"ttft_p50_s" in c` guard skips a step where every request failed (it has no percentiles).
- With the default mixes (128/128, 512/128, 1024/64, 128/512) there are four points, two at 128 tokens. Least squares handles repeated x values fine; the 128-token length just gets twice the weight.

### Lines 67–80: `idle_ttft_s` and `ttft_limit_s`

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
            return self.cfg.slo.ttft_scale * self.idle_ttft_s(input_tokens)
        return self.cfg.slo.ttft_ms / 1000
```

- `idle_ttft_s(n)`: the fitted line evaluated at `n` prompt tokens.
- The docstring is honest about the line's range: it was fitted to prompt lengths the profile measured (128 to 1024 tokens), but trace prompts can be up to 2048 tokens long (the clamp in `trace.max_input_tokens`). Between 1024 and 2048 the line is *extrapolated*: assumed to keep going straight where nothing was measured. See the design note below.
- `if self.mode != "scaled": raise PasError(...)`: in fixed mode there is no fitted line (`__init__` never sets `idle_a`), so asking for it is a mistake by the caller. A clear `PasError` names the problem; without the check Python would raise a confusing `AttributeError` about a missing attribute. `test_idle_ttft_is_scaled_mode_only` checks this.
- `ttft_limit_s(n)`: the TTFT limit for a prompt of `n` tokens. Scaled: `ttft_scale x idle_ttft(n)`, e.g. 5 x (0.19 + 0.00456 x 128) = 3.9 s at 128 tokens, 24 s at 1024 and 47.6 s at 2048 (NOTES.md). Fixed: `ttft_ms / 1000` whatever the length.
- These generous-looking limits are the honest choice for a CPU: the question is "how much worse than idle", not "how fast in absolute terms".

### Lines 82–95: `judge`: one request's verdict

```python
    def judge(self, input_tokens: int, ttft_s: float | None, tpot_s: float | None,
              completed: bool = True) -> dict[str, bool]:
        """Did one request meet its targets?

        A request that did not complete violates both, even if its first token
        arrived (it may have broken mid-stream, e.g. when its replica was
        removed). A missing TPOT on a completed request (1-token output: no
        gaps between tokens) is not judged.
        """
        if not completed or ttft_s is None:
            return {"ttft_ok": False, "tpot_ok": False, "slo_ok": False}
        ttft_ok = ttft_s <= self.ttft_limit_s(input_tokens)
        tpot_ok = tpot_s is None or tpot_s <= self.tpot_limit_s
        return {"ttft_ok": ttft_ok, "tpot_ok": tpot_ok, "slo_ok": ttft_ok and tpot_ok}
```

- Input: the request's prompt length (to compute its own TTFT limit), its measured TTFT and its measured TPOT (either may be `None`), and `completed`: whether the request finished successfully (`replay.py` passes the record's `ok`).
- `if not completed or ttft_s is None: return {... all False}`: a request that did not complete is a violation, even when its first token arrived quickly. It may have broken mid-stream, for example when its replica was removed during a scale-down, and the user never got the full answer (a reviewer caught that such a request used to pass). A missing TTFT means it failed before any token (HTTP error, timeout after 300 s, connection refused). That is a violation of **both** targets: from the user's point of view a failed request is the worst kind of slow, and it delivered no tokens at any speed. Returning early also matters for the TPOT numbers: a failed request has no TPOT either, and an earlier version counted that as `tpot_ok=True`, which made the reported TPOT attainment look better than it was (every timeout counted as a TPOT success).
- `ttft_ok`: for a request that did start, compare its TTFT with the limit for its own prompt length.
- `tpot_ok`: a missing TPOT on a request that *did* produce output means the output was a single token, so there are no gaps between tokens to measure. It is "not judged", i.e. counted as OK. BurstGPT has many very short outputs (p10 is 2-3 tokens), so this case is common.
- `slo_ok = ttft_ok and tpot_ok`: a request meets the SLO only if it meets both targets. The dict is merged into the request's record by `replay.py`, so every line in `requests.jsonl` carries all three verdicts.

### Lines 97–103: `describe`: the SLO in effect, saved with results

```python
    def describe(self) -> dict:
        """The SLO in effect, for saving next to results."""
        if self.mode == "scaled":
            return {"mode": "scaled", "ttft_scale": self.cfg.slo.ttft_scale,
                    "idle_ttft_s": {"intercept": self.idle_a, "per_input_token": self.idle_b},
                    "tpot_limit_s": self.tpot_limit_s}
        return {"mode": "fixed", "ttft_limit_s": self.cfg.slo.ttft_ms / 1000, "tpot_limit_s": self.tpot_limit_s}
```

- Every replay writes `slo.json` from this. A number like "SLO attainment 62%" is meaningless without the SLO it was judged against, and in scaled mode that SLO depends on the profile (the fitted intercept and slope), which can change when the profile is re-measured. Saving it makes each result self-describing.
- Scaled: the scale factor, the fitted line (`intercept` in seconds, `per_input_token` in seconds per token) and the TPOT limit. Fixed: the two limits.

### Design notes

- **One judge for everything.** The replay and the capacity profile use the same `SloModel`, so "usable capacity per replica" and "SLO attainment in a replay" can be compared.
- **Relative limits measure the policy, not the hardware.** Only queueing and interference push a request past 5 x idle. The price: on fast hardware with short prompts the limits get tight, and the numbers are not comparable with fixed-SLO papers. That is why `describe` saves the mode.
- **Failures are violations, 1-token outputs are not TPOT violations.** Both rules are in one place (`judge`) and both are tested.
- **Idle TTFT is a line fitted to 3 distinct lengths.** Prompts longer than 1024 tokens (up to the 2048 clamp) are extrapolated (the `idle_ttft_s` docstring says so). If prefill turned out to grow faster than linearly there, long requests would get a slightly too strict limit. Worth checking with a 2048-token point if long prompts dominate violations.
- **Later change (scale-down).** The SLO is per request, which makes it possible to ask, when a replica is removed, which requests it would have violated (e.g. drained vs aborted requests).

## `src/pas/trace.py`

**What this file is for.** It turns a recorded production trace into a replay schedule: a sorted list of requests, each with a send time (seconds from the start of the replay), a prompt length and an output length. It reads the BurstGPT CSV, keeps one time window, spreads requests that share a (whole-second) timestamp across that second, drops failed requests and optionally other models, clamps the lengths to what the laptop can serve, and can speed the replay up (compression) or make it heavier or lighter (rate scaling). `describe` summarizes a schedule: rate, peak rate, burstiness, and length distributions.

**Where it fits.** `pas fetch-trace` (`cli.py`) downloads the file configured in `trace.url` to `trace.path`. `pas trace stats` prints `describe(cfg, load_trace(cfg))` for the configured window, which is how windows are inspected and chosen. `replay.py` calls both: `load_trace` for the schedule, `describe` for `trace_window.json`. All settings live in the `trace:` block of `configs/base.yaml`; the seed is `experiment.seed`. Its output feeds `loadgen.Planned` and `loadgen.open_loop`.

### Lines 1–12: Docstring: what a trace is, and BurstGPT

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
```

- A **trace** is a log of real requests from a production service: when each arrived and how big it was. Replaying it reproduces the real load pattern, in particular its **bursts** (many requests in a short time, then quiet). Synthetic generators (e.g. the Poisson arrivals used for capacity profiling) produce a smooth load in which the rate barely changes, and bursts are exactly what makes autoscaling hard: the autoscaler must react before the queue builds up.
- BurstGPT (Wang et al., 2024) is 61 days of an Azure OpenAI GPT service, 1.43 million requests. Columns: `Timestamp` (seconds since the start of the trace), `Model` (`ChatGPT` or `GPT-4`), `Request tokens` (prompt length), `Response tokens` (output length), `Total tokens`, and `Log Type` (`API log` or `Conversation log`). It records sizes only, no text: we generate prompts of the recorded lengths ourselves.
- **Inter-arrival coefficient of variation (CV)**: take the gaps between consecutive arrivals and divide their standard deviation by their mean. For a Poisson process (independent random arrivals at a constant rate) the gaps are exponentially distributed and the CV is exactly 1. A CV much larger than 1 means most gaps are short (bursts) with occasional very long quiet periods. BurstGPT as a whole has CV ~13 (NOTES.md, Stage 4); the default 20-minute window has 3.0. So Poisson tests would badly understate how hard this traffic is to serve.

### Lines 14–22: Docstring: the transformations, in order

```python
Transformations, applied in this order (all in `load_trace`):
  window        keep rows with window_start_s <= Timestamp < window_start_s + window_duration_s
  sub-second    spread each request uniformly within its (whole-second) timestamp
  filters       skip failed requests (0 response tokens) and, optionally, other models
  lengths       clamp to [1, max_input_tokens] and [1, max_output_tokens]
  compression   replay time = trace time / time_compression (2 = twice as fast, same burst shape)
  rate scaling  rate_scale < 1 drops requests at random; > 1 adds copies, each shifted by a random
                0..duplicate_jitter_s seconds so copies don't arrive at the identical instant
"""
```

- The order matters, and it is fixed in one function (`load_trace`):
- **window**: keep one time slice, `[window_start_s, window_start_s + window_duration_s)` (start included, end excluded). The default is day 28, 20 minutes, 603 requests, chosen so the mean rate (0.5 req/s) suits a few laptop replicas and the length distribution is as close to the whole trace as any window gets ("none is close": NOTES.md, Stage 4, "Choosing a replay window").
- **sub-second**: BurstGPT's timestamps are whole seconds. In the default window, 293 of the 603 requests share their second with 1 to 3 others, so replaying the timestamps as written sends those requests at the identical instant. Real users never arrive in perfect sync; it is an artifact of the trace being rounded to seconds, and it adds queueing at every replica count. With `trace.spread_within_second: true` (the default) each request is moved to a random moment inside its second instead. (In the code this happens after the filters, but filters only drop rows, so the order doesn't change the result.) Found by a code review during the first Stage 4 run, which was aborted and re-run (NOTES.md, Stage 4).
- **filters**: drop failed requests (0 response tokens: 1.8% of BurstGPT) and optionally keep only some models.
- **lengths**: clamp prompt and output lengths into `[1, max]`. BurstGPT's p99 prompt is ~3400 tokens; on this CPU a 2048-token prompt already takes ~9.5 s to prefill, so the tail is cut at 2048 (and outputs at 512). Clamping changes the workload, so `describe` counts how many requests were clamped.
- **compression**: divide times by a factor; `2` replays a 20-minute window in 10 minutes with the same burst *shape* but twice the rate. Useful to raise the load without changing which requests arrive together.
- **rate scaling**: `rate_scale < 1` thins (drops requests at random), `> 1` adds copies. Each copy is shifted by a random 0 to `duplicate_jitter_s` seconds, because identical copies arriving at the very same instant would create an artificial burst that never happened.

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

- `csv`: Python's CSV reader; `csv.DictReader` gives each row as a dict keyed by the header names.
- `math` for `floor` and `nan`; `random` for the seeded generator; `asdict, dataclass` for the request record.
- `REPO_ROOT` resolves `trace.path` relative to the repo, whatever the current directory. The tests replace it (monkeypatch) to point at a temporary folder.
- `summarize` (`pas/stats.py`) returns n, mean, std and percentiles; `PasError` for user-facing errors.

### Lines 36–47: `TraceRequest`: one request of the replay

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

    def to_dict(self) -> dict:
        return asdict(self)
```

- A `@dataclass(frozen=True)`: a small record class with generated `__init__`, `__eq__` and `__repr__`; frozen means its fields can't be changed after creation (so a request can't be modified by accident after it was scheduled). Equality by value is what lets the test check that two loads with the same seed give identical lists.
- `t`: when to send it, in seconds from the start of the replay, after compression and jitter. This is what the load generator uses.
- `input_tokens` / `output_tokens`: the lengths we will actually send and force, after clamping.
- `trace_t`: the original timestamp, kept so every result can be traced back to its row in the CSV.
- `model`, `log_type`: metadata from the trace, saved in the request records (we always serve our own model; GPT-4 rows are just requests of a recorded size).
- `copy`: 0 for the original row, 1, 2, ... for copies made by `rate_scale > 1`. Tells originals from duplicates in the analysis.
- `to_dict`: `asdict` turns the dataclass into a plain dict (for JSON).

### Lines 50–60: `load_trace`: setup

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
```

- `tc = cfg.trace`: short name for the trace settings.
- Only BurstGPT is implemented; any other name is a user error that says what is available. Other traces (e.g. Azure LLM inference traces) would add a branch, each with its own column names.
- `path = REPO_ROOT / tc.path`; a missing file gives a message with the command that fetches it (`pas fetch-trace`) instead of a `FileNotFoundError` traceback.
- `rng = random.Random(cfg.experiment.seed)`: a private random-number generator with a fixed seed. "Random" choices (where in its second a request is sent, which requests to drop, how much jitter) then come out the same on every run with the same config, so a replay is **reproducible** and two policies can be compared on exactly the same requests. A private generator (not the global `random` module) means no other code can consume numbers from it and change the sequence.
- `start, end`: the window boundaries in trace seconds.
- `out`: the requests collected so far.

### Lines 61–71: `load_trace`: read rows, keep the window, apply filters

```python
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

- `open(path, newline="")` is how the `csv` module wants files opened (it handles line endings itself). `csv.DictReader(f)` reads the header line and yields each following row as a dict of strings.
- `ts = float(row["Timestamp"])`: CSV fields are strings, so convert.
- `ts < start: continue`: before the window, skip. The file is read from the top on every load, which costs a scan of the rows before the window; simple, and fast enough for a once-per-replay step.
- `ts >= end: break`: BurstGPT is sorted by timestamp, so the first row past the window means no later row can be inside it; stop reading instead of scanning the remaining days.
- `skip_failed`: a row with 0 response tokens was a request that failed upstream (at Azure), not one a user wanted. Replaying it would mean forcing a 1-token output (after clamping) for something that never produced output. Dropped by default.
- `tc.models`: if the list is non-empty, keep only those models (e.g. `[ChatGPT]`); an empty list means all.

### Lines 72–87: `load_trace`: build the request, thin or copy it, sort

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

- The comment explains the sub-second spread (module docstring). `sent_at = ts + rng.random() if tc.spread_within_second else ts`: `rng.random()` is uniform in [0, 1), so a request stamped 40 is sent somewhere in [40, 41), the second it was really sent in. Spreading *uniformly* is the simplest assumption when nothing is known about where in the second it arrived. The seeded `rng` keeps it reproducible. With the setting off (the tests do that for exact times), the timestamp is used as is.
- `t=(sent_at - start) / tc.time_compression`: time relative to the window start, then compressed. With compression 2 a request 40 s into the window is sent 20 s into the replay. `trace_t` below still stores the original whole-second `ts`, so every request can be matched to its CSV row.
- `min(max(x, 1), max_tokens)`: **clamping**. `max(x, 1)` lifts 0 to 1 (a prompt must have at least one token; an output of 0 tokens can't be forced and has no TTFT), `min(..., max)` caps long requests at what this laptop can serve.
- The rest of the fields copy the trace metadata.
- `copies = floor(rate_scale) + (rng.random() < rate_scale % 1)`: the number of times this row is sent. `rate_scale % 1` is the fractional part; `rng.random()` is uniform in [0, 1), so the comparison is `True` (counted as 1) with exactly that probability. Examples from the comment: 2.4 gives 2 copies always plus a third 40% of the time (2.4 on average); 0.3 gives 0 copies 70% of the time, i.e. the row is dropped. This is **thinning**: a random subset of a point process keeps its burst pattern but scales its rate.
- A random number is drawn for every row, even when `rate_scale` is a whole number (and one more for the spread, when it is on). That keeps the sequence of draws, and therefore the result, identical for a given config.
- `for k in range(copies)`: the original (`k = 0`) gets no jitter; each extra copy is shifted by `rng.uniform(0, duplicate_jitter_s)`, so copies arrive close to the original but not at the identical instant.
- `TraceRequest(**{**asdict(base), "t": ..., "copy": k})`: copy all fields of `base`, override `t` and `copy`. (The frozen dataclass can't be modified, so a new one is built.)
- `out.sort(key=lambda r: r.t)`: jitter can move a copy past later rows, and the load generator needs the schedule in time order.

### Lines 90–101: `describe`: rate, gaps, and requests per 10 seconds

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
```

- `duration`: the replay length, i.e. the window length after compression. It is taken from the config, not from the first and last request, because a quiet window end is part of the load (the replicas are held during it).
- An empty schedule returns just the count and the duration, so callers can print "no requests" instead of dividing by zero.
- `times`, `gaps`: the send times and the differences between consecutive ones (the inter-arrival times). `zip(times, times[1:])` pairs each time with the next; `strict=False` because the second list is one shorter.
- `per_10s`: a histogram of arrivals per 10-second bucket. `int(t // 10)` is the bucket index (`//` is floor division: 37.2 // 10 = 3).
- The comment explains how many buckets there are: enough for the *last arrival* (`max(times)`), not for the window length. A copy made by rate scaling is shifted later by up to `duplicate_jitter_s`, so a copy of a request near the end of the window can land just past the window's end. An earlier version sized the list from `duration` and then crashed with `IndexError` (an index past the end of a list) on such a copy. `test_describe_handles_copies_past_the_window_end` checks the fix. The peak rate is unaffected: an extra, nearly empty bucket at the end never holds the maximum unless the trace is almost empty.
- `mean_gap`: the average gap, or NaN ("not a number") if there is only one request and hence no gaps.

### Lines 102–114: `describe`: the summary dict

```python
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

- `mean_rate_per_s`: requests per second over the whole replay.
- `peak_rate_per_s_10s`: the busiest 10 seconds, as a rate. This is what an autoscaler has to absorb: the default window averages 0.5 req/s but peaks at 1.6 req/s. Ten seconds is short compared to a cold start on a GPU (~50 s), so peaks like this have to be served by replicas that already exist.
- `interarrival_cv`: standard deviation of the gaps divided by their mean (see the module docstring). 1 for Poisson, 0 for perfectly regular arrivals, 3.0 for the default window. Needs at least two gaps for a standard deviation.
- `input_tokens`, `output_tokens`: distribution summaries (percentiles) of the lengths actually sent.
- `clamped_input`, `clamped_output`: how many requests sit exactly at the clamp (14 and 6 of 603 in the default window). A large number here would mean the replay differs from the trace more than intended. (`sum` of booleans counts the `True`s.)

### Design notes

- **Real traffic, not synthetic.** Burstiness (CV 3 in the default window, 13 over the whole trace) is the property autoscalers struggle with, and it is lost in a Poisson model.
- **A window is not a sample.** The mix of request lengths shifts over the 61 days; the first chosen window turned out to be a templated batch job. Every result must name its window (`trace_window.json`), and Phase 3 should use several windows.
- **Rounded timestamps are an artifact, not a burst.** Requests sharing a whole-second timestamp are spread within it, so the replay keeps the trace's real bursts without adding perfectly synchronized ones that only the rounding created. It is a setting (`spread_within_second`), so its effect can be measured.
- **Reproducible randomness.** The sub-second spread, thinning and jitter use a generator seeded from `experiment.seed`, so the same config always produces the same schedule (tested).
- **Clamping changes the workload, visibly.** It is needed on a CPU, and `describe` counts it so it can be reported.
- **Compression vs rate scaling.** Compression keeps every request but squeezes time (heavier load, same arrival pattern, shorter experiment). Rate scaling keeps time but changes how many requests arrive. Both are standard ways to adapt a trace to a cluster of a different size.
- **Lengths only.** BurstGPT has no prompt text, so prompt caching or content effects can't be studied with it; prompts are unique random words (`prompts.py`).

## `src/pas/replay.py`

**What this file is for.** It implements `pas replay`: send one trace window, open loop, to a fixed number of model-server replicas, and record how every request fared. It checks that each replica's KV cache can hold the largest requests the trace may send, deploys the config, scales to N replicas, waits until they are Ready, scraped and idle, prepares a prompt of the exact recorded length for every trace request, replays the schedule, judges every request against the SLO, and writes a results folder with the per-request records and a summary (SLO attainment, latency percentiles, requests per pod, replica-seconds and goodput). This is the **static baseline**: what a fixed deployment of N replicas achieves on this traffic, which the autoscalers of Stage 5 must beat.

**Where it fits.** `cli.py` (`cmd_replay`) calls `replay(cfg, target, check=...)` (`check` is the `--session-check` flag); `scripts/stage4/replay_fixed.py` calls it with `check=True` for each replay. It uses `profiling/capacity.py` (`session_check`), `trace.py` (`load_trace`, `describe`), `slo.py` (`SloModel`), `loadgen.py` (`Planned`, `open_loop`, `step_summary`), `prompts.py` (`PromptFactory`), `results.py` (`RunDir`, `require_ac_power`), `stats.py` (`summarize`, `fmt_summary`), `deploy/cluster.py` (`apply_model_server`, `wait_settled`, `wait_for_scrape_targets`, `wait_idle`, `cluster_exists`) and the backend (`get_backend`, `container_spec().health_path`). `StaticParams` is the first settings schema of the `autoscaler:` block in `configs/base.yaml`.

### Lines 1–16: Docstring: the five steps of a replay, and how cost is counted

```python
"""Replay a trace window against a fixed number of replicas (Stage 4).

What one replay does:
  1. Deploy the config and scale to `autoscaler.params.replicas` (the
     "static" policy: no autoscaling yet; autoscalers arrive in Stage 5).
  2. Wait until every replica is Ready and scraped by Prometheus.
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

- Step 1: deploy and scale to `autoscaler.params.replicas`. The **static policy** keeps that number for the whole replay: no autoscaling yet. Real autoscalers plug into the same `autoscaler:` config block in Stage 5.
- Step 2: wait until every replica is Ready *and* scraped by Prometheus. Requests sent before Prometheus scrapes a new pod are served but never appear in the metrics (NOTES.md, Stage 2), so the replay would be partly unrecorded.
- Step 3: prepare one unique prompt per request, of exactly its recorded length, **before the clock starts**. Building a prompt of an exact token count needs calls to the server's tokenizer; doing that during the replay would delay sends and add load that isn't in the trace. Unique prompts also keep any prefix caching from making repeated prompts artificially cheap.
- Step 4: send every request at its trace time, **open loop**: a request is sent at its scheduled time whether or not earlier ones have finished. That is how real users behave (they don't wait for each other), and it is what makes overload visible as growing queues. A closed loop (send the next when the previous returns) would slow down with the server and hide overload. The recorded output length is forced (the backend sets `ignore_eos`, so the model can't stop early).
- Step 5: judge each request and record which pod served it (from the response's model name, see `served_by` in `backends/llamacpp.py`).
- Cost: with a fixed count, the resources held are simply N replicas for the replay's duration, `replica-seconds = N x duration`. With autoscaling the count changes over time, and cost becomes the area under the "replicas holding resources" curve (including replicas that are starting or draining and serve nobody: that is the waste Phase 4 decomposes).

### Lines 18–36: Imports

```python
from __future__ import annotations

import asyncio
from collections import Counter

import httpx
from pydantic import BaseModel, ConfigDict, Field

from pas.backends import get_backend
from pas.config import Config, server_url
from pas.deploy.cluster import apply_model_server, cluster_exists, wait_for_scrape_targets, wait_idle, wait_settled
from pas.loadgen import Planned, open_loop, step_summary
from pas.profiling.capacity import session_check
from pas.prompts import PromptFactory
from pas.results import RunDir, require_ac_power
from pas.slo import SloModel
from pas.stats import fmt_summary, summarize
from pas.trace import describe, load_trace
from pas.util import PasError
```

- `asyncio` runs the async load generator; `Counter` counts requests per pod.
- `httpx` for the local health check; pydantic `BaseModel`, `ConfigDict`, `Field` for the strict `StaticParams` schema.
- `get_backend` picks the model-server backend from the config (llama.cpp here); `server_url` gives the URL of the target (`local` container or the `cluster` Service).
- From `deploy/cluster.py`: `apply_model_server` (kubectl apply the config's manifests and wait for the rollout), `cluster_exists`, `wait_for_scrape_targets` (every ready pod is an "up" Prometheus target), `wait_settled` (scale and wait until exactly N pods exist, all ready, none terminating), `wait_idle` (wait until Prometheus shows no replica running or queueing a request).
- From `loadgen.py`: `Planned` (one request at a planned time), `open_loop` (send a plan), `step_summary` (throughput and latency percentiles of a set of records).
- `session_check` (from `profiling/capacity.py`, page 07) re-measures the capacity profile's reference point (one request shape, one request at a time) and returns how today's speed compares with the profile's (`ratio`).
- `PromptFactory` makes prompts of exact token lengths; `RunDir` is a results folder; `require_ac_power` refuses to measure on battery; `SloModel`; `fmt_summary` for printing and `summarize` (a percentile summary of any list of numbers) for the TTFT tail that includes failures; `describe, load_trace` from `trace.py`; `PasError`.

### Lines 39–43: `StaticParams`: the settings of the static policy

```python
class StaticParams(BaseModel):
    """`autoscaler.params` for policy `static`: a fixed replica count."""

    model_config = ConfigDict(extra="forbid")
    replicas: int = Field(ge=1)
```

- The `autoscaler:` block has a `policy` name and a free-form `params` dict, because every policy needs different settings (HPA a target utilization, a predictive policy a forecast horizon, ...). The general schema can't know them, so each policy validates its own params with its own strict schema. This is the first one; Stage 5's policies follow the same pattern (like the backends' `Params` and `DrainParams`).
- `extra="forbid"`: an unknown key is an error. A typo such as `replica: 3` would otherwise be silently ignored and the replay would run with the default count, producing a wrong result labelled as right. Fail loudly (tested).
- `replicas: int = Field(ge=1)`: at least one replica; zero would make every request fail. No default here: defaults live only in `configs/base.yaml` (2).

### Lines 46–50: `replicas_for`: the replica count, or a clear error

```python
def replicas_for(cfg: Config) -> int:
    if cfg.autoscaler.policy != "static":
        raise PasError(f"autoscaler.policy={cfg.autoscaler.policy!r}: Stage 4 replays only with a fixed "
                       "replica count (policy static); autoscalers come in Stage 5")
    return StaticParams.model_validate(cfg.autoscaler.params).replicas
```

- Stage 4 only knows `static`. Any other policy name (e.g. `hpa`, `keda`) raises a `PasError` that explains autoscalers come in Stage 5, rather than replaying with a count the user didn't intend.
- `StaticParams.model_validate(cfg.autoscaler.params)` checks the params dict against the schema and returns a typed object; `.replicas` is the count.

### Lines 53–82: `replay_summary`: one dict with everything a replay produced

```python
def replay_summary(records: list[dict], replicas: int) -> dict:
    """Everything one replay produced, in one dict: load, latency, SLO attainment, placement, cost."""
    base = step_summary(records)
    n = len(records)
    # The replay's span, from the first send until the LAST request ended, successful or not
    # (step_summary's wall_s stops at the last successful one, which suits throughput, not cost).
    ends = [r["sent_mono"] + r["e2e_s"] for r in records if r.get("e2e_s") is not None]
    makespan = (max(ends) - min(r["sent_mono"] for r in records)) if ends else 0.0
    served = Counter(r.get("served_by") or "unknown" for r in records if r["ok"])
    summary = {
        **base,
        "replicas": replicas,
        # SLO attainment over ALL requests (a failed request counts as a violation).
        "slo_attainment": sum(r["slo_ok"] for r in records) / n if n else 0.0,
        "ttft_attainment": sum(r["ttft_ok"] for r in records) / n if n else 0.0,
        "tpot_attainment": sum(r["tpot_ok"] for r in records) / n if n else 0.0,
        "requests_per_pod": dict(sorted(served.items())),
        "timeouts": sum("Timeout" in (r.get("error") or "") for r in records),
        # TTFT percentiles above cover successful requests only, so they look best exactly when
        # overload is worst. Here a failed request counts with the time it was given up at: a
        # lower bound on its TTFT (it would have been at least that slow).
        "ttft_incl_failures_s": summarize(r["ttft_s"] if r["ok"] else r.get("e2e_s") for r in records),
    }
    if makespan > 0:
        summary["makespan_s"] = makespan
        # Static policy: N replicas are held for the whole replay. (Deploying and settling
        # before the clock starts are not counted; they are the same for every replica count.)
        summary["replica_seconds"] = replicas * makespan
        summary["goodput_req_per_s"] = sum(r["slo_ok"] for r in records) / makespan   # requests meeting the SLO
    return summary
```

- `base = step_summary(records)`: request counts, errors, `wall_s` (from the first send to the last successful completion, on the monotonic clock), throughput, TTFT/TPOT/end-to-end percentiles of the successful requests, and the load-generator lag check.
- The comment and the two lines after it compute the **makespan**: how long the replay kept the replicas busy, from the first send to the moment the *last* request ended, whether it succeeded or failed. `sent_mono` is when a request was sent and `e2e_s` how long it took until it finished or broke off, both on the monotonic clock (one that never jumps, unlike wall-clock time), so their sum is when it ended. `client.py` records `e2e_s` for failed requests too; `if r.get("e2e_s") is not None` skips any record without one. `max(ends) - min(sent)` is the span; with no usable records it is 0.
- Why not `wall_s` from `step_summary`: that one stops at the last *successful* request, which is right for throughput (successful requests per second) but wrong for cost. In an overloaded replay the last requests are often ones that time out after 300 s; the replicas were held during that time too, so leaving it out made the cost of overloaded (few-replica) runs look too small. `test_replay_cost_includes_a_trailing_timeout` checks this.
- `served`: requests per pod, counting only successful ones (`r["ok"]`); a failed request has no response, so no pod name. `or "unknown"` guards against a response without a model name.
- `**base` copies all of `step_summary`'s keys, then the replay-specific ones are added.
- **SLO attainment** = requests that met the SLO / *all* requests sent. The denominator includes failed requests (they have `slo_ok=False`). Dividing by successful requests only would make an overloaded deployment look better the more requests it drops. `ttft_attainment` and `tpot_attainment` split it by target, to show which one fails. A failed request counts as a violation in all three (see `judge` in `slo.py`). `sum` of booleans counts the `True`s; `if n else 0.0` avoids dividing by zero.
- `requests_per_pod`: sorted for stable output. With a working Service, load spreads roughly evenly (the functional replay saw 51/51 on two pods).
- `timeouts`: how many requests failed because the client gave up waiting (300 s, `REQUEST_TIMEOUT_S` in `client.py`). httpx names its timeout errors `ReadTimeout`, `ConnectTimeout` and so on, and the record's `error` starts with that class name, so `"Timeout" in error` counts them all. `r.get("error") or ""` turns a missing or `None` error (a successful request) into an empty string, so `in` doesn't fail. Separating timeouts from other errors shows whether failures came from overload or from something broken.
- `ttft_incl_failures_s`, and why (the comment): `ttft_s` from `step_summary` covers successful requests only. Under overload the slowest requests are exactly the ones that time out, so they vanish from the percentiles, and the TTFT tail looks *better* the worse the overload gets (a survivorship bias). This second summary keeps every request: a successful one with its real TTFT, a failed one with `e2e_s`, the time at which it was given up. For a timeout that had no first token yet, the real TTFT would have been at least that long, so the value is a **lower bound** and the true tail is at least this bad. (A request that failed *after* its first token is also counted at its give-up time, which overstates its TTFT; such failures are rare next to timeouts.)
- Only if the makespan is positive (some request was sent and ended) are the cost fields added:
- `makespan_s` is stored so the cost can be checked by hand.
- `replica_seconds = replicas x makespan`: the cost of the static deployment, N replicas held for the whole replay. As the comment says, the time spent deploying and settling before the clock starts is not counted: with a fixed count it is the same overhead for every N, so leaving it out doesn't change comparisons. (For autoscalers in Stage 5, startup time *during* the replay will count, since that is part of the waste being studied.)
- `goodput_req_per_s`: requests per second **that met the SLO**, over the same makespan. Throughput counts every completed request, even ones that were far too slow to be useful; goodput counts only useful work. It is the standard metric of LLM-serving papers (e.g. DistServe) and the one autoscalers should maximize per unit of cost.

### Lines 85–107: `replay`: check everything that can fail cheaply, first

```python
def replay(cfg: Config, target: str, check: bool = False) -> RunDir:
    """`pas replay`: one trace window against a fixed replica count.

    check=True first re-measures the profile's reference point
    (profiling.capacity.session_check) and saves it with the results, so each
    replay records how the machine was performing at that moment. The laptop
    varies ~30% between sessions (NOTES.md, Stage 3). With idle replicas, the
    one-request-at-a-time check behaves like the single replica the profile used.
    """
    power = require_ac_power(cfg)
    backend = get_backend(cfg)
    url = server_url(cfg, target)
    trace = load_trace(cfg)
    if not trace:
        raise PasError("the configured trace window holds no requests; check trace.window_start_s")
    slo = SloModel.from_profile(cfg)
    # Each replica must fit max_concurrency requests of the largest allowed size at once;
    # otherwise long requests fail or stall because of the KV-cache size, not the load.
    need = backend.max_concurrency * (cfg.trace.max_input_tokens + cfg.trace.max_output_tokens)
    if backend.kv_capacity_tokens < need:
        raise PasError(f"KV cache too small: {backend.kv_capacity_tokens} token positions per replica, but "
                       f"{backend.max_concurrency} requests x ({cfg.trace.max_input_tokens} + "
                       f"{cfg.trace.max_output_tokens}) tokens may run at once ({need})")
```

- `check`: whether to run a **session check** first: re-measure the capacity profile's reference request shape now, one request at a time, and compare its speed with the profile's (the `ratio`). It is off by default so a quick `pas replay` doesn't pay its cost of about 2 minutes (30 one-at-a-time requests of the 128/128 reference shape at ~3.5 s each, plus preparing their prompts); `pas replay --session-check` and the Stage 4 script turn it on. Why it matters: this laptop varies ~30% between sessions, so two replays can only be compared if the machine performed alike during both.
- The docstring's last sentence answers an obvious worry: the profile was measured on one replica, but a replay may have four. The check sends one request at a time through the Service to replicas that are otherwise idle, so whichever replica answers, it sees the same conditions the single profiled replica did.
- `power = require_ac_power(cfg)`: on battery the CPU is throttled, so measuring is refused (unless the config allows it, for functional tests); the power source is recorded.
- `backend`, `url`: the server type and the address to send to.
- `trace = load_trace(cfg)`; an empty window is a user error with a hint (most likely a `window_start_s` in a quiet period or beyond the end).
- `slo = SloModel.from_profile(cfg)`: fails right here, before anything is deployed, if scaled mode has no capacity profile to fit.
- The **KV-cache check** (the comment and the lines after it). The *KV cache* is the server's memory for the attention keys and values of every token of every running request: one "token position" per prompt or output token. With llama.cpp, `ctx_size` is the total number of positions one replica has, shared by all its slots (`backend.kv_capacity_tokens`), and `parallel` is how many requests run at once (`backend.max_concurrency`). The largest request the trace can send is `max_input_tokens + max_output_tokens` = 2048 + 512 = 2560 positions, so in the worst case 4 of them need 4 x 2560 = 10240. With the old `ctx_size` of 8192 such requests would have failed or stalled for lack of KV space, and the replay would have blamed the load. So `ctx_size` was raised to 10240 (`configs/base.yaml`), and any config where the worst case doesn't fit is refused here, before anything is deployed. The numbers come from the backend's properties, not from llama.cpp names, so another backend only has to say what its capacity and batch limit are (`tests/test_stage4.py` checks the refusal).

### Lines 108–123: `replay`: bring the deployment to the right state

```python
    if target == "cluster":
        if not cluster_exists(cfg):
            raise PasError("no cluster; run: uv run pas cluster up")
        replicas = replicas_for(cfg)
        apply_model_server(cfg)
        wait_settled(cfg, replicas)
        if not wait_for_scrape_targets(cfg):
            raise PasError("Prometheus is not scraping every replica; the replay would go unrecorded")
        if not wait_idle(cfg):
            raise PasError("replicas are still busy with earlier requests after 15 minutes")
    else:
        replicas = 1
        try:
            httpx.get(url + backend.container_spec().health_path, timeout=5).raise_for_status()
        except httpx.HTTPError as e:
            raise PasError(f"no healthy model server at {url} ({e}); run: uv run pas serve") from e
```

- On the cluster: there must be one; get the static replica count (validating `params`); `apply_model_server(cfg)` makes the Deployment match exactly this config (image, resources, arguments), so the measured replicas are the ones described by the saved config; `wait_settled(cfg, replicas)` scales and waits until exactly N pods exist and are Ready, with none still terminating; then `wait_for_scrape_targets` waits until Prometheus scrapes every pod. If that times out, the replay is refused: its server-side metrics would be missing.
- `wait_idle(cfg)`: wait (up to 15 minutes, its default) until Prometheus shows no request running or queued on any replica. Why: a previous replay may have left work behind, e.g. requests whose client already timed out, if the server keeps processing them. Pods that survive between replays (same Deployment, only the count changes) would still be busy with that work, and the next replay would start on slower replicas. If they are still busy after 15 minutes, something is wrong, and the replay is refused rather than measured.
- These four steps are the **apply / settle / scrape / idle** sequence every measurement starts with: never measure a deployment that is still changing or still busy.
- Locally (`target == "local"`, the single `pas serve` container): one replica by definition. A quick `GET` on the backend's health path (5 s timeout) confirms a server is up; `raise_for_status()` turns an HTTP error status into an exception. Any `httpx.HTTPError` becomes a `PasError` that says to run `pas serve`. `from e` keeps the original error attached for debugging.

### Lines 125–134: `replay`: open the results folder and save the context first

```python
    session = session_check(cfg, url) if check else None
    out = RunDir(cfg, "replay")
    window = describe(cfg, trace)
    out.write_json("trace_window.json", window)
    out.write_json("slo.json", slo.describe())
    if session:
        out.write_json("session_check.json", session)
    print(f"replay: {window['requests']} requests over {window['replay_duration_s']:g} s "
          f"({window['mean_rate_per_s']:.2f} req/s, peak {window['peak_rate_per_s_10s']:.1f} req/s), "
          f"{replicas} replica(s) on {target}, power={power}\nresults -> {out.path}")
```

- `session = session_check(cfg, url) if check else None`: the session check runs here, after the replicas are deployed, settled and healthy (it needs a working server) and before the replay, so it describes the machine right before this measurement. It sends its requests to the same `url` as the replay. `None` means no check was asked for.
- `RunDir(cfg, "replay")` creates `results/<timestamp>_replay_<experiment.name>/` and saves the resolved config and environment (git commit, image, model) in it.
- `trace_window.json`: `describe` of the schedule (rate, peak, CV, lengths, clamped counts), so every result says which traffic it saw.
- `slo.json`: the SLO in effect, including the fitted idle-TTFT line.
- `session_check.json`: the session check, if one was run.
- These are written *before* the replay, so even a replay that crashes leaves a folder that says what was attempted (and, since each request's record is written as it ends, everything measured up to the crash).
- The print gives the request count, duration, mean and peak rate, replica count, target, power source and the results path. `:g` prints a number without trailing zeros (1200, not 1200.0).

### Lines 136–141: `replay`: prepare every prompt before the clock starts

```python
    print("preparing prompts of exact token lengths ...")
    factory = PromptFactory(url, backend, cfg.experiment.seed)
    plan = [Planned(r.t, factory.make(r.input_tokens), r.output_tokens,
                    tags={"trace_t": r.trace_t, "trace_model": r.model, "log_type": r.log_type, "copy": r.copy,
                          "input_tokens": r.input_tokens, "output_tokens": r.output_tokens})
            for r in trace]
```

- `PromptFactory(url, backend, seed)` builds unique prompts of exact token lengths by asking the server's tokenizer (`prompts.py`). Seeded, so the same replay gets the same prompts.
- One `Planned` per trace request: its send time `r.t`, a fresh prompt of `r.input_tokens` tokens, and the output length to force, `r.output_tokens`.
- `tags`: extra fields copied into the request's record: where it came from in the trace (`trace_t`, model, log type, copy number) and its intended lengths. `input_tokens` is needed later to compute the request's own TTFT limit.
- For 603 requests this takes a while (a few tokenizer calls per prompt), which is exactly why it happens here and not during the timed replay.

### Lines 143–149: `replay`: send the trace, judge and save every request as it ends

```python
    print("replaying ...")
    def judge_and_save(r: dict) -> None:
        # Called as each request ends: a crash mid-replay keeps everything measured so far.
        r.update(slo.judge(r["input_tokens"], r["ttft_s"], r["tpot_s"], completed=r["ok"]))
        out.append_jsonl("requests.jsonl", r)

    records = asyncio.run(open_loop(url, backend, plan, on_record=judge_and_save, replicas=replicas))
```

- `def judge_and_save(r)`: a small function defined inside `replay`, so it can use `slo` and `out` from there. It is handed to `open_loop` as `on_record`, which calls it with each record the moment that request ends (page 06).
- Why (the comment): a replay lasts about 20 minutes. Records used to be judged and written only after the whole replay returned, so a crash at minute 19 lost all 19 minutes. Now each request is on disk as soon as it is done.
- `r.update(slo.judge(...))` adds `ttft_ok`, `tpot_ok`, `slo_ok` to the record, using its intended prompt length. `completed=r["ok"]` tells the judge whether the request finished; a failed request (`ttft_s=None`, or one that broke after its first token) is judged a violation. Because `r` is the same dict object `open_loop` keeps in its list, the verdicts are also in `records` afterwards, which `replay_summary` needs.
- `append_jsonl("requests.jsonl", r)`: one JSON line per request with everything (timing, verdicts, pod, trace metadata). Any metric can be recomputed later from this file without re-running the replay. The lines are in **completion order**, not schedule order (they used to be sorted before writing); analysis sorts by `sched_offset_s` or `sent_at` when order matters.
- `asyncio.run(open_loop(...))` sends each planned request at its offset from now, each on a new connection, and returns all records once every request has finished or failed. `replicas=replicas` is an extra tag stored in every record. An unexpected error inside one request becomes a failed record (page 06) instead of ending the replay.
- Client timeouts: `client.py` gives up on a request after `REQUEST_TIMEOUT_S` = 300 s. Such a request is recorded as an error, and so counts as an SLO violation. But the server may keep processing the abandoned request after the client left (whether llama.cpp stops is an open question in NOTES.md). If it doesn't, that is wasted work that still slows down other requests: a candidate waste category for Phase 4.

### Lines 151–170: `replay`: write and print the summary

```python
    summary = replay_summary(records, replicas)
    out.write_json("summary.json", summary)
    print(f"\n  requests        {summary['ok']}/{summary['requests']} ok"
          + (f", {summary['errors']} errors" if summary.get("errors") else ""))
    print(f"  SLO attainment  {summary['slo_attainment']:.1%}  (TTFT {summary['ttft_attainment']:.1%}, "
          f"TPOT {summary['tpot_attainment']:.1%})")
    if session:
        print(f"  machine         {session['ratio']:.0%} of the profile's reference throughput")
    if summary.get("ok"):
        print(f"  TTFT            {fmt_summary(summary['ttft_s'], 1000, 'ms')}   p99 {summary['ttft_s']['p99'] * 1000:.0f}ms"
              "  (successful requests)")
        print(f"  TTFT, all       {fmt_summary(summary['ttft_incl_failures_s'], 1000, 'ms')}  "
              f"(failures counted at give-up time; {summary['timeouts']} timeouts)")
        print(f"  TPOT            {fmt_summary(summary['tpot_s'], 1000, 'ms')}")
        print(f"  cost            {summary['replica_seconds']:.0f} replica-seconds; "
              f"goodput {summary['goodput_req_per_s']:.2f} req/s")
    print(f"  per pod         {summary['requests_per_pod']}")
    if summary.get("generator_lagging"):
        print("  WARNING: the load generator fell behind the schedule; the trace was not replayed faithfully")
    return out
```

- `summary.json` holds `replay_summary`.
- The printout: successful/total requests (and errors if any); SLO attainment overall and per target, as percentages (`:.1%` multiplies by 100 and adds `%`); if a session check ran, the machine's speed relative to the profile (e.g. `92%` means 8% slower than when the profile was measured; `:.0%` prints a percentage without decimals); TTFT and TPOT percentiles in ms (`fmt_summary(s, 1000, "ms")` scales seconds to milliseconds) plus TTFT p99, the tail users notice; the first TTFT line is labelled "(successful requests)" and is followed by a second, `TTFT, all`, which counts failed requests at their give-up time and gives the number of timeouts, so a tail that only looks good because the worst requests timed out is visible right in the printout (two adjacent string literals, as in the first `print`, are joined by Python into one); cost in replica-seconds and goodput; requests per pod.
- The latency and cost lines only print if at least one request succeeded (otherwise those keys don't exist).
- `generator_lagging`: if the load generator itself sent requests late (p95 lag above `MAX_LAG_S`, 0.1 s), the trace was not replayed as recorded and the result describes a different load. This is flagged loudly so a slow client isn't mistaken for a slow server.
- Returns the results folder.

### Design notes

- **Static first.** A fixed replica count is the simplest policy and the baseline for every comparison: "N replicas always on" is what you do without autoscaling. Plotting SLO attainment against replica-seconds for N = 1..4 gives the static trade-off curve that Stage 5 policies must improve on.
- **Settings schema per policy.** `StaticParams` (strict) is the template for every autoscaler's params; a typo can't silently change an experiment.
- **Nothing unmeasured.** Apply, settle and scrape before the first request; prompts prepared before the clock; generator lag checked; config, window, SLO and session saved with the result.
- **Failures count.** SLO attainment and goodput use all requests sent, so dropping requests can't make a policy look better. Timed-out requests (300 s) count as violations, are counted separately (`timeouts`), and appear in the TTFT tail at their give-up time (`ttft_incl_failures_s`). Whether the server keeps working on them is an open question; `wait_idle` makes sure such leftover work is finished before the next replay starts.
- **A crash keeps its data.** Each record is judged and written as its request ends, and one request's unexpected error is recorded instead of ending the replay.
- **The worst case must fit.** The replay refuses a config whose KV cache can't hold `max_concurrency` requests of the largest allowed size, so failures measure load, not a too-small cache.
- **Per-request placement.** `served_by` in every record shows how the Service spread load. This matters for scale-down: victim selection and drain/migrate decisions need to know which requests are on which replica.
- **Cost covers the whole replay.** Replica-seconds use the makespan, from the first send to the last request's end, including requests that timed out. Deploy and settle time before the clock starts is not included; with static replicas it is the same overhead for every N, so comparisons hold.

## `scripts/stage4/replay_fixed.py`

**What this file is for.** It runs the Stage 4 measurement in one go: the default trace window replayed against 1, 2, 3 and 4 fixed replicas, each count twice, in the order 1, 2, 3, 4, 4, 3, 2, 1, with a session check before every replay; finally it puts the cluster back into the state the base config describes. Like `scripts/stage3/measure_all.py` it is a plain script (no functions to import, no `main`), meant to be started once (overnight) and left alone for about 3 hours.

**Where it fits.** It calls `replay.replay(cfg, "cluster", check=True)` eight times; `replay` itself deploys and settles each replica count and runs `profiling.capacity.session_check` before replaying. At the end it calls `deploy.cluster.restore_base_config` to restore the base config, replica count included. Each replay writes its own results folder under `results/` (named `..._replay_stage4`) with its own session check inside. The findings go into NOTES.md, Stage 4.

### Lines 1–14: Docstring: the order, the checks, and the conditions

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

- One session: all replays are measured in one sitting, because comparisons are only valid within a session (NOTES.md, Stage 3: ~30% between sessions, 2-5% within one).
- The order **1, 2, 3, 4, 4, 3, 2, 1** is an *ABBA* design (named after the pattern A, B, B, A). Suppose the machine slowly gets slower over the 3 hours (it warms up, a background task starts). Run 1, 2, 3, 4 only once and the 4-replica run would always be the latest and slowest-machine one, so part of the "effect of 4 replicas" would really be the drift. Running every count once in the first half and once in the second half, in mirrored order, gives every count the same average position in time; a steady (linear) drift then shifts all counts equally and cancels out of the comparison. It also gives two measurements per count, so the spread between them shows how noisy the result is.
- "Every replay first re-measures the profile's reference point": the capacity profile's reference request shape, one request at a time, compared with the profile (the session check). Each results folder therefore records how fast the machine was right before that replay, so a replay measured on a slower machine can be spotted, and the drift over the night can be read from the eight checks.
- About 3 hours: 8 replays of the 20-minute window plus deploying, preparing prompts and checking. Conditions: plugged in, Windows power mode "Best performance" (which the battery check can't see), nothing else running. These are the project's measurement hygiene rules.
- Usage: the cluster must already be up (`pas cluster up`).

### Lines 16–20: Imports

```python
import sys

from pas.config import load_config
from pas.deploy.cluster import restore_base_config
from pas.replay import replay
```

- `sys` to change how output is buffered.
- `load_config` builds each replay's config; `restore_base_config` (`cluster.py`, page 03) restores the base config at the end; `replay` does everything else (deploy, settle, session check, replay, results). The script no longer needs `server_url`, `wait_settled` or `session_check` itself, because `replay(..., check=True)` does those steps.

### Lines 22–26: Line-buffered output, and the replay order

```python
# Print each line as soon as it's written, even into a log file.
sys.stdout.reconfigure(line_buffering=True)

COUNTS = [1, 2, 3, 4]               # 4 x 4 CPUs is all the laptop can host
ORDER = COUNTS + COUNTS[::-1]       # ABBA: 1, 2, 3, 4, 4, 3, 2, 1
```

- When Python's output goes to a file or pipe (e.g. `... > log.txt`), it is buffered in large blocks, so a log of a 3-hour run would show nothing for minutes and could lose its tail on a crash. `reconfigure(line_buffering=True)` writes every line as soon as it is complete.
- `COUNTS = [1, 2, 3, 4]`: each replica gets 4 CPUs (`hardware.cpus_per_replica`), and 4 x 4 = 16 of the laptop's 20 logical CPUs is the most the cluster can host; the other 4 are left for Kubernetes, monitoring and the replayer itself (`cluster.max_replicas: 4` in `configs/base.yaml`). With 0.5 req/s mean and ~1.6 req/s peaks, one replica (usable rate 0.47 req/s for short 128/128 requests, 0.26 or less for longer ones, NOTES.md Stage 4) should be overloaded and four should mostly cope, so the range spans the interesting part of the trade-off.
- `ORDER = COUNTS + COUNTS[::-1]`: `[::-1]` is a slice with step -1, i.e. the list reversed (`[4, 3, 2, 1]`); `+` joins two lists. The result is the ABBA order from the docstring.

### Lines 28–35: The measurement, and always restoring the base configuration

```python
try:
    for i, n in enumerate(ORDER, 1):
        print(f"\n=== [{i}/{len(ORDER)}] replay with {n} replica(s) ===")
        cfg = load_config(sets=["experiment.name=stage4", f"autoscaler.params.replicas={n}"])
        replay(cfg, "cluster", check=True)
finally:
    restore_base_config()   # leave the cluster as the base config describes it, replica count included
    print("cluster restored to the base config")
```

- `try:` so that the `finally` block runs even if something fails or the run is interrupted with Ctrl+C.
- `enumerate(ORDER, 1)` gives each replica count with a counter starting at 1, for the progress header `[i/8]`.
- `load_config(sets=[...])` loads `configs/base.yaml` plus overrides, like `--set` on the command line. `experiment.name=stage4` names the results folders; `autoscaler.params.replicas=N` sets the static replica count. Building each config from the base (rather than mutating one object) means every replay's saved config is complete and differs from the others only in the replica count.
- `replay(cfg, "cluster", check=True)`: deploys the config, scales to `n` replicas and waits until they are settled and scraped, runs the session check against those idle replicas, then replays the whole window and writes the results folder, with `session_check.json` inside. Because every replay carries its own check, nothing has to be copied from the log by hand.
- `finally:` runs whether the `try` block succeeded, raised, or was interrupted.
- `restore_base_config()`: re-apply the base config's manifests *and* scale back to its `initial_replicas`, so the cluster ends in the state `configs/base.yaml` describes, not stuck at 4 replicas holding 16 CPUs. Later commands then start from a known state. The explicit scale matters: this used to be `apply_model_server(load_config())` alone, but `kubectl apply` leaves a replica count set with `kubectl scale` untouched when the manifest's own count hasn't changed, so the restore didn't actually restore the count. The same helper is used by `scripts/stage3/measure_all.py`.

### Design notes

- **Same session, a check per replay.** The laptop's day-to-day variation (~30%) is bigger than many effects worth measuring, so all replica counts are compared within one session, and each result records the machine's speed right before it.
- **One window, four counts.** Every replay sees the identical schedule (same seed), so differences come from the replica count alone.
- **ABBA order.** Each count runs once early and once late, so a slow steady drift affects all counts alike, and the two runs per count show the spread. A drift that is not steady (e.g. a sudden slowdown in the middle) is not cancelled; the per-replay session checks are there to reveal it. Stage 5 will interleave policies the same way.
- **Clean exit.** `finally` restores the base config, replica count included, even after a failure, so a crash can't leave the cluster in an unexpected state for the next experiment.

## `tests/test_stage4.py`

**What this file is for.** Unit tests for everything Stage 4 added that can be checked without Docker or a cluster: the line fit and the SLO model, the re-judging of stored capacity results, trace loading (window, filters, clamping, compression, rate scaling, seeding, the sub-second spread), `describe`, the replay summary (including timeouts in the TTFT tail), the static policy's params, the chain that lets each response reveal which pod served it, `open_loop` saving each record as it ends and surviving errors, the KV-cache check, waiting for idle replicas, and the analysis of finished replays (`pas analyze`: recomputing from records, the machine adjustment, refusing a wrong folder, writing charts and the table). Each test pins down one rule, so breaking the rule fails one clearly named test.

**Where it fits.** Run with `uv run pytest -q` (part of the "after changing code" checklist in CLAUDE.md). It imports `pas.config`, `pas.slo`, `pas.trace`, `pas.replay`, `pas.loadgen`, `pas.client`, `pas.profiling.capacity`, `pas.backends`, `pas.deploy.manifests`, `pas.cli`, `pas.deploy.cluster`, `pas.analysis`, `pas.results` and `pas.util` (for `PasError`). Trace tests write a tiny synthetic CSV in BurstGPT format into pytest's temporary folder, so the 52 MB real trace is not needed.

### Lines 1–9: Docstring and imports

```python
"""Stage 4 tests: SLO model, capacity re-judging, trace loading, replay summaries. No cluster needed."""

import math

import pydantic
import pytest

from pas.config import load_config
from pas.slo import SloModel, fit_line
```

- The docstring states the scope and that no cluster is needed.
- `pydantic` so `test_static_policy_params` can name the exact error a schema violation raises (`pydantic.ValidationError`).
- `math` for `isclose`; `pytest` for `approx`, `raises` and the fixtures; `load_config` builds real configs from `configs/base.yaml` plus overrides, so the tests use the same defaults and schema as real runs; `SloModel` and `fit_line` are used by several tests. Other imports happen inside the tests that need them.

### Lines 12–17: `test_fit_line`

```python
def test_fit_line():
    a, b = fit_line([(0, 1.0), (10, 3.0), (20, 5.0)])
    assert a == pytest.approx(1.0) and b == pytest.approx(0.2)
    assert fit_line([(5, 2.0)]) == (2.0, 0.0)          # one point: flat line
    with pytest.raises(ValueError):
        fit_line([])
```

- Three points exactly on `y = 1 + 0.2x` must give `a = 1`, `b = 0.2`. `pytest.approx` compares floating-point numbers with a small tolerance, since `0.2` can't be represented exactly in binary.
- One point gives a flat line through it; no points raises `ValueError`.
- Catches: a wrong slope or intercept formula (e.g. dividing by `n` in one place and not the other), and a crash or nonsense for the one-point case that `capacity.mix_slo` depends on.

### Lines 20–31: `test_scaled_slo_limits_grow_with_prompt_length`

```python
def test_scaled_slo_limits_grow_with_prompt_length():
    cfg = load_config(sets=["slo.mode=scaled", "slo.ttft_scale=5", "slo.tpot_ms=100"])
    slo = SloModel(cfg, [(100, 0.5), (1100, 4.5)])     # idle TTFT = 0.1 + 0.004 * tokens
    assert slo.ttft_limit_s(100) == pytest.approx(2.5)
    assert slo.ttft_limit_s(1100) == pytest.approx(22.5)
    assert slo.judge(100, 2.4, 0.05) == {"ttft_ok": True, "tpot_ok": True, "slo_ok": True}
    assert slo.judge(100, 2.6, 0.05)["slo_ok"] is False
    assert slo.judge(100, 1.0, 0.2)["tpot_ok"] is False
    assert slo.judge(100, None, None) == {"ttft_ok": False, "tpot_ok": False, "slo_ok": False}   # failed request
    # Broke mid-stream: a fast first token, but the request never completed.
    assert slo.judge(100, 0.5, 0.01, completed=False)["slo_ok"] is False
    assert slo.judge(100, 1.0, None)["tpot_ok"] is True       # 1-token output: TPOT not judged
```

- `judge(100, 0.5, 0.01, completed=False)`: a request with a fast first token that then broke mid-stream must still be a violation.
- Config: scaled mode, scale 5, TPOT 100 ms. Two idle points (100 tokens 0.5 s, 1100 tokens 4.5 s) define idle TTFT `0.1 + 0.004 x tokens`.
- Limits: 5 x 0.5 = 2.5 s at 100 tokens, 5 x 4.5 = 22.5 s at 1100. Proves the limit really grows with prompt length.
- `judge`: 2.4 s passes and 2.6 s fails at 100 tokens (just inside and just outside 2.5 s); a TPOT of 0.2 s fails the 0.1 s limit; `(None, None)`, a failed request, must fail **all three** verdicts (comparing the whole dict, not just `slo_ok`, pins down that a failure also counts against TPOT); `(1.0, None)`, a 1-token output, passes TPOT.
- Catches: using a fixed limit in scaled mode, forgetting the scale factor, a ms/s mix-up, a wrong comparison at the limit, treating a failed request as OK (or as passing TPOT, which would overstate TPOT attainment), or failing every 1-token output.

### Lines 34–36: `test_fixed_slo_ignores_prompt_length`

```python
def test_fixed_slo_ignores_prompt_length():
    slo = SloModel(load_config(sets=["slo.mode=fixed", "slo.ttft_ms=2000"]))
    assert slo.ttft_limit_s(10) == slo.ttft_limit_s(10_000) == 2.0
```

- In fixed mode the limit is `ttft_ms / 1000` = 2.0 s for 10 and for 10,000 tokens (Python's chained `==` checks all three are equal).
- Catches: a fixed-mode path that accidentally uses the length, or forgets the ms-to-s conversion.

### Lines 39–43: `test_scaled_slo_without_measurements_fails_loudly`

```python
def test_scaled_slo_without_measurements_fails_loudly():
    from pas.util import PasError

    with pytest.raises(PasError):
        SloModel(load_config(sets=["slo.mode=scaled"]), [])
```

- Scaled mode with an empty point list must raise `PasError` (the user-facing error that says to run `pas profile capacity`).
- Catches: a silent fallback (e.g. to a fixed limit or a zero idle TTFT, which would make every request a violation) when the profile is missing.

### Lines 46–59: `test_judge_capacity_recomputes_usable_rate`

```python
def test_judge_capacity_recomputes_usable_rate():
    from pas.profiling.capacity import judge_capacity

    mix = {"input_tokens": 128, "max_req_per_s": 1.0, "closed_loop": [{"concurrency": 1, "ttft_p50_s": 0.5}],
           "open_loop": [
               {"rate_per_s": 0.2, "errors": 0, "ttft_p95_s": 1.0, "tpot_p95_s": 0.03},
               {"rate_per_s": 0.3, "errors": 0, "ttft_p95_s": 3.0, "tpot_p95_s": 0.03},   # > 5 x 0.5
               {"rate_per_s": 0.4, "errors": 0, "ttft_p95_s": 2.0, "tpot_p95_s": 0.03},   # lucky pass
           ]}
    out = judge_capacity(load_config(sets=["slo.mode=scaled", "slo.ttft_scale=5"]), {"m": mix})["m"]
    assert [e["meets_slo"] for e in out["open_loop"]] == [True, False, True]
    assert out["max_rate_meeting_slo"] == 0.2            # a pass above a fail doesn't count
    assert out["ttft_limit_s"] == pytest.approx(2.5)
    assert math.isclose(out["open_loop"][0]["rate_per_s"], 0.2)
```

- A hand-made capacity result for one shape: 128-token prompts, idle TTFT 0.5 s (so the limit is 5 x 0.5 = 2.5 s), and three open-loop steps: 0.2 req/s (p95 TTFT 1.0 s, passes), 0.3 req/s (3.0 s, fails) and 0.4 req/s (2.0 s, a "lucky pass": noise made a higher rate look fine).
- `judge_capacity` must mark the steps `[True, False, True]`, and the usable rate (`max_rate_meeting_slo`) must be 0.2: the highest rate such that it *and every lower rate* passed. The lucky pass at 0.4 doesn't count.
- It also stores the TTFT limit used (2.5 s) so the profile file says what "usable" was judged against.
- Catches: taking the maximum passing rate (0.4, too optimistic), or not recomputing verdicts from the stored percentiles under the current SLO.

### Lines 62–69: `test_usable_rate_never_exceeds_the_closed_loop_maximum`

```python
def test_usable_rate_never_exceeds_the_closed_loop_maximum():
    from pas.profiling.capacity import judge_capacity

    ok = {"errors": 0, "ttft_p95_s": 0.1, "tpot_p95_s": 0.01}
    mix = {"input_tokens": 512, "max_req_per_s": 0.25, "closed_loop": [{"concurrency": 1, "ttft_p50_s": 2.0}],
           "open_loop": [{"rate_per_s": 0.2, **ok}, {"rate_per_s": 0.3, **ok}]}   # 0.3 "passes" above max
    out = judge_capacity(load_config(sets=["slo.mode=scaled"]), {"m": mix})["m"]
    assert out["max_rate_meeting_slo"] == 0.25
```

- A shape whose closed-loop maximum is 0.25 req/s, but whose open-loop steps at 0.2 and 0.3 both "pass" (generous limit: 5 x 2.0 s = 10 s).
- The usable rate must be capped at 0.25. Above the closed-loop maximum the queue grows without bound; a ~30-request step under a generous limit just ends before it shows (seen for 512-token prompts, NOTES.md Stage 4).
- Catches: removing the `min(max_ok, max_req_per_s)` cap, which would overstate capacity per replica and make autoscalers that use the profile provision too few replicas.

### Lines 72–83: Trace tests: `_trace_cfg` writes a synthetic BurstGPT file

```python
# ---------------------------------------------------------------- trace loading

def _trace_cfg(tmp_path, monkeypatch, rows, **sets):
    """A config pointing at a small synthetic BurstGPT-format CSV in tmp_path."""
    from pas import trace

    path = tmp_path / "t.csv"
    path.write_text("Timestamp,Model,Request tokens,Response tokens,Total tokens,Log Type\n"
                    + "".join(f"{t},{m},{i},{o},{i + o},API log\n" for t, m, i, o in rows))
    monkeypatch.setattr(trace, "REPO_ROOT", tmp_path)
    sets.setdefault("spread_within_second", "false")   # exact times, unless a test asks for the spread
    return load_config(sets=["trace.path=t.csv", *[f"trace.{k}={v}" for k, v in sets.items()]])
```

- A helper, not a test (no `test_` prefix). It writes a CSV with BurstGPT's exact header, one line per `(timestamp, model, prompt tokens, output tokens)` tuple, with `Total tokens` and `Log Type` filled in.
- `tmp_path` is a pytest fixture: a fresh temporary folder per test. `monkeypatch` is a fixture that changes something for one test and undoes it afterwards; here it points `trace.REPO_ROOT` at the temporary folder, so `trace.path=t.csv` resolves to the synthetic file.
- `sets.setdefault("spread_within_second", "false")`: `setdefault` adds the key only if the caller didn't pass it. With the spread off, a request stamped 40 is sent at exactly 40 (minus the window start), so the other trace tests can assert exact times; the test of the spread itself passes `spread_within_second="true"`.
- `**sets` turns keyword arguments into `--set trace.<key>=<value>` overrides, e.g. `window_start_s=10` becomes `trace.window_start_s=10`.

### Lines 86–87: `ROWS`: six requests that exercise every rule

```python
ROWS = [(5, "ChatGPT", 100, 10), (10, "GPT-4", 200, 0), (20, "ChatGPT", 5000, 2000), (30, "ChatGPT", 0, 5),
        (40, "GPT-4", 300, 30), (60, "ChatGPT", 400, 40)]
```

- t=5: before most windows. t=10: 0 response tokens (failed upstream). t=20: 5000/2000 tokens, longer than the clamps. t=30: 0 prompt tokens. t=40: a GPT-4 request. t=60: after a 40-second window starting at 10.

### Lines 90–100: `test_window_filters_and_clamps`

```python
def test_window_filters_and_clamps(tmp_path, monkeypatch):
    from pas.trace import load_trace

    cfg = _trace_cfg(tmp_path, monkeypatch, ROWS, window_start_s=10, window_duration_s=40,
                     max_input_tokens=2048, max_output_tokens=512)
    reqs = load_trace(cfg)
    # t=10 failed (0 response tokens) is skipped; t=60 is outside [10, 50).
    assert [r.trace_t for r in reqs] == [20, 30, 40]
    assert [r.t for r in reqs] == [10, 20, 30]                       # relative to the window start
    assert (reqs[0].input_tokens, reqs[0].output_tokens) == (2048, 512)  # clamped
    assert reqs[1].input_tokens == 1                                 # 0 prompt tokens -> at least 1
```

- Window `[10, 50)`, clamps 2048/512.
- Kept: 20, 30, 40. Dropped: 5 (before the window), 10 (failed; `skip_failed` is on by default), 60 (outside; the end is exclusive).
- Times are relative to the window start: 10, 20, 30.
- The 5000/2000 request is clamped to 2048/512, and the 0-token prompt is raised to 1.
- Catches: an off-by-one at the window edges, absolute instead of relative times, a missing clamp (the laptop would try a 5000-token prompt), and a 0-token prompt that the server would reject.

### Lines 103–109: `test_model_filter_and_compression`

```python
def test_model_filter_and_compression(tmp_path, monkeypatch):
    from pas.trace import load_trace

    cfg = _trace_cfg(tmp_path, monkeypatch, ROWS, window_start_s=0, window_duration_s=100,
                     time_compression=2, models="[GPT-4]", skip_failed="false")
    reqs = load_trace(cfg)
    assert [r.trace_t for r in reqs] == [10, 40] and [r.t for r in reqs] == [5, 20]   # half the time
```

- Whole file as the window, compression 2, only GPT-4, and `skip_failed=false`.
- The two GPT-4 rows (10 and 40) are kept, including the failed one at t=10 because skipping is off. Their replay times are halved: 5 and 20.
- `models="[GPT-4]"`: `--set` values are parsed as YAML, so this becomes a one-element list.
- Catches: a model filter that does nothing, compression applied the wrong way (multiplying), and `skip_failed=false` being ignored.

### Lines 112–125: `test_rate_scale_thins_and_copies_reproducibly`

```python
def test_rate_scale_thins_and_copies_reproducibly(tmp_path, monkeypatch):
    from pas.trace import load_trace

    many = [(t, "ChatGPT", 100, 10) for t in range(1000)]
    half = load_trace(_trace_cfg(tmp_path, monkeypatch, many, window_start_s=0, window_duration_s=1000, rate_scale=0.5))
    assert 430 < len(half) < 570                                    # ~50% kept
    assert half == load_trace(_trace_cfg(tmp_path, monkeypatch, many, window_start_s=0,
                                         window_duration_s=1000, rate_scale=0.5))   # same seed, same result
    double = load_trace(_trace_cfg(tmp_path, monkeypatch, many, window_start_s=0, window_duration_s=1000,
                                   rate_scale=2, duplicate_jitter_s=1.0))
    assert len(double) == 2000 and sum(r.copy for r in double) == 1000
    copies = [r for r in double if r.copy]
    assert all(0 <= r.t - (r.trace_t - 0) <= 1.0 for r in copies)  # copies shifted by at most the jitter
    assert [r.t for r in double] == sorted(r.t for r in double)
```

- 1000 requests, one per second.
- `rate_scale=0.5` must keep about half. The bounds 430-570 are about 4.4 standard deviations either side of 500 (for 1000 coin flips the standard deviation is ~16), so the test can't fail by chance in practice, yet catches "keeps all" or "keeps none".
- Loading again with the same config must give an identical list (dataclass equality compares every field). This is the reproducibility guarantee of the seeded generator.
- `rate_scale=2` with 1 s jitter: exactly 2000 requests, 1000 of them copies (`copy=1`; `sum` of the copy numbers is 1000).
- Every copy is shifted by 0 to 1 s from its original's trace time (with window start 0 and no compression, `t` should equal `trace_t` plus jitter).
- The result is sorted by `t`.
- Catches: an unseeded generator (two loads would differ), wrong rounding of fractional rates, copies at the identical instant or shifted by more than the jitter, and an unsorted schedule (which would make the load generator send late requests early).

### Lines 128–134: `test_missing_trace_file_is_a_user_error`

```python
def test_missing_trace_file_is_a_user_error(tmp_path, monkeypatch):
    from pas import trace
    from pas.util import PasError

    monkeypatch.setattr(trace, "REPO_ROOT", tmp_path)
    with pytest.raises(PasError):
        trace.load_trace(load_config(sets=["trace.path=nope.csv"]))
```

- With `REPO_ROOT` pointing at an empty temporary folder, a missing `nope.csv` must raise `PasError` (whose message says to run `pas fetch-trace`), not a raw `FileNotFoundError`.

### Lines 137–145: `test_describe_window`

```python
def test_describe_window(tmp_path, monkeypatch):
    from pas.trace import describe, load_trace

    cfg = _trace_cfg(tmp_path, monkeypatch, [(t, "ChatGPT", 100, 10) for t in range(0, 100, 2)],
                     window_start_s=0, window_duration_s=100)
    d = describe(cfg, load_trace(cfg))
    assert d["requests"] == 50 and d["mean_rate_per_s"] == pytest.approx(0.5)
    assert d["interarrival_cv"] == pytest.approx(0.0)              # perfectly regular arrivals
    assert d["peak_rate_per_s_10s"] == pytest.approx(0.5)
```

- 50 requests exactly 2 s apart over a 100 s window: mean rate 0.5 req/s; every gap equal, so the inter-arrival CV is 0; every 10-second bucket has 5 requests, so the peak rate is also 0.5 req/s.
- Catches: a wrong rate denominator, a CV formula that isn't 0 for regular arrivals, and a peak computed over the wrong bucket size.

### Lines 148–153: Replay tests: `_rec`, a fake request record

```python
# ---------------------------------------------------------------- replay

def _rec(ok=True, slo_ok=True, pod="p1", sent=0.0, e2e=1.0):
    return {"ok": ok, "slo_ok": slo_ok, "ttft_ok": slo_ok, "tpot_ok": True, "served_by": pod if ok else None,
            "sent_at": sent, "sent_mono": sent, "e2e_s": e2e, "completion_tokens": 10, "prompt_tokens": 5,
            "ttft_s": 0.1 if ok else None, "tpot_s": 0.01 if ok else None, "lag_s": 0.0}
```

- Builds a record with the fields `step_summary` and `replay_summary` read: `ok`, the three SLO verdicts, the pod (`None` when failed), send times, end-to-end latency (1 s by default), token counts, TTFT/TPOT (`None` when failed, like a real failed request) and `lag_s`.
- Keeps the next test short and makes clear which inputs matter.

### Lines 156–163: `test_replay_summary`

```python
def test_replay_summary():
    from pas.replay import replay_summary

    s = replay_summary([_rec(pod="a", sent=0), _rec(pod="b", sent=1, slo_ok=False), _rec(ok=False, slo_ok=False, sent=2),
                        _rec(pod="a", sent=3)], replicas=2)
    assert s["slo_attainment"] == 0.5 and s["requests_per_pod"] == {"a": 2, "b": 1}
    assert s["makespan_s"] == pytest.approx(4.0) and s["replica_seconds"] == pytest.approx(8.0)
    assert s["goodput_req_per_s"] == pytest.approx(0.5)
```

- Four requests sent at 0, 1, 2, 3 s: two good ones on pod `a`, one on pod `b` that missed the SLO, one failed.
- `slo_attainment` must be 2/4 = 0.5: the failed request counts in the denominator. Per pod `{a: 2, b: 1}`: the failed request has no pod and isn't counted.
- `makespan_s` = from the first send (0) to the last request's end (3 + 1 s) = 4 s; with 2 replicas, `replica_seconds` = 8. (Here the last request is a successful one; the next test covers a failed one at the end.)
- Goodput = 2 requests that met the SLO / 4 s = 0.5 req/s.
- Catches: attainment computed over successful requests only (would give 2/3), failed requests attributed to a pod, and cost or goodput computed from the wrong duration.

### Lines 166–171: `test_replay_cost_includes_a_trailing_timeout`

```python
def test_replay_cost_includes_a_trailing_timeout():
    from pas.replay import replay_summary

    late_failure = {**_rec(ok=False, slo_ok=False, sent=1.0), "e2e_s": 300.0}   # timed out at t = 301
    s = replay_summary([_rec(sent=0.0), late_failure], replicas=1)
    assert s["makespan_s"] == pytest.approx(301.0) and s["replica_seconds"] == pytest.approx(301.0)
```

- Two requests: a good one sent at 0 s that takes 1 s, and a failed one sent at 1 s that gives up after 300 s (the client timeout), so it ends at 301 s. `{**_rec(...), "e2e_s": 300.0}` copies the fake record and overrides one field.
- The replica was held until 301 s, so `makespan_s` and (with one replica) `replica_seconds` must both be 301. Counting only up to the last *successful* request would give 1 s, a cost 300 times too small.
- Catches: going back to `wall_s` (last success) for the cost, the bug that made overloaded replays look cheap.

### Lines 174–182: `test_static_policy_params`

```python
def test_static_policy_params():
    from pas.replay import replicas_for
    from pas.util import PasError

    assert replicas_for(load_config(sets=["autoscaler.params.replicas=3"])) == 3
    with pytest.raises(PasError):                      # autoscalers arrive in Stage 5
        replicas_for(load_config(sets=["autoscaler.policy=keda"]))
    with pytest.raises(pydantic.ValidationError):      # typo in the params
        replicas_for(load_config(sets=["autoscaler.params.replica=3"]))
```

- `autoscaler.params.replicas=3` gives 3.
- `autoscaler.policy=keda` must raise `PasError`: Stage 4 refuses to replay with an autoscaler it doesn't have.
- A typo, `replica=3`, must raise. The overrides are merged into the base params, so the dict becomes `{replicas: 2, replica: 3}`; the strict schema rejects the unknown key with a `pydantic.ValidationError`, and the test expects exactly that type. (`pytest.raises(Exception)` would also pass for any unrelated crash, e.g. a `NameError` from a typo in the code, so the test would prove nothing; the linter flags that pattern as rule B017.) Without `extra="forbid"` this would silently replay with 2 replicas.

### Lines 185–194: `test_llamacpp_reports_the_serving_pod`

```python
# ---------------------------------------------------------------- pod identity

def test_llamacpp_reports_the_serving_pod():
    from pas.backends import get_backend

    b = get_backend(load_config())
    chunk = b.parse_sse_line('data: {"model":"llm-server-abc","choices":[{"text":"x","finish_reason":null}]}')
    assert b.served_by(chunk) == "llm-server-abc"
    args = b.container_spec().args
    assert args[args.index("-a") + 1] == f"{load_config().model.name},$(POD_NAME)"   # pod name is the LAST alias
```

- Pod identity, part 1. llama-server accepts any model name in a request but always reports its **last** alias in responses (verified on the pinned build). The parsed streaming chunk's `model` field is `llm-server-abc`, and `served_by` must return exactly that.
- The container arguments must give the alias list `<model name>,$(POD_NAME)`, with the pod name **last**. `args.index("-a") + 1` finds the value after the `-a` flag.
- Catches: someone reordering the aliases (every response would then report the model name, and per-pod placement would be lost), or `served_by` reading the wrong field.

### Lines 197–202: `test_pod_name_reaches_the_container`

```python
def test_pod_name_reaches_the_container():
    from pas.deploy.manifests import llm_manifests

    dep = next(o for o in llm_manifests(load_config()) if o["kind"] == "Deployment")
    env = dep["spec"]["template"]["spec"]["containers"][0]["env"]
    assert {"name": "POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}} in env
```

- Pod identity, part 2. `$(POD_NAME)` in container arguments is expanded by Kubernetes from the container's environment variable `POD_NAME`. That variable must be set through the **downward API**: `valueFrom.fieldRef.fieldPath: metadata.name` tells the kubelet to inject the pod's own name.
- `next(...)` picks the Deployment among the generated manifests; the env list of its first container must contain exactly that entry.
- Catches: the env entry missing or misspelled. Kubernetes would then leave the literal text `$(POD_NAME)` in the argument, and every pod would report the same alias.

### Lines 205–213: `test_local_serve_substitutes_the_pod_name`

```python
def test_local_serve_substitutes_the_pod_name(monkeypatch):
    from pas import cli

    seen = []
    monkeypatch.setattr(cli, "run", lambda cmd, **k: seen.append(cmd))
    monkeypatch.setattr(cli, "wait_until", lambda *a, **k: True)
    cli.main(["serve"])
    docker_run = next(c for c in seen if c[:2] == ["docker", "run"])
    assert f"{load_config().model.name},{cli.CONTAINER}" in docker_run and not any("$(" in a for a in docker_run)
```

- Pod identity, part 3. Locally (`pas serve`) there is no Kubernetes to expand `$(POD_NAME)`, so `cli.py` substitutes the container name itself.
- `monkeypatch` replaces `cli.run` with a function that only records the commands, and `cli.wait_until` with one that returns `True` at once, so `pas serve` runs without Docker.
- Finds the `docker run` command and checks it contains `<model name>,pas-local` and no unexpanded `$(` anywhere.
- Catches: passing the literal `$(POD_NAME)` to llama-server locally, where nothing would ever replace it.

### Lines 216–222: `test_describe_handles_copies_past_the_window_end`

```python
def test_describe_handles_copies_past_the_window_end(tmp_path, monkeypatch):
    from pas.trace import describe, load_trace

    cfg = _trace_cfg(tmp_path, monkeypatch, [(99, "ChatGPT", 100, 10)], window_start_s=0, window_duration_s=100,
                     rate_scale=3, duplicate_jitter_s=30)   # copies may land up to 30 s after the end
    d = describe(cfg, load_trace(cfg))
    assert d["requests"] == 3
```

- One request at 99 s in a 100 s window, tripled (`rate_scale=3`) with a large jitter of up to 30 s, so the two copies land somewhere between 99 and 129 s. With the fixed seed (`experiment.seed` 0) they land at about 121.7 s and 111.6 s, both past the window's end.
- `describe` must not crash and must count all three requests. Before the fix it sized its 10-second buckets from the window length (11 buckets, up to 110 s) and raised `IndexError` for a copy at, say, 115 s.
- Catches: sizing the buckets from the window again. Because the seed is fixed, the copies' times are the same on every run, so the test fails deterministically on the old code (both copies fall past the 11th bucket).

### Lines 225–229: `test_idle_ttft_is_scaled_mode_only`

```python
def test_idle_ttft_is_scaled_mode_only():
    from pas.util import PasError

    with pytest.raises(PasError):
        SloModel(load_config(sets=["slo.mode=fixed"])).idle_ttft_s(100)
```

- In fixed mode there is no idle-TTFT line, so asking for one must raise the project's clear `PasError`.
- Catches: removing the mode check, which would bring back a confusing `AttributeError` about `idle_a`.

### Lines 232–240: `test_requests_sharing_a_second_are_spread_within_it`

```python
def test_requests_sharing_a_second_are_spread_within_it(tmp_path, monkeypatch):
    from pas.trace import load_trace

    rows = [(10, "ChatGPT", 100, 10)] * 4 + [(11, "ChatGPT", 100, 10)]   # 4 requests stamped the same second
    reqs = load_trace(_trace_cfg(tmp_path, monkeypatch, rows, window_start_s=10, window_duration_s=5,
                                 spread_within_second="true"))
    first_second = [r.t for r in reqs if r.trace_t == 10]
    assert len(set(first_second)) == 4 and all(0 <= t < 1 for t in first_second)   # distinct, inside [10, 11)
    assert all(1 <= r.t < 2 for r in reqs if r.trace_t == 11)
```

- Four requests stamped at second 10 (`[row] * 4` repeats the tuple four times) and one at second 11, with the spread switched on.
- `first_second`: the replay times of the four requests from second 10 (`trace_t` keeps the original stamp). `len(set(...)) == 4`: a `set` drops duplicates, so four distinct values means no two of them are sent at the same instant. `0 <= t < 1`: each stays inside its own second (the window starts at 10, so second 10 is replay time [0, 1)).
- The request from second 11 must land in [1, 2): spreading never moves a request into another second, so the trace's per-second rate is unchanged.
- Catches: the spread being lost (four identical times), or a spread wider than one second, which would reshape the trace's bursts.

### Lines 243–261: `test_open_loop_saves_each_record_as_it_ends_and_survives_errors`

```python
def test_open_loop_saves_each_record_as_it_ends_and_survives_errors(monkeypatch):
    import asyncio

    from pas import loadgen
    from pas.client import RequestResult

    async def fake(client, url, backend, prompt, max_tokens):
        if prompt == "boom":
            raise RuntimeError("unexpected")          # not an HTTP error: used to end the whole replay
        await asyncio.sleep(0.01 if prompt == "fast" else 0.05)
        return RequestResult(ok=True, ttft_s=0.001, e2e_s=0.01, prompt_tokens=1, completion_tokens=2)

    monkeypatch.setattr(loadgen, "stream_completion", fake)
    seen = []
    plan = [loadgen.Planned(0.0, "slow", 2), loadgen.Planned(0.0, "fast", 2), loadgen.Planned(0.0, "boom", 2)]
    recs = asyncio.run(loadgen.open_loop("u", None, plan, on_record=lambda r: seen.append(r)))
    assert len(recs) == 3 and len(seen) == 3
    assert [r["ok"] for r in seen] == [False, True, True]   # saved in the order they ended: boom, fast, slow
    assert "RuntimeError" in seen[0]["error"]
```

- `fake` replaces `loadgen.stream_completion` (same arguments, so no server is needed). The prompt text decides its behaviour: `"boom"` raises a `RuntimeError` at once, an error `stream_completion` would never turn into a failed result itself, which is exactly the kind that used to end the whole replay (the comment); `"fast"` succeeds after 10 ms, anything else (`"slow"`) after 50 ms.
- The plan sends all three at time 0, in the order slow, fast, boom. `on_record=lambda r: seen.append(r)` is the callback: a one-line anonymous function that collects every record handed out.
- `len(recs) == 3 and len(seen) == 3`: the run finished despite the error, and every request, the failed one included, produced a record and was handed to the callback.
- `[False, True, True]`: records arrive in the order the requests *ended* (boom at once, then fast, then slow), not the order they were planned, which shows each one is handed out as it ends rather than all at the end.
- `"RuntimeError" in seen[0]["error"]`: the failed record says what went wrong.
- Catches: removing the per-request `try`/`except` (the error would propagate out of `gather`), or calling `on_record` only after the run.

### Lines 264–272: `test_replay_refuses_a_kv_cache_too_small_for_the_trace`

```python
def test_replay_refuses_a_kv_cache_too_small_for_the_trace(monkeypatch):
    from pas.replay import replay
    from pas.util import PasError

    cfg = load_config(sets=["backend.params.ctx_size=4096", "experiment.require_ac_power=false"])
    monkeypatch.setattr("pas.replay.load_trace", lambda cfg: [object()])
    monkeypatch.setattr("pas.replay.SloModel.from_profile", lambda cfg: None)
    with pytest.raises(PasError, match="KV cache too small"):
        replay(cfg, "local")
```

- A config with `ctx_size=4096`: far less than 4 slots x (2048 + 512) = 10240. `experiment.require_ac_power=false` lets the test run on battery, since the power check comes first in `replay`.
- The two `monkeypatch.setattr` calls replace what `replay` would do before the check: `load_trace` returns a one-item list (any object will do: only its non-emptiness is checked), so no trace file is needed, and `SloModel.from_profile` returns `None`, so no profile is needed. A dotted string like `"pas.replay.load_trace"` tells monkeypatch the module and attribute to replace.
- `pytest.raises(PasError, match="KV cache too small")`: `replay` must stop with the project's user-facing error, before it touches any server (`"local"` with no server running would otherwise fail differently, at the health check).
- Catches: the check being removed or moved after the deployment steps.

### Lines 275–282: `test_replay_summary_counts_timeouts_in_the_ttft_tail`

```python
def test_replay_summary_counts_timeouts_in_the_ttft_tail():
    from pas.replay import replay_summary

    timeout = {**_rec(ok=False, slo_ok=False, sent=0.0), "e2e_s": 300.0, "error": "ReadTimeout: "}
    s = replay_summary([_rec(sent=0.0), timeout], replicas=1)
    assert s["timeouts"] == 1
    assert s["ttft_s"]["n"] == 1 and s["ttft_s"]["max"] == pytest.approx(0.1)        # successes only
    assert s["ttft_incl_failures_s"]["n"] == 2 and s["ttft_incl_failures_s"]["max"] == 300.0
```

- Two requests: a successful one (TTFT 0.1 s) and a fake timeout: a failed record that gave up after 300 s with an httpx-style `ReadTimeout` error.
- `s["timeouts"] == 1`: the timeout is recognized from its error text.
- `ttft_s` still covers only the success (n = 1, max 0.1 s): this is the summary that hides the timeout.
- `ttft_incl_failures_s` covers both (n = 2) and its maximum is the 300 s give-up time: the tail now shows the timeout.
- Catches: dropping failures from the second summary, or counting them as 0 instead of their give-up time (which would make the tail look *better*).

### Lines 285–297: Missing Prometheus data never counts as idle

```python
def test_wait_idle_treats_missing_data_as_busy(monkeypatch):
    from pas.deploy import cluster

    values = iter([None, None, 0, 0, 0, 0, 0, 0, 0, 0])   # no data at first, then idle
    monkeypatch.setattr(cluster.Prometheus, "query_scalar", lambda self, q: next(values))
    monkeypatch.setattr(cluster.time, "monotonic", iter(range(100)).__next__)
    monkeypatch.setattr("pas.util.time.sleep", lambda s: None)
    cfg = load_config(sets=["cluster.scrape_interval_s=2"])
    assert cluster.wait_idle(cfg, timeout_s=1000)
    always_missing = load_config()
    monkeypatch.setattr(cluster.Prometheus, "query_scalar", lambda self, q: None)
    monkeypatch.setattr("pas.util.time.monotonic", iter(range(0, 10_000, 100)).__next__)
    assert not cluster.wait_idle(always_missing, timeout_s=500)   # never idle without data
```

- `wait_idle` (in `deploy/cluster.py`) asks Prometheus how many requests are running or queued. Here `query_scalar` is replaced by a fake that first returns `None` twice (no data, e.g. nothing scraped yet), then 0 (idle).
- `time.monotonic` and `time.sleep` are replaced too, so the test runs instantly: the fake clock advances one "second" per call, and sleeping does nothing.
- First assertion: with data arriving after a while, the wait succeeds once idle has been seen across a full scrape interval (2 s here).
- Second assertion: if Prometheus never has data, the wait must fail (return False after the timeout) instead of declaring the replicas idle. An earlier version treated no data as 0, i.e. idle.
- `monkeypatch` undoes every replacement after the test, including the patched `time` functions, which are shared by all modules.

### Lines 300–314: Analysis tests: `_write_run`, a fake replay folder

```python
# ---------------------------------------------------------------- analysis

def _write_run(tmp_path, name, replicas, records, ratio=None):
    import json as _json

    import yaml as _yaml

    d = tmp_path / name
    d.mkdir()
    (d / "config.yaml").write_text(_yaml.safe_dump({"autoscaler": {"params": {"replicas": replicas}}}))
    (d / "summary.json").write_text(_json.dumps({"replicas": replicas}))   # old-style: fields missing on purpose
    if ratio:
        (d / "session_check.json").write_text(_json.dumps({"ratio": ratio}))
    (d / "requests.jsonl").write_text("".join(_json.dumps(r) + "\n" for r in records))
    return d
```

- The comment line starts the last group of tests: `pas analyze` (`src/pas/analysis.py`, page 09).
- `_write_run` creates a folder that looks like one written by `pas replay`: `config.yaml`, `summary.json`, optionally `session_check.json`, and `requests.jsonl` (one JSON record per line). `tmp_path` is pytest's fresh temporary folder for this test, so nothing touches `results/`.
- `import json as _json` and `import yaml as _yaml` inside the function: local imports, renamed with a leading underscore so they can't clash with any name the test module already uses.
- `config.yaml` holds only the replica count: `load_run` reads the file, but the analysis doesn't use any other config field.
- `summary.json` deliberately holds *only* `replicas`. Real summaries written by older code lack fields such as `timeouts` or `ttft_incl_failures_s`; the analysis must recompute them from the records instead of reading them, and this old-style summary proves it does (any read of a missing field would raise `KeyError`).
- `session_check.json` is written only when a `ratio` is given (the machine's throughput now divided by the profile's), so tests can cover runs with and without a session check.
- `"".join(_json.dumps(r) + "\n" for r in records)`: the JSON Lines format, one complete JSON object per line.
- Returns the folder path, which is what `load_run` and `analyze` take.

### Lines 317–321: `_req`, a fake request record

```python
def _req(ttft, ok=True, sent=0.0, e2e=1.0, inp=100, tpot=0.01, pod="p1", error=None):
    return {"ok": ok, "ttft_s": ttft if ok else None, "tpot_s": tpot if ok else None, "e2e_s": e2e, "sent_at": sent,
            "sent_mono": sent, "input_tokens": inp, "completion_tokens": 10, "prompt_tokens": inp,
            "served_by": pod if ok else None, "lag_s": 0.0, "error": error,
            "slo_ok": False, "ttft_ok": False, "tpot_ok": False}
```

- One request record with the fields `replay_summary` and the analysis read. The arguments that matter get names: `ttft` (seconds), `ok` (did the request complete), `sent` (send time), `e2e` (end-to-end time, which for a failed request is the moment it was given up), `inp` (prompt tokens, which sets the scaled TTFT limit), `tpot`, `pod` and `error`.
- A failed request (`ok=False`) gets `None` for TTFT, TPOT and the serving pod, like a real failure.
- `slo_ok`, `ttft_ok` and `tpot_ok` are all `False`: these are the verdicts the replay saved at the time. The analysis must *ignore* them and re-judge each request itself, so setting them all to False makes any accidental use of them visible (the attainment would come out 0).

### Lines 324–339: `test_analysis_recomputes_from_records`

```python
def test_analysis_recomputes_from_records(tmp_path):
    from pas.analysis import by_setting, load_run, run_row

    slo = SloModel(load_config(sets=["slo.mode=scaled", "slo.ttft_scale=5"]), [(100, 0.2)])   # limit 1.0 s
    recs = [_req(0.5, pod="a"), _req(0.9, pod="b"), _req(1.5, pod="a"),
            _req(None, ok=False, e2e=300.0, error="ReadTimeout: ")]
    row = run_row(load_run(_write_run(tmp_path, "r1", 2, recs, ratio=1.25)), slo)
    assert row["timeouts"] == 1                       # recomputed, although summary.json lacks it
    assert row["slo_attainment"] == pytest.approx(0.5)  # 0.5 s and 0.9 s pass; 1.5 s and the timeout fail
    # 25% faster machine -> limit 1.0 / 1.25 = 0.8 s: only the 0.5 s request still passes.
    assert row["slo_attainment_machine_adjusted"] == pytest.approx(0.25)
    assert row["ttft_p99_s"] > 290                    # the timeout is in the tail, not hidden
    assert row["pod_imbalance"] == pytest.approx(2.0)  # pod a served 2, pod b served 1
    row2 = run_row(load_run(_write_run(tmp_path, "r2", 2, [_req(0.5)] * 4)), slo)
    g = by_setting([row, row2])
    assert len(g) == 1 and g[0]["runs"] == 2 and g[0]["slo_attainment_spread"] == pytest.approx(0.5)
```

- The SLO: scaled mode with `ttft_scale=5` and a single idle point `(100 tokens, 0.2 s)`. One point gives a flat line (`fit_line`), so every request's TTFT limit is 5 x 0.2 = 1.0 s, easy to reason about. `SloModel(...)` is built directly, so no profile file is needed.
- Four requests: TTFT 0.5 s (pod a), 0.9 s (pod b), 1.5 s (pod a), and a timeout given up after 300 s with an httpx-style `ReadTimeout` error.
- One run with 2 replicas and a session ratio of 1.25 (machine 25% faster than when the profile was measured) is written, loaded and turned into a row.
- `timeouts == 1`: recomputed from the error texts, although `summary.json` has no such field.
- `slo_attainment == 0.5`: 0.5 s and 0.9 s are within 1.0 s; 1.5 s is too slow and the timeout failed. The denominator is *all four* requests, so the failure counts as a violation instead of disappearing. `pytest.approx` compares floats with a small tolerance.
- `slo_attainment_machine_adjusted == 0.25`: with the limit divided by the ratio, 1.0 / 1.25 = 0.8 s, so 0.9 s now fails and only 0.5 s passes.
- `ttft_p99_s > 290`: the timeout's give-up time (300 s) shows up in the TTFT tail. If failures were dropped, p99 would be about 1.5 s.
- `pod_imbalance == 2.0`: pod a served 2 successful requests, pod b 1, so most / fewest = 2.
- A second run (`r2`) at the same replica count, four 0.5 s requests (attainment 1.0), and `by_setting` over both: one group (both have 2 replicas) with 2 runs and an attainment spread of 1.0 - 0.5 = 0.5.
- Catches: trusting the saved summary or verdicts, dropping failures from the denominator or the tail, scaling the limit the wrong way (multiplying by the ratio would give 1.25 s and attainment 0.5), or grouping by the wrong key.

### Lines 342–347: `test_analysis_rejects_a_non_replay_folder`

```python
def test_analysis_rejects_a_non_replay_folder(tmp_path):
    from pas.analysis import load_run
    from pas.util import PasError

    with pytest.raises(PasError):
        load_run(tmp_path)
```

- `tmp_path` is an empty folder, so it has no `requests.jsonl`. `load_run` must raise the project's user-facing `PasError` (a one-line message naming the folder), not a `FileNotFoundError` traceback. This is the typical mistake of passing a capacity or analysis folder to `pas analyze`.

### Lines 350–360: `test_analysis_writes_charts_and_table`

```python
def test_analysis_writes_charts_and_table(tmp_path, monkeypatch):
    from pas import analysis, results

    monkeypatch.setattr(results, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(results, "environment_snapshot", lambda cfg: {})
    monkeypatch.setattr(analysis.SloModel, "from_profile", lambda cfg: SloModel(cfg, [(100, 0.2)]))
    runs = [_write_run(tmp_path, f"r{n}", n, [_req(0.1 * n, sent=float(i)) for i in range(5)]) for n in (1, 2)]
    out = analysis.analyze(load_config(sets=["slo.mode=scaled"]), runs)
    for f in ("runs.json", "by_replicas.json", "README.md", "slo_attainment.png", "cost_vs_slo.png", "ttft_cdf.png"):
        assert (out / f).exists(), f
    assert "| r1 | 1 |" in (out / "README.md").read_text()
```

- An end-to-end test of `analyze()` without a cluster: everything it writes must appear.
- `monkeypatch.setattr(results, "REPO_ROOT", tmp_path)`: `RunDir` creates output folders under `REPO_ROOT / results_dir`; pointing it at the temporary folder keeps the real `results/` clean.
- `environment_snapshot` is replaced by a function returning `{}`, because the real one runs shell commands (git, docker, power source), which a unit test shouldn't depend on.
- `SloModel.from_profile` is replaced so the SLO comes from the same single idle point as above instead of the profile file on disk. The lambda still uses the `cfg` it is given, so the test's `slo.mode=scaled` applies.
- Two fake runs, 1 and 2 replicas, five requests each sent one second apart (`sent=float(i)`), with TTFT 0.1 s x the replica count.
- `analysis.analyze(...)` with `slo.mode=scaled` returns the output folder. The loop checks the two JSON files, the README and the three PNG charts exist; the `, f` after the assertion makes a failure name the missing file.
- The last line checks the README's markdown table has a row starting with run `r1` and 1 replica, i.e. the table really contains the runs.
- This test also exercises the plotting code (matplotlib, Agg backend) end to end; it doesn't check what the charts look like, only that drawing them doesn't fail.

### Design notes

- **Rules, not numbers.** The tests use hand-made inputs whose answers can be worked out on paper, so each assertion states a rule (failed = violation of both targets, cost runs to the last request's end, lucky passes don't count, the window end is exclusive).
- **Real configs.** Every test builds its config with `load_config` from `configs/base.yaml`, so schema changes and defaults are exercised too.
- **No large files, no cluster.** A six-row CSV covers every trace rule; the pod-identity chain is checked in its three links (backend args and parsing, the manifest's downward API, the local substitution) without running a server. The real end-to-end check was the functional replay (51/51 requests per pod, NOTES.md Stage 4).
- **Not covered here.** A full `replay()` and the Stage 4 script need a cluster and a server; they are exercised by running them. Only `replay`'s first checks (the KV-cache refusal) are tested, with the trace and profile faked.
