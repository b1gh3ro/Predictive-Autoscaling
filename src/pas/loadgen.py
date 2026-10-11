"""Load generation: send many requests and record every one.

Two ways to load a server, which answer different questions:

  closed loop  N clients, each sends its next request as soon as the previous
               one finishes. Load adapts to the server: if it slows down,
               clients wait. Good for "what is the maximum throughput at batch N?".
               It can never overload the server, so it hides queueing.
  open loop    requests arrive on a schedule (e.g. Poisson: random, independent
               arrivals at an average rate), whether or not the server keeps up.
               This is how real users behave, and the only way to see queues
               build up and TTFT explode. The trace replayer (Stage 4) is open loop.

Every request becomes one record (a dict) with its timing, so all metrics can
be recomputed later without re-running anything.
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field
from itertools import cycle

from pas.backends.base import ModelServerBackend
from pas.client import RequestResult, complete_on_new_connection
from pas.stats import summarize


MAX_LAG_S = 0.1   # open loop: if the p95 send delay exceeds this, the generator (not the server) was the bottleneck


def record(res: RequestResult, sent: tuple[float, float], **tags) -> dict:
    """One request's log line: our tags + timing. The generated text is dropped (only its length matters).

    `sent` = (wall-clock time, monotonic time) at sending. Wall time lines up
    with server logs and Prometheus; monotonic time is what durations are
    computed from, because the wall clock can jump (NOTES.md, Stage 3).
    """
    d = res.to_dict()
    d.pop("text")
    return {**tags, "sent_at": sent[0], "sent_mono": sent[1], **d}


def _now() -> tuple[float, float]:
    return time.time(), time.monotonic()


async def closed_loop(url: str, backend: ModelServerBackend, prompts: list[str], max_tokens: int,
                      concurrency: int, min_s: float, max_s: float, min_requests: int, **tags) -> list[dict]:
    """`concurrency` clients send back-to-back requests.

    Clients keep starting new requests while the step is younger than `min_s`
    or fewer than `min_requests` have been started, but never after `max_s`.
    Requests still running at the end are allowed to finish (and are recorded),
    so the server never sees a request cut off.
    """
    prompt_iter = cycle(prompts)   # reuses prompts if the list runs out (fine with prompt caching off)
    t0 = time.monotonic()
    started = 0
    records: list[dict] = []

    def keep_going() -> bool:
        elapsed = time.monotonic() - t0
        return elapsed < max_s and (elapsed < min_s or started < min_requests)

    async def client(i: int) -> None:
        nonlocal started
        while keep_going():
            started += 1
            sent = _now()
            res = await complete_on_new_connection(url, backend, next(prompt_iter), max_tokens)
            records.append(record(res, sent, client=i, **tags))

    await asyncio.gather(*(client(i) for i in range(concurrency)))
    return records


def poisson_arrivals(rate_per_s: float, seed: int, *, min_s: float, max_s: float,
                     min_count: int = 0) -> list[float]:
    """Send times (seconds from start) of a Poisson process: gaps are exponentially distributed with mean 1/rate.

    Arrivals continue until the schedule is at least `min_s` long AND has at
    least `min_count` arrivals, but never past `max_s` (the same stopping rule
    as closed_loop). For a fixed duration, pass min_s = max_s.

    The same seed gives the same sequence of gaps at every rate, only scaled
    in time ("common random numbers"): steps at different rates then differ
    only in rate, not in luck, which makes them directly comparable.
    """
    rng = random.Random(seed)
    t, out = 0.0, []
    while True:
        t += rng.expovariate(rate_per_s)
        if t >= max_s or (t >= min_s and len(out) >= min_count):
            return out
        out.append(t)


@dataclass(frozen=True)
class Planned:
    """One request to send at a planned time."""

    offset: float                  # seconds from the start of the schedule
    prompt: str
    max_tokens: int                # output length to force (ignore_eos)
    tags: dict = field(default_factory=dict)   # extra fields copied into its record (e.g. trace metadata)


def same_shape(arrivals: list[float], prompts: list[str], max_tokens: int) -> list[Planned]:
    """A schedule where every request has the same shape (capacity profiling), cycling through prompts."""
    prompt_iter = cycle(prompts)
    return [Planned(t, next(prompt_iter), max_tokens) for t in arrivals]


async def open_loop(url: str, backend: ModelServerBackend, plan: list[Planned], **tags) -> list[dict]:
    """Send each planned request at its time (seconds from now), regardless of how the server is doing.

    `lag_s` records how late each request actually left compared with its
    schedule. Large lags mean the *load generator* couldn't keep up, which
    would make the measurement wrong, so step_summary flags it (MAX_LAG_S).
    """
    t0 = time.monotonic()
    records: list[dict] = []

    async def one(p: Planned) -> None:
        sent = _now()
        lag = sent[1] - t0 - p.offset
        res = await complete_on_new_connection(url, backend, p.prompt, p.max_tokens)
        records.append(record(res, sent, sched_offset_s=p.offset, lag_s=lag, **tags, **p.tags))

    tasks = []
    for p in plan:
        await asyncio.sleep(max(0.0, t0 + p.offset - time.monotonic()))
        tasks.append(asyncio.create_task(one(p)))
    await asyncio.gather(*tasks)
    return records


def step_summary(records: list[dict]) -> dict:
    """Throughput and latency of one load step (all records of one setting)."""
    ok = [r for r in records if r["ok"]]
    if not ok:
        return {"requests": len(records), "ok": 0}
    # Monotonic times only: a wall-clock jump during the step must not distort its duration.
    start = min(r["sent_mono"] for r in records)
    end = max(r["sent_mono"] + r["e2e_s"] for r in ok)
    wall = end - start
    lag = summarize(r.get("lag_s") for r in records)   # open loop only
    return {
        "requests": len(records),
        "ok": len(ok),
        "errors": len(records) - len(ok),
        "wall_s": wall,
        "req_per_s": len(ok) / wall,
        "output_tok_per_s": sum(r["completion_tokens"] for r in ok) / wall,
        "prompt_tok_per_s": sum(r["prompt_tokens"] for r in ok) / wall,
        "ttft_s": summarize(r["ttft_s"] for r in ok),
        "tpot_s": summarize(r["tpot_s"] for r in ok),
        "e2e_s": summarize(r["e2e_s"] for r in ok),
        "lag_s": lag,
        "generator_lagging": lag.get("p95", 0) > MAX_LAG_S,
    }
