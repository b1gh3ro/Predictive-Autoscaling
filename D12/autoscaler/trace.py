"""The traffic: which requests arrived when, and how long each was.

BurstGPT is a recording of a real Azure OpenAI service. Each row has a time (seconds since the
start of the recording), the prompt length and the response length in tokens. Replaying it
reproduces real traffic, bursts included, which a smooth synthetic load would not.
"""

from __future__ import annotations

import csv
import urllib.request
from dataclasses import dataclass

import numpy as np

from autoscaler.settings import ROOT

DAY_S = 86400


@dataclass(frozen=True)
class Workload:
    """Many requests as three arrays of equal length, sorted by arrival time."""

    t: np.ndarray               # arrival time, seconds from the start of the window
    input_tokens: np.ndarray    # prompt length
    output_tokens: np.ndarray   # response length
    duration_s: float           # length of the window

    def __len__(self) -> int:
        return len(self.t)


def fetch_trace(cfg) -> None:
    path = ROOT / cfg.trace.path
    if path.exists():
        print(f"already present: {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    print(f"downloading {cfg.trace.url} ...")
    urllib.request.urlretrieve(cfg.trace.url, path)


def _columns(cfg) -> dict[str, np.ndarray]:
    """The whole CSV as arrays. Reading 1.4 million rows takes a few seconds, so the arrays
    are saved next to the CSV and reused."""
    path = ROOT / cfg.trace.path
    if not path.exists():
        raise SystemExit(f"trace file missing: {path}\nrun: uv run python -m autoscaler fetch-trace")
    cache = path.with_suffix(".npz")
    if cache.exists() and cache.stat().st_mtime >= path.stat().st_mtime:
        with np.load(cache) as saved:
            return dict(saved)
    times, tokens_in, tokens_out = [], [], []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            times.append(float(row["Timestamp"]))
            tokens_in.append(int(row["Request tokens"]))
            tokens_out.append(int(row["Response tokens"]))
    cols = {"t": np.array(times), "input_tokens": np.array(tokens_in), "output_tokens": np.array(tokens_out)}
    np.savez(cache, **cols)
    return cols


def load_days(cfg, first_day: int, end_day: int) -> Workload:
    """The requests of trace days first_day .. end_day - 1."""
    return load_window(cfg, first_day * DAY_S, (end_day - first_day) * DAY_S)


def load_window(cfg, start_s: float, duration_s: float, keep_fraction: float = 1.0) -> Workload:
    """The requests that arrived in [start_s, start_s + duration_s).

    - Rows with 0 response tokens are requests that failed in the original service: skipped.
    - The trace's times are whole seconds, so many requests share one. Sent as recorded they
      would arrive at the very same instant, which real users never do: each is moved to a
      random moment within its second.
    - keep_fraction < 1 keeps a random share of the requests (a lighter load, same shape).
    """
    cols = _columns(cfg)
    keep = (cols["t"] >= start_s) & (cols["t"] < start_s + duration_s) & (cols["output_tokens"] > 0)
    rng = np.random.default_rng(cfg.seed)
    t = cols["t"][keep] - start_s + rng.random(int(keep.sum()))
    tokens_in = np.clip(cols["input_tokens"][keep], 1, cfg.trace.max_input_tokens)
    tokens_out = np.clip(cols["output_tokens"][keep], 1, cfg.trace.max_output_tokens)
    if keep_fraction < 1:
        chosen = rng.random(len(t)) < keep_fraction
        t, tokens_in, tokens_out = t[chosen], tokens_in[chosen], tokens_out[chosen]
    order = np.argsort(t, kind="stable")
    return Workload(t[order], tokens_in[order], tokens_out[order], duration_s)
