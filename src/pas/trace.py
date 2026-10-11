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
  sub-second    spread each request uniformly within its (whole-second) timestamp
  filters       skip failed requests (0 response tokens) and, optionally, other models
  lengths       clamp to [1, max_input_tokens] and [1, max_output_tokens]
  compression   replay time = trace time / time_compression (2 = twice as fast, same burst shape)
  rate scaling  rate_scale < 1 drops requests at random; > 1 adds copies, each shifted by a random
                0..duplicate_jitter_s seconds so copies don't arrive at the identical instant
"""

from __future__ import annotations

import csv
import math
import random
from dataclasses import asdict, dataclass

from pas.config import REPO_ROOT, Config
from pas.stats import summarize
from pas.util import PasError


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
