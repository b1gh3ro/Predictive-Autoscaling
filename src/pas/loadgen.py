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
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import cycle

import httpx

from pas.backends.base import ModelServerBackend
from pas.client import RequestResult, no_reuse_client, stream_completion
from pas.stats import flat, summarize
from pas.util import Stamp, now


def record(res: RequestResult, sent: Stamp, **tags) -> dict:
    """One request's log line: our tags + timing. The generated text is dropped (only its length matters).

    `sent` is read from both clocks: wall time (sent_at) lines up with server
    logs and Prometheus; monotonic time (sent_mono) is what durations are
    computed from, because the wall clock can jump (NOTES.md, Stage 3).
    """
    d = res.to_dict()
    d.pop("text")
    return {**tags, "sent_at": sent.wall, "sent_mono": sent.mono, **d}


def ttft_or_giveup(r: dict) -> float | None:
    """A request's TTFT, or for a failed request the time it was given up at.

    For a failed request that is a lower bound on its TTFT (it would have been
    at least that slow). Used wherever latency tails are reported, so failures
    can't vanish from the tail exactly when overload is worst.
    """
    return r["ttft_s"] if r["ok"] else r.get("e2e_s")


async def closed_loop(url: str, backend: ModelServerBackend, prompts: list[str], max_tokens: int,
                      concurrency: int, min_s: float, max_s: float, min_requests: int, *,
                      timeout_s: float, **tags) -> list[dict]:
    """`concurrency` clients send back-to-back requests (`timeout_s`: experiment.request_timeout_s).

    Clients keep starting new requests while the step is younger than `min_s`
    or fewer than `min_requests` have been started, but never after `max_s`.
    Requests still running at the end are allowed to finish (and are recorded),
    so the server never sees a request cut off.
    """
    prompt_iter = cycle(prompts)   # reuses prompts if the list runs out (see the caveat in prompts.py)
    t0 = time.monotonic()
    started = 0
    records: list[dict] = []

    def keep_going() -> bool:
        elapsed = time.monotonic() - t0
        return elapsed < max_s and (elapsed < min_s or started < min_requests)

    async def worker(client: httpx.AsyncClient, i: int) -> None:
        nonlocal started
        while keep_going():
            started += 1
            sent = now()
            res = await stream_completion(client, url, backend, next(prompt_iter), max_tokens)
            records.append(record(res, sent, client=i, **tags))

    async with no_reuse_client(timeout_s) as client:
        await asyncio.gather(*(worker(client, i) for i in range(concurrency)))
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


async def open_loop(url: str, backend: ModelServerBackend, plan: list[Planned], *, timeout_s: float,
                    on_record: Callable[[dict], None] | None = None,
                    on_send: Callable[[Planned], None] | None = None, **tags) -> list[dict]:
    """Send each planned request at its time (seconds from now), regardless of how the server is doing.

    `lag_s` records how late each request actually left compared with its
    schedule. Large lags mean the *load generator* couldn't keep up, which
    would make the measurement wrong, so step_summary flags it (max_lag_s).

    `on_record` is called with each record as soon as its request ends, so a
    caller can write it to disk immediately: a crash 19 minutes into a replay
    then keeps 19 minutes of data. `on_send` is called just before each
    request leaves (the autoscaling controller counts arrivals with it). Any unexpected error inside one request
    becomes a failed record for that request instead of ending the whole run.
    """
    t0 = time.monotonic()
    records: list[dict] = []

    async def one(client: httpx.AsyncClient, p: Planned) -> None:
        sent = now()
        lag = sent.mono - t0 - p.offset
        if on_send:
            on_send(p)
        try:
            res = await stream_completion(client, url, backend, p.prompt, p.max_tokens)
        except Exception as e:   # deliberately broad: one bad request must not lose the others
            res = RequestResult(ok=False, error=f"{type(e).__name__}: {e}", e2e_s=time.monotonic() - sent.mono)
        rec = record(res, sent, sched_offset_s=p.offset, lag_s=lag, **tags, **p.tags)
        records.append(rec)
        if on_record:
            on_record(rec)

    async with no_reuse_client(timeout_s) as client:
        tasks = []
        for p in plan:
            await asyncio.sleep(max(0.0, t0 + p.offset - time.monotonic()))
            tasks.append(asyncio.create_task(one(client, p)))
        await asyncio.gather(*tasks)
    return records


