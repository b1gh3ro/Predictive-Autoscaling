# Measurement foundations: results, prompts, load, profiles, session check

This page covers the building blocks every measurement stands on. None of them talk to Kubernetes; they decide how numbers are produced, saved and compared.
Read in order: `results.py` (the folder each run writes, with what's needed to trust it), `prompts.py` (prompts of an exact token length), `loadgen.py` (sending load and summarizing one step), `profiling/store.py` (the committed profile file) and `profiling/session.py` (is the machine as fast today as when the profile was measured?).
The profilers that use all of this are on [06-profilers.md](06-profilers.md); the replayer on [07-replay-and-analysis.md](07-replay-and-analysis.md).

## `src/pas/results.py`

**What it's for.** Every measurement gets its own folder under `results/`, holding the resolved config, a snapshot of the machine and code, and the raw records. The profilers and `pas replay` create one with `RunDir` after calling `require_ac_power`. The point is that a number in NOTES.md can always be traced back to exactly what produced it ("save the resolved config with every result", CLAUDE.md).

### Lines 1–24: Layout and imports

```python
"""Results folders: every measurement is saved with everything needed to reproduce and trust it.

Layout of one run:  results/<YYYYmmdd-HHMMSS>_<kind>_<experiment name>/
  config.yaml         the fully resolved config (base + overrides)
  environment.json    machine state: git commit, power source, CPU, versions, ...
  *.jsonl / *.json    the measurements themselves (one JSON object per line in .jsonl)

Folders are never reused or overwritten: a name that already exists gets a
numeric suffix.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import platform
import shutil
from datetime import UTC, datetime
from pathlib import Path

from pas.config import REPO_ROOT, Config, dump_config
from pas.util import PasError, run
```

The docstring is the folder layout; the imports are standard library plus the config and `run` helpers.

### Lines 27–51: RunDir: one folder per run

```python
class RunDir:
    """One experiment's output folder."""

    def __init__(self, cfg: Config, kind: str, power: str | None = None):
        """`power`: the power source if the caller already checked it (avoids asking Windows twice)."""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = REPO_ROOT / cfg.experiment.results_dir / f"{stamp}_{kind}_{cfg.experiment.name}"
        path, n = base, 1
        while path.exists():   # two runs in the same second: never overwrite, add a suffix
            n += 1
            path = base.with_name(f"{base.name}-{n}")
        path.mkdir(parents=True)
        self.path = path
        (path / "config.yaml").write_text(dump_config(cfg))
        self.write_json("environment.json", environment_snapshot(cfg, power))

    def write_json(self, name: str, obj) -> Path:
        p = self.path / name
        p.write_text(json.dumps(obj, indent=2, default=str) + "\n")
        return p

    def append_jsonl(self, name: str, obj) -> None:
        """Append one record as a line. Written as we go, so a crash keeps everything measured so far."""
        with open(self.path / name, "a") as f:
            f.write(json.dumps(obj, default=str) + "\n")
```

- A result is never overwritten: it is evidence a NOTES.md entry may cite.
- `config.yaml` and `environment.json` are written before measuring, so even a run that crashes early says what it was.
- `append_jsonl` reopens the file per line, so a crash loses at most the request in progress.

### Lines 54–87: Power source, and refusing battery runs

```python
def power_source() -> str:
    """'ac', 'battery' or 'unknown'.

    On WSL2 the battery belongs to Windows, so ask Windows whether mains power
    is connected (the battery driver's PowerOnline). Win32_Battery.BatteryStatus,
    asked before 2026-11-13, said "on AC" for half an hour while the battery
    drained from 48% to 40%, and a measurement ran throttled (NOTES.md, Stage 6).
    On plain Linux, read /sys/class/power_supply. A desktop or server without a
    battery is 'ac'.
    """
    if shutil.which("powershell.exe"):
        out = run(["powershell.exe", "-NoProfile", "-Command",
                   "(Get-CimInstance -Namespace root\\wmi -ClassName BatteryStatus).PowerOnline"],
                  echo=False, capture=True, check=False).stdout.split()
        if not out:
            return "ac"   # no battery reported
        # One line per battery: on mains if any says True.
        return "ac" if "True" in out else "battery" if "False" in out else "unknown"
    supplies = list(Path("/sys/class/power_supply").glob("*/online"))
    if not supplies:
        return "ac"
    return "ac" if any(p.read_text().strip() == "1" for p in supplies) else "battery"


def require_ac_power(cfg: Config) -> str:
    """Raise PasError on battery if the config requires AC power. Returns the power source."""
    source = power_source()
    if source == "unknown":
        print("warning: could not tell whether the machine is on battery; recorded as 'unknown'")
    if source == "battery" and cfg.experiment.require_ac_power:
        raise PasError("on battery power: the CPU is throttled and results would not be comparable.\n"
                       "plug in (and set Windows power mode to 'Best performance'), "
                       "or override with --set experiment.require_ac_power=false")
    return source
```

On battery the laptop throttles its CPU: TTFT was 3x and TPOT 1.5x worse (NOTES.md, 2026-10-04). So battery runs are refused by default and the power source is always recorded. On WSL2 only Windows sees the battery, hence `powershell.exe`. It asks the battery driver whether mains power is connected (`PowerOnline`, one line per battery). The more common `Win32_Battery.BatteryStatus` is not used any more: on 2026-11-13 it reported "on AC" for half an hour while the battery drained, and a two-hour measurement started throttled and had to be thrown away. `unknown` only warns, so machines we can't read aren't blocked.

### Lines 90–104: Model file hash, cached

```python
def file_sha256(path: Path) -> str:
    """SHA-256 of a file, cached next to it (keyed by size and mtime) because hashing 500 MB takes a moment."""
    st = path.stat()
    cache = path.with_name(path.name + ".sha256")
    key = f"{st.st_size}:{st.st_mtime_ns}"
    if cache.exists():
        cached_key, _, digest = cache.read_text().strip().partition(" ")
        if cached_key == key:
            return digest
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    cache.write_text(f"{key} {h.hexdigest()}\n")
    return h.hexdigest()
```

The hash proves which exact weights were measured. Hashing 500 MB takes seconds, so the digest is cached next to the model, valid while size and modification time are unchanged.

### Lines 107–131: Code state: which code produced this run

```python
def _git(*args: str) -> str:
    # Only trailing newlines are removed: `git status --porcelain` lines start with a
    # meaningful space (" M file" = modified, not staged), which strip() would eat.
    return run(["git", "-C", str(REPO_ROOT), *args], echo=False, capture=True, check=False).stdout.rstrip("\n")


# Files whose changes can change a measurement. Docs and notes don't count.
CODE_PATHS = ("src/", "scripts/", "configs/", "tests/", "pyproject.toml", "uv.lock")


@functools.cache
def code_state() -> dict:
    """The git commit, and whether code had uncommitted changes, as of this process's first use.

    Cached for the whole process on purpose: Python loads the code once, when a
    program starts, so a long measurement script keeps running the code it
    started with even if files are edited or commits are made meanwhile.
    Re-reading git for every results folder would then record code the
    process isn't running (this happened in the Stage 4 measurement; NOTES.md).
    """
    # -z: entries end with NUL and paths are never quoted; each entry is "XY path".
    changed = [entry[3:] for entry in _git("status", "--porcelain", "-z").split("\0") if len(entry) > 3]
    return {"git_commit": _git("rev-parse", "HEAD"),
            # Uncommitted code changes mean the commit alone does not reproduce this run.
            "git_dirty": any(path.startswith(CODE_PATHS) for path in changed)}
```

- `functools.cache` runs git once per process. Python loads a program's code when it starts, so a script running for hours keeps executing that code even if files are edited or commits made meanwhile. Asking git again for each results folder would record code the process isn't running.
- `git_dirty` counts only changes under `CODE_PATHS` (untracked files included). Edits to NOTES.md, docs or the committed profile file can't change a measurement, so they don't mark a run unreproducible. Each `git status --porcelain -z` entry is `XY path` (two status letters, a space, the path), ended by a NUL byte; with `-z` paths are never quoted. `_git` removes only trailing newlines: a plain edit shows as ` M path`, and `strip()` would eat that leading space, shift the path by one character and miss the change (a bug found while writing this walkthrough).

### Lines 134–158: Environment snapshot

```python
def environment_snapshot(cfg: Config, power: str | None = None) -> dict:
    """Everything about the machine and code that could change a measurement."""
    cpu_model = next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                      if line.startswith("model name")), platform.processor())
    mem_kb = next(int(line.split()[1]) for line in Path("/proc/meminfo").read_text().splitlines()
                  if line.startswith("MemTotal"))
    model = cfg.model.local_path
    return {
        "time_utc": datetime.now(UTC).isoformat(),
        **code_state(),
        "power_source": power or power_source(),
        "hostname": platform.node(),
        "kernel": platform.release(),
        "cpu_model": cpu_model,
        "cpu_count": os.cpu_count(),
        "mem_total_gib": round(mem_kb / 2**20, 1),
        "load_avg_1m": os.getloadavg()[0],   # >0 before we start = something else is using the CPU
        "docker_version": (run(["docker", "version", "--format", "{{.Server.Version}}"],
                               echo=False, capture=True, check=False).stdout.strip()
                           if shutil.which("docker") else None),   # e.g. a GPU node without Docker
        "backend_image": cfg.backend.image,
        "model_file": str(model),
        "model_sha256": file_sha256(model) if model.exists() else None,
        "emulated_startup_delay_s": cfg.cluster.emulated_startup_delay_s,
    }
```

Each field is something that could change a measurement. `docker_version` is `None` where Docker isn't installed (a future GPU node). `emulated_startup_delay_s` is also in `config.yaml`, but it shifts every startup number, so it is repeated here.

## `src/pas/prompts.py`

**What it's for.** Prefill cost grows with prompt length, and each token occupies KV cache, so a trace request with 812 input tokens must be replayed with exactly 812 tokens. `PromptFactory` builds such prompts from random common words and checks them with the server's own tokenizer. The capacity profiler, the startup probe, the session check and the replayer all use it, always before the timed part starts.

### Lines 1–25: Purpose and imports

```python
"""Prompts with an exact number of tokens.

A trace says "this request had 812 input tokens". To reproduce its cost we
need a prompt that the model's tokenizer turns into exactly 812 tokens. Words
and tokens don't map 1:1 (a rare word can be several tokens), so we build text
from random common words and then check and trim it with the server's own
tokenizer.

Every prompt starts with a unique, random sequence of words, so no two prompts
share a prefix. That matters once prefix caching is on (vLLM enables it by
default): repeated prompts would hit the cache and look unrealistically cheap.
Caveat: the capacity profiler and the session check prepare a fixed number
of prompts and cycle through them if a step needs more (loadgen.closed_loop),
so long steps do repeat prompts. Harmless with llama.cpp's prompt cache off;
on vLLM, generate enough prompts or turn prefix caching off for those steps.
"""

from __future__ import annotations

import random

import httpx

from pas.backends.base import ModelServerBackend
from pas.util import PasError
```

The docstring's caveat matters in Phase 2: repeated prompts would hit vLLM's prefix cache and look cheap.

### Lines 27–35: The word list

```python
# Common English words; for Qwen's tokenizer each is one token when preceded by a space.
WORDS = (  # noqa: SIM905 -- one readable string beats a 120-item list literal
    "time year people way day man thing woman life child world school state family student group country "
    "problem hand part place case week company system program question work government number night point "
    "home water room mother area money story fact month lot right study book eye job word business issue "
    "side kind head house service friend father power hour game line end member law car city community name "
    "president team minute idea kid body information back parent face others level office door health person "
    "art war history party result change morning reason research girl guy moment air teacher force education"
).split()
```

One token per word, so the first guess is close.

### Lines 38–53: Factory state and token counting

```python
class PromptFactory:
    """Builds unique prompts of exact token lengths, asking the server's tokenizer to check each one."""

    def __init__(self, base_url: str, backend: ModelServerBackend, seed: int):
        self.base_url = base_url
        self.backend = backend
        self.rng = random.Random(seed)   # seeded: the same seed gives the same prompts (reproducible)
        self._cache: dict[str, int] = {}

    def _count(self, client: httpx.Client, text: str) -> int:
        if text not in self._cache:
            path, body = self.backend.tokenize_request(text)
            r = client.post(self.base_url + path, json=body, timeout=30)
            r.raise_for_status()
            self._cache[text] = self.backend.token_count(r.json())
        return self._cache[text]
```

Seeded, so a run is reproducible. Counting goes through the backend (`tokenize_request`, `token_count`), so this file knows no server's endpoints.

### Lines 55–71: Building one prompt of exact length

```python
    def _make(self, client: httpx.Client, n_tokens: int) -> str:
        words = [self.rng.choice(WORDS) for _ in range(n_tokens)]   # ~1 token per word: a close first guess
        n = self._count(client, " ".join(words))
        # Fix the length one word at a time. Each step changes the count by about
        # one token, so this takes a few steps; random new words keep it from
        # oscillating, and the bound turns a tokenizer surprise into a clear error.
        for _ in range(4 * n_tokens + 50):
            if n == n_tokens:
                return " ".join(words)
            if n > n_tokens:
                words.pop()
            else:
                words.append(self.rng.choice(WORDS))
            n = self._count(client, " ".join(words))
        if n == n_tokens:
            return " ".join(words)
        raise PasError(f"could not build a prompt of exactly {n_tokens} tokens (stuck at {n})")
```

Add or drop one word at a time until the server's count is exact. Random words mean no two prompts share a prefix. The bound turns a tokenizer surprise into a `PasError` instead of a hang.

### Lines 73–87: Public entry points

```python
    def make_each(self, lengths: list[int]) -> list[str]:
        """One unique prompt per requested length, in order (one HTTP connection for all of them).

        Built once, before a measurement, so building them isn't timed.
        """
        with httpx.Client() as client:
            return [self._make(client, n) for n in lengths]

    def make_many(self, n_tokens: int, count: int) -> list[str]:
        """`count` distinct prompts of n_tokens each."""
        return self.make_each([n_tokens] * count)

    def make(self, n_tokens: int) -> str:
        """One unique prompt of exactly n_tokens tokens."""
        return self.make_each([n_tokens])[0]
```

The replayer calls `make_each` with one length per trace request; the profilers use `make_many`. All are called before timing starts.

## `src/pas/loadgen.py`

**What it's for.** It sends load to a server and turns each request into one record (a dict), then summarizes a step. It offers both a [closed loop](00-index.md#concepts-explained-once-here-pages-link-back) (capacity sweeps, session check) and an [open loop](00-index.md#concepts-explained-once-here-pages-link-back) with [Poisson arrivals](00-index.md#concepts-explained-once-here-pages-link-back) (capacity at fractions of the best rate, and trace replay in Stage 4). `step_summary` is the one definition of "a step's throughput and latency"; the profilers, the session check and the replayer all use it.

### Lines 1–32: Purpose and imports

```python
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
```

A closed loop can never overload the server, so it hides queueing, which is what autoscaling is about; hence both.

### Lines 35–54: One record per request; TTFT including failures

```python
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
```

- `record` drops the generated text (it would bloat `requests.jsonl`). Two send times: see [clocks](00-index.md#concepts-explained-once-here-pages-link-back); on WSL2 the wall clock jumped back 0.5–0.8 s mid-run.
- `ttft_or_giveup`: TTFT percentiles over successes alone hid timeouts, so under the worst overload the tail looked *better* (NOTES.md, 2026-10-11). `replay.py` and `analysis.py` use it.

### Lines 57–86: Closed loop

```python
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
```

- The stopping rule guarantees a minimum *count* (a tail percentile needs it); `max_s` stops a very slow setting from running forever.
- `started += 1` needs no lock: asyncio switches tasks only at `await`.
- One shared `no_reuse_client()`: a new connection per request so a Service balances each one, but one client object, because building one per request cost ~20 ms of CPU and stalled the event loop (NOTES.md, 2026-10-11).

### Lines 89–123: Poisson schedule and planned requests

```python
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
```

- `expovariate(rate)` divides a seeded random draw by `rate`, so at 2 req/s the schedule is the 1 req/s one squeezed into half the time ([common random numbers](00-index.md#concepts-explained-once-here-pages-link-back)).
- The count rule exists because duration-sized steps all got exactly 23 arrivals instead of 30 (NOTES.md, Stage 3).
- `Planned` gives each request its own prompt, length and tags, as a trace needs; `same_shape` is the capacity-profiling case.

### Lines 126–164: Open loop

```python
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
```

- Each request starts as its own task and the scheduler moves on without waiting: a slow server builds a queue instead of slowing the sender.
- The broad `except` records a failure with its time so far (`e2e_s`), which `ttft_or_giveup` relies on.
- `on_send` and `on_record` are *hooks*: optional functions the caller passes in, called at fixed moments. `on_send(p)` runs just before a request leaves, `on_record(rec)` as soon as it has ended, successfully or not. Together they mark the two moments a request enters and leaves the system. `replay.py` uses the pair to keep the counters the autoscaling controller reads (requests arrived and their prompt tokens; requests completed and their output tokens), because llama.cpp exports no request counter of its own. The load generator stands where an API gateway would in production. With hooks, `open_loop` itself knows nothing about controllers, and the profilers that pass neither hook are unaffected.
- Both hooks run inside the event loop, between requests, so they must be quick: a slow hook would delay the next sends and show up as `lag_s`.
- For scale-down research: requests cut off by a removed replica appear as failed records with partial timing, the data needed to count work lost to an abort.

### Lines 167–195: Summary of one step

```python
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
```

- The same keys come back even when every request failed, so callers (`compact_step`, `step_line`, the session check) only need to test `step["ok"]`.
- Duration runs from the first send to the last *successful* end; failures that end later don't stretch it. The replayer measures cost separately (`makespan_s`).
- Closed-loop records have no `lag_s`, so `lag` is `{"n": 0}` and `generator_lagging` is false.

### Lines 198–224: Compact step and printed line

```python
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
```

`compact_step` is what the profile file keeps per step; an all-failed step becomes just `{"ok": 0, "errors": N}`. `step_line` is the progress print for every step.

## `src/pas/profiling/store.py`

**What it's for.** The profile file `profiles/<hardware>/<model>.yaml` holds the summarized startup and capacity measurements of one model on one hardware. The profilers write it (`update_profile`); `slo.py` reads the capacity mixes, and the session check reads the reference point. Later, autoscalers and the Phase 3 simulator will read it. It is committed to git; the raw data in `results/` is not.

### Lines 1–20: Purpose and imports

```python
"""The profile file: what we measured about one model on one kind of hardware, machine-readable.

    profiles/<hardware.profile>/<model.name>.yaml

It has one section per measurement (`startup`, `capacity`). Each `pas profile`
command rewrites only its own section and records which results folder the
numbers came from. Autoscalers (capacity per replica, startup time) and the
simulator read this file. It is committed to git; the raw
per-request data in results/ is not.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import yaml

from pas.config import REPO_ROOT, Config
```

One section per measurement.

### Lines 23–29: Locating and reading the profile

```python
def profile_path(cfg: Config) -> Path:
    return REPO_ROOT / cfg.profiling.profiles_dir / cfg.hardware.profile / f"{cfg.model.name}.yaml"


def load_profile(cfg: Config) -> dict:
    path = profile_path(cfg)
    return (yaml.safe_load(path.read_text()) or {}) if path.exists() else {}   # an empty file loads as None
```

A missing file and an empty file both read as `{}`, so the first profiler run needs no special case.

### Lines 32–58: Replacing one section

```python
def update_profile(cfg: Config, section: list[str], data: dict, source: Path) -> Path:
    """Replace one (possibly nested) section of the profile file, keeping everything else.

    section=["startup", "warm_page_cache"] replaces profile["startup"]["warm_page_cache"].
    """
    profile = load_profile(cfg)
    profile.update({"hardware": cfg.hardware.profile, "model": cfg.model.name})
    parent = profile
    for key in section[:-1]:
        parent = parent.setdefault(key, {})
    env = source / "environment.json"   # written by RunDir when the measurement started
    measured_at = (json.loads(env.read_text())["time_utc"] if env.exists()
                   else datetime.now(UTC).isoformat(timespec="seconds"))
    parent[section[-1]] = {
        "measured_at": measured_at,   # when the data was measured, not when this file was written
        "source": str(source.relative_to(REPO_ROOT)),   # results folder holding the raw data
        # The setup THIS section was measured with. Stored per section, because
        # sections can be re-measured separately with different settings.
        "setup": {"backend": cfg.backend.kind, "image": cfg.backend.image, "params": cfg.backend.params,
                  "cpus_per_replica": cfg.hardware.cpus_per_replica,
                  "emulated_startup_delay_s": cfg.cluster.emulated_startup_delay_s},
        **data,
    }
    path = profile_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(profile, sort_keys=False))
    return path
```

- `measured_at` comes from the results folder, not "now": a profile rebuilt from old results (end of Stage 3) must still date the data correctly.
- The session check compares `setup` with the current backend params.
- The file is rewritten from parsed data, so hand-written comments in it are lost; put them in NOTES.md.

## `src/pas/profiling/session.py`

**What it's for.** This laptop's throughput varies about 30% between sessions but only 2–5% within one (NOTES.md, Stage 3). So before an experiment, the [session check](00-index.md#concepts-explained-once-here-pages-link-back) re-measures the profile's reference point and records the ratio. `replay()` calls it when asked (`pas replay --session-check`; the Stage 4 fixed-replica script asks for every replay), and the result is saved as `session_check.json`, which `analysis.py` reads. Comparing runs whose ratios differ compares machines, not policies.

### Lines 1–19: Purpose and imports

```python
"""Session check: is the machine performing today like it did when the profile was measured?

This laptop varies ~30% between sessions but only 2-5% within one (NOTES.md,
Stage 3), so experiments start by re-measuring the profile's reference point
(first request shape, one request at a time) and record the ratio. Comparing
experiments from sessions whose ratios differ is comparing machines, not
policies.
"""

from __future__ import annotations

import asyncio

from pas.backends import get_backend
from pas.config import Config
from pas.loadgen import closed_loop, compact_step, step_line, step_summary
from pas.profiling.store import load_profile
from pas.prompts import PromptFactory
from pas.util import PasError
```

Built entirely from the pieces above.

### Lines 22–50: Measuring the reference point now

```python
def session_check(cfg: Config, url: str) -> dict:
    """Measure the profile's reference point now; return the ratio to the profile's throughput."""
    capacity = load_profile(cfg).get("capacity", {})
    ref = capacity.get("reference")
    if not ref:
        raise PasError("the profile has no capacity reference point; run: uv run pas profile capacity")
    cp = cfg.profiling.capacity
    tolerance = cfg.profiling.session_tolerance
    backend = get_backend(cfg)
    prompts = PromptFactory(url, backend, cfg.experiment.seed).make_many(ref["input_tokens"], cp.min_requests_per_step)
    print(f"session check: reference shape {ref['input_tokens']}/{ref['output_tokens']} tokens, one request at a time ...")
    step = step_summary(asyncio.run(closed_loop(url, backend, prompts, ref["output_tokens"], 1,
                                                cp.min_step_s, cp.max_step_s, cp.min_requests_per_step,
                                                timeout_s=cfg.experiment.request_timeout_s)),
                        cfg.experiment.max_generator_lag_s)
    if not step["ok"]:
        raise PasError("session check: every reference request failed")
    setup = capacity.get("setup", {})
    if setup.get("params") not in (None, cfg.backend.params):
        print(f"  note: the profile was measured with backend params {setup['params']}, now {cfg.backend.params}")
    profile_tps = (ref["start"]["output_tok_per_s"] + ref["end"]["output_tok_per_s"]) / 2
    ratio = step["output_tok_per_s"] / profile_tps
    ok = abs(ratio - 1) <= tolerance
    print(step_line("session reference", step))
    print(f"  {ratio:.0%} of the profile's reference throughput"
          + ("" if ok else f"  <- outside ±{tolerance:.0%}: this machine is not performing like when "
                           "the profile was measured"))
    return {"profile_output_tok_per_s": profile_tps, "now": compact_step(step, cp.min_requests_per_step),
            "ratio": ratio, "within_tolerance": ok}
```

- One request at a time is the least noisy load. The profile's figure averages the reference measured at the start and end of the capacity run, absorbing drift within it.
- A changed backend setting is noted: the ratio may then reflect the config, not the machine.
- Outside the tolerance it only warns and records `within_tolerance: false`; the analysis decides (a battery session read 78%, another 123%; NOTES.md, Stage 4).
