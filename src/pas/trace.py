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

from __future__ import annotations

import csv
import math
import random
from dataclasses import asdict, dataclass

import numpy as np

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