def step_summary(records: list[dict], max_lag_s: float) -> dict:
    """Throughput and latency of one load step (all records of one setting).

    Always the same keys, even if every request failed (then rates are 0 and
    the latency summaries are {"n": 0}), so no caller needs a special case.
    `max_lag_s` (config experiment.max_generator_lag_s): above it at p95, the
    open-loop schedule wasn't kept and the step is flagged.
    """
    ok = [r for r in records if r["ok"]]
    wall = 0.0
    if ok:
        # Monotonic times only: a wall-clock jump during the step must not distort its duration.
        wall = max(r["sent_mono"] + r["e2e_s"] for r in ok) - min(r["sent_mono"] for r in records)
    per_s = (lambda x: x / wall) if wall > 0 else (lambda x: 0.0)
    lag = summarize(r.get("lag_s") for r in records)   # open loop only
    return {
        "requests": len(records),
        "ok": len(ok),
        "errors": len(records) - len(ok),
        "wall_s": wall,
        "req_per_s": per_s(len(ok)),
        "output_tok_per_s": per_s(sum(r["completion_tokens"] for r in ok)),
        "prompt_tok_per_s": per_s(sum(r["prompt_tokens"] for r in ok)),
        "ttft_s": summarize(r["ttft_s"] for r in ok),
        "tpot_s": summarize(r["tpot_s"] for r in ok),
        "e2e_s": summarize(r["e2e_s"] for r in ok),
        "lag_s": lag,
        "generator_lagging": lag.get("p95", 0) > max_lag_s,
    }


def compact_step(step: dict, min_requests: int) -> dict:
    """The handful of numbers worth keeping in a profile file for one step (from step_summary)."""
    if not step["ok"]:
        return {"ok": 0, "errors": step["requests"]}
    return {
        # Fewer requests than asked for (the step hit max_step_s): its p95 is weak evidence.
        "low_count": step["ok"] < min_requests,
        "req_per_s": round(step["req_per_s"], 3),
        "output_tok_per_s": round(step["output_tok_per_s"], 1),
        **flat(step["ttft_s"], "ttft"),
        **flat(step["tpot_s"], "tpot"),   # NaN for 1-token outputs: no gaps between tokens
        **flat(step["e2e_s"], "e2e", percentiles=(50,), digits=3),
        "generator_lagging": step["generator_lagging"],
        "requests": step["requests"], "errors": step["errors"],
    }


def step_line(label: str, step: dict) -> str:
    """One printed line per step (from step_summary): throughput and latency at a glance."""
    if not step["ok"]:
        return f"  {label:22s} all {step['requests']} requests failed"
    ms = {k: v * 1000 for k, v in {**flat(step["ttft_s"], "ttft"), **flat(step["tpot_s"], "tpot")}.items()}
    return (f"  {label:22s} n={step['ok']:3d} {step['req_per_s']:6.2f} req/s {step['output_tok_per_s']:7.1f} tok/s | "
            f"TTFT p50 {ms['ttft_p50_s']:6.0f} p95 {ms['ttft_p95_s']:6.0f} ms | "
            f"TPOT p50 {ms['tpot_p50_s']:5.1f} p95 {ms['tpot_p95_s']:5.1f} ms"
            + (f" | {step['errors']} errors" if step["errors"] else "")
            + (" | LOAD GENERATOR LAGGING: rate not actually delivered" if step["generator_lagging"] else ""))
