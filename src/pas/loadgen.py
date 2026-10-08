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
from itertools import cycle

from pas.backends.base import ModelServerBackend
from pas.client import RequestResult, complete_on_new_connection
from pas.stats import summarize


def record(res: RequestResult, sent_at: float, **tags) -> dict:
    """One request's log line: our tags + timing. The generated text is dropped (only its length matters)."""
    d = res.to_dict()
    d.pop("text")
    return {**tags, "sent_at": sent_at, **d}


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
            sent_at = time.time()
            res = await complete_on_new_connection(url, backend, next(prompt_iter), max_tokens)
            records.append(record(res, sent_at, client=i, **tags))

    await asyncio.gather(*(client(i) for i in range(concurrency)))
    return records


def poisson_arrivals(rate_per_s: float, duration_s: float, seed: int) -> list[float]:
    """Send times (seconds from start) of a Poisson process: gaps are exponentially distributed with mean 1/rate."""
    rng = random.Random(seed)
    t, out = 0.0, []
    while True:
        t += rng.expovariate(rate_per_s)
        if t >= duration_s:
            return out
        out.append(t)


async def open_loop(url: str, backend: ModelServerBackend, prompts: list[str], max_tokens: int,
                    arrivals: list[float], **tags) -> list[dict]:
    """Send one request at each arrival time (seconds from now), regardless of how the server is doing.

    `lag_s` records how late each request actually left compared with its
    schedule. Large lags mean the *load generator* couldn't keep up, which
    would make the measurement wrong, so it is logged and checked.
    """
    prompt_iter = cycle(prompts)
    t0 = time.monotonic()
    records: list[dict] = []

    async def one(offset: float, prompt: str) -> None:
        sent_at = time.time()
        lag = time.monotonic() - t0 - offset
        res = await complete_on_new_connection(url, backend, prompt, max_tokens)
        records.append(record(res, sent_at, sched_offset_s=offset, lag_s=lag, **tags))

    tasks = []
    for offset in arrivals:
        await asyncio.sleep(max(0.0, t0 + offset - time.monotonic()))
        tasks.append(asyncio.create_task(one(offset, next(prompt_iter))))
    await asyncio.gather(*tasks)
    return records


def step_summary(records: list[dict]) -> dict:
    """Throughput and latency of one load step (all records of one setting)."""
    ok = [r for r in records if r["ok"]]
    if not ok:
        return {"requests": len(records), "ok": 0}
    start = min(r["sent_at"] for r in records)
    end = max(r["sent_at"] + r["e2e_s"] for r in ok)
    wall = end - start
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
        "lag_s": summarize(r.get("lag_s") for r in records),   # open loop only
    }
