# Tests: measurement, profilers, SLO, trace, replay, analysis

The unit tests for the code that produces numbers: load generation, results folders and the profile
file, the profilers, the SLO, trace loading, replay summaries, and analysis. Each of these code paths
can break *quietly* (the experiment still prints numbers, just wrong ones), so most tests pin down one
such bug. Read in the order of the pipeline: load → results → profiles → SLO → trace → replay → analysis.
The shared fixtures (`record`, `results_root`, `burstgpt`, `no_sleep`, `cfg`) live in
`tests/conftest.py`, explained on [page 09](09-tests-setup-and-cluster.md#testsconftestpy).

## `tests/test_loadgen.py`

**What it's for.** Tests `pas.loadgen` (arrival schedules, step summaries, the closed and open loops)
and `pas.prompts` (exact-length prompts) with fake requests, so no model server is needed. Every profiler
and every replay reports throughput and latency through these functions, and several tests encode Stage 3
method bugs (NOTES.md, Stage 3, "Method problems").

### Lines 1–13: Imports
```python
"""Load generation (pas.loadgen) and exact-length prompts (pas.prompts), with fake requests."""

import asyncio
import random

import pytest

from pas import loadgen
from pas.client import RequestResult
from pas.loadgen import compact_step, poisson_arrivals, step_line, step_summary, ttft_or_giveup
from pas.util import PasError

MAX_LAG = 0.1
```
Imports, plus `MAX_LAG`, the open-loop lag limit passed to `step_summary` (normally
`experiment.max_generator_lag_s`).

### Lines 16–35: Poisson arrivals
```python
def test_poisson_arrivals_rate_and_reproducibility():
    a = poisson_arrivals(10, seed=1, min_s=200, max_s=200)
    assert a == poisson_arrivals(10, seed=1, min_s=200, max_s=200)   # same seed, same schedule
    assert all(0 < x < 200 for x in a) and a == sorted(a)
    assert 1800 < len(a) < 2200                                        # ~ rate * duration
    gaps = [b - a_ for a_, b in zip(a, a[1:], strict=False)]
    assert sum(gaps) / len(gaps) == pytest.approx(0.1, rel=0.1)       # mean gap = 1 / rate


def test_poisson_arrivals_reach_min_count_within_max():
    # The bug this guards against: sizing a step by duration gave 23 arrivals when 30 were wanted.
    for rate in (0.1, 0.5, 2.0):
        a = poisson_arrivals(rate, seed=0, min_s=20, max_s=10_000, min_count=30)
        assert len(a) == 30 or (len(a) > 30 and a[-1] < 20)   # exactly 30, unless 20 s holds more
    capped = poisson_arrivals(0.05, seed=0, min_s=1, max_s=50, min_count=30)
    assert len(capped) < 30 and all(x < 50 for x in capped)      # never past max_s, even if short of min_count
    # Common random numbers: the same seed at double the rate is the same schedule, twice as fast.
    slow = poisson_arrivals(1.0, seed=7, min_s=0, max_s=1e9, min_count=20)
    fast = poisson_arrivals(2.0, seed=7, min_s=0, max_s=1e9, min_count=20)
    assert fast == pytest.approx([x / 2 for x in slow])
```
- First test: the schedule is reproducible, sorted, inside the duration, and has the right rate. The
  1800–2200 band is about ±4.5 standard deviations of a Poisson count, so it never fails by chance but
  catches a wrong rate (e.g. using 1/rate).
- Second test: steps are sized by *count*. It guards the bug where duration-sized steps held exactly 23
  arrivals instead of 30 (NOTES.md, Stage 3), checks that `max_s` is a hard cap, and checks
  [common random numbers](00-index.md#concepts-explained-once-here-pages-link-back): double the rate
  gives the same schedule at half the times.

### Lines 38–72: Step summaries
```python
# ---------------------------------------------------------------- step summaries

def test_step_throughput_spans_first_send_to_last_success(record):
    s = step_summary([record(0.0, 1.0), record(1.0, 1.0), record(0.5, 0.2, ok=False)], MAX_LAG)
    assert s["requests"] == 3 and s["ok"] == 2 and s["errors"] == 1
    assert s["wall_s"] == pytest.approx(2.0)          # first send at 0, last finish at 2
    assert s["output_tok_per_s"] == pytest.approx(10.0)


def test_step_summary_has_the_same_keys_when_everything_failed(record):
    good, bad = step_summary([record()], MAX_LAG), step_summary([record(ok=False)], MAX_LAG)
    assert set(good) == set(bad) and bad["ok"] == 0 and bad["req_per_s"] == 0.0


def test_step_summary_ignores_wall_clock_jumps(record):
    # The second request's wall time jumped back 0.8 s (WSL time sync); monotonic times are fine.
    s = step_summary([record(0.0, 1.0), record(1.0, 1.0, wall_offset=999.2)], MAX_LAG)
    assert s["wall_s"] == pytest.approx(2.0)


def test_step_summary_flags_a_lagging_load_generator(record):
    assert not step_summary([record(0, 1, lag=0.001), record(1, 1, lag=0.002)], MAX_LAG)["generator_lagging"]
    assert step_summary([record(0, 1, lag=0.5), record(1, 1, lag=0.6)], MAX_LAG)["generator_lagging"]


def test_step_formatting_without_tpot(record):
    step = step_summary([record(tpot=None), record(sent=1, tpot=None)], MAX_LAG)   # 1-token outputs
    assert "nan" in step_line("x", step)
    assert compact_step(step, min_requests=5)["low_count"] is True
    assert compact_step(step_summary([record(ok=False)], MAX_LAG), 5) == {"ok": 0, "errors": 1}


def test_failed_requests_count_at_their_give_up_time(record):
    assert ttft_or_giveup(record(ttft=0.2)) == 0.2
    assert ttft_or_giveup(record(ok=False, e2e=300.0)) == 300.0
```
- Throughput is measured from the first send to the last *successful* finish (20 tokens / 2 s). Dividing
  by summed request durations, ignoring overlap, would be wrong.
- An all-failed step has the same keys as a good one, so callers need no special case.
- The second record's wall clock jumped back 0.8 s; the duration is still 2.0 s because only
  monotonic times are used ([wall vs monotonic](00-index.md#concepts-explained-once-here-pages-link-back)).
  Using `sent_at` would give 1.2 s and inflate throughput by 67%.
- Lags of 1–2 ms must not raise `generator_lagging`; 0.5 s must.
- One-token outputs have no TPOT: the printed line shows `nan` instead of crashing, and a step short of
  `min_requests` is marked `low_count`.
- `ttft_or_giveup` counts a failed request at its give-up time, so timeouts can't vanish from the latency
  tail.

### Lines 75–106: Closed and open loops with fake requests
```python
# ---------------------------------------------------------------- load loops (fake requests)

def _fake_requests(monkeypatch, delay_s=0.01, fail_on=None):
    async def fake(client, url, backend, prompt, max_tokens):
        if prompt == fail_on:
            raise RuntimeError("unexpected")          # not an HTTP error: used to end the whole replay
        await asyncio.sleep(delay_s(prompt) if callable(delay_s) else delay_s)
        return RequestResult(ok=True, ttft_s=0.001, tpot_s=0.001, e2e_s=0.01, prompt_tokens=1, completion_tokens=2)

    monkeypatch.setattr(loadgen, "stream_completion", fake)


def test_closed_loop_runs_until_min_requests_but_not_past_max_s(monkeypatch):
    _fake_requests(monkeypatch)
    recs = asyncio.run(loadgen.closed_loop("u", None, ["p"], 2, concurrency=2, min_s=0.0, max_s=5.0, min_requests=25,
                                           timeout_s=1))
    # Exactly 25: the count is checked and incremented with no await in between, so the
    # two clients can't both pass the check for request number 25.
    assert len(recs) == 25
    recs = asyncio.run(loadgen.closed_loop("u", None, ["p"], 2, concurrency=1, min_s=0.0, max_s=0.05,
                                           min_requests=10**6, timeout_s=1))
    assert len(recs) < 10


def test_open_loop_saves_each_record_as_it_ends_and_survives_errors(monkeypatch):
    _fake_requests(monkeypatch, delay_s=lambda p: 0.01 if p == "fast" else 0.05, fail_on="boom")
    seen = []
    plan = [loadgen.Planned(0.0, "slow", 2), loadgen.Planned(0.0, "fast", 2), loadgen.Planned(0.0, "boom", 2)]
    recs = asyncio.run(loadgen.open_loop("u", None, plan, timeout_s=1, on_record=seen.append))
    assert len(recs) == 3 and len(seen) == 3
    assert [r["ok"] for r in seen] == [False, True, True]   # saved in the order they ended: boom, fast, slow
    assert "RuntimeError" in seen[0]["error"]
```
- `_fake_requests` replaces `stream_completion` with a coroutine that sleeps and succeeds, or raises a
  non-HTTP error for one prompt.
- Closed loop: exactly 25 requests with two clients. Checking and incrementing the count without an
  `await` in between means two clients can't both start request 25. With a huge `min_requests`, `max_s`
  still stops the step.
- Open loop: each record reaches `on_record` as soon as its request ends (order boom, fast, slow), and an
  unexpected exception becomes one failed record instead of ending the replay. Both were Stage 4 fixes
  (NOTES.md, 2026-10-11): a crash mid-replay now keeps the data written so far.

### Lines 109–133: Exact-length prompts
```python
# ---------------------------------------------------------------- prompts

def _factory(cfg, count):
    from pas.backends import get_backend
    from pas.prompts import PromptFactory

    pf = PromptFactory("http://unused", get_backend(cfg), seed=3)
    pf._count = lambda client, text: count(text)
    pf.rng = random.Random(3)
    return pf


def test_prompt_factory_reaches_the_exact_length(cfg):
    """Fake tokenizer: words count 1 token, except 'information' = 2."""
    count = lambda text: sum(2 if w == "information" else 1 for w in text.split())   # noqa: E731
    pf = _factory(cfg, count)
    for n in (1, 5, 64, 300):
        assert count(pf.make(n)) == n
    assert len(set(pf.make_many(20, 5))) == 5    # distinct: no shared prefixes for a prefix cache to exploit


def test_prompt_factory_gives_up_loudly_on_an_impossible_length(cfg):
    pf = _factory(cfg, lambda text: 2 * len(text.split()))   # every word is 2 tokens: odd counts are impossible
    with pytest.raises(PasError, match="exactly 7 tokens"):
        pf.make(7)
```
- `_factory` swaps the server's tokenizer for a fake word counter, so `PromptFactory` runs offline.
- With "information" counting as 2 tokens, the factory must still hit 1, 5, 64 and 300 tokens exactly,
  and 5 prompts of one length must be distinct (no shared prefix for a prefix cache to exploit).
- If every word is 2 tokens, 7 tokens is impossible: the factory must stop with a clear `PasError`
  instead of looping forever.

## `tests/test_results_and_profiles.py`

**What it's for.** Tests `pas.results` (results folders, the AC-power guard, the git provenance recorded
with each run) and `pas.profiling.store` (the per-hardware profile file). These protect the record of
*what* was measured and *under which conditions*, which every later comparison depends on.

### Lines 1–10: Imports
```python
"""Results folders and provenance (pas.results), and the profile file (pas.profiling.store)."""

import json

import pytest

from pas import results
from pas.config import load_config
from pas.profiling import store
from pas.util import PasError
```
Standard imports.

### Lines 13–27: Results folders and the power guard
```python
def test_run_dir_never_overwrites(results_root):
    cfg = load_config(sets=["experiment.name=t"])
    a, b = results.RunDir(cfg, "x"), results.RunDir(cfg, "x")    # same second -> must not collide
    assert a.path != b.path and a.path.exists() and b.path.exists()
    assert (a.path / "config.yaml").exists()
    a.append_jsonl("r.jsonl", {"i": 1})
    a.append_jsonl("r.jsonl", {"i": 2})
    assert [json.loads(x)["i"] for x in (a.path / "r.jsonl").read_text().splitlines()] == [1, 2]


def test_require_ac_power(cfg, monkeypatch):
    monkeypatch.setattr(results, "power_source", lambda: "battery")
    with pytest.raises(PasError):
        results.require_ac_power(cfg)
    assert results.require_ac_power(load_config(sets=["experiment.require_ac_power=false"])) == "battery"
```
- Two `RunDir`s created in the same second must get different folders: a measurement can never
  overwrite another. `config.yaml` is saved in each, and `append_jsonl` appends in order. The
  `results_root` fixture keeps all of this in `tmp_path`.
- On battery, `require_ac_power` must raise unless the config turns it off. A silent pass would let
  throttled runs (about 3× slower TTFT, NOTES.md Stage 1) into the results.

### Lines 30–62: Git provenance
```python
@pytest.mark.parametrize("status,dirty", [
    ("?? profiles/laptop-cpu/x.yaml\0", False),   # measurement output
    (" M NOTES.md\0 M docs/GUIDE.md\0", False),   # documentation
    (" M src/pas/cli.py\0", True),               # first entry starts with a space: must survive
    (" M configs/base.yaml\0", True),
    ("", False),
])
def test_only_code_changes_make_a_run_dirty(monkeypatch, status, dirty):
    monkeypatch.setattr(results, "_git", lambda *a: status if a[0] == "status" else "abc")
    results.code_state.cache_clear()
    try:
        assert results.code_state() == {"git_commit": "abc", "git_dirty": dirty}
    finally:
        results.code_state.cache_clear()


def test_git_output_keeps_its_leading_space(monkeypatch):
    import subprocess

    monkeypatch.setattr(results, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=" M src/x.py\0\n"))
    assert results._git("status") == " M src/x.py\0"


def test_code_state_is_read_once_per_process(monkeypatch):
    calls = []
    monkeypatch.setattr(results, "_git", lambda *a: calls.append(a) or "abc")
    results.code_state.cache_clear()
    try:
        results.code_state()
        results.code_state()   # e.g. the 8th replay of a long script: still the code the process started with
        assert len(calls) == 2  # rev-parse + status, once
    finally:
        results.code_state.cache_clear()
```
- `git_dirty` must be true only for changes that can alter a measurement (code, configs), not for
  results or notes. Otherwise every run made while editing NOTES.md would look unreproducible.
- `code_state` is cached: a long script records the code it *started* with, even if commits are made
  meanwhile (this happened in the Stage 4 measurement). `cache_clear()` in `finally` keeps the cache
  from leaking between tests.
- The first entry in a parametrized case starts with a space (` M src/pas/cli.py`): the real bug this
  guards against stripped that space and missed plain edits to a code file.
  `git_output_keeps_its_leading_space` checks `_git` itself; the others fake `_git`, so they check the
  parsing, not git's real output format.

### Lines 65–96: The profile file
```python
# ---------------------------------------------------------------- profile file

@pytest.fixture
def profiles(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "REPO_ROOT", tmp_path)
    src = tmp_path / "results" / "run1"
    src.mkdir(parents=True)
    return src


def test_update_profile_replaces_only_its_section(cfg, profiles):
    store.update_profile(cfg, ["startup", "warm"], {"x": 1}, profiles)
    store.update_profile(cfg, ["startup", "cold"], {"x": 2}, profiles)
    store.update_profile(cfg, ["capacity"], {"y": 3}, profiles)
    store.update_profile(cfg, ["startup", "warm"], {"x": 4}, profiles)   # re-measure one condition
    p = store.load_profile(cfg)
    assert p["startup"]["warm"]["x"] == 4 and p["startup"]["cold"]["x"] == 2 and p["capacity"]["y"] == 3
    assert p["startup"]["warm"]["source"] == "results/run1" and p["model"] == cfg.model.name
    assert p["startup"]["warm"]["setup"]["params"] == cfg.backend.params   # each section records its own setup


def test_profile_records_when_data_was_measured(cfg, profiles):
    (profiles / "environment.json").write_text(json.dumps({"time_utc": "2026-10-05T12:00:00+00:00"}))
    store.update_profile(cfg, ["capacity"], {}, profiles)
    assert store.load_profile(cfg)["capacity"]["measured_at"] == "2026-10-05T12:00:00+00:00"


def test_empty_profile_file_is_treated_as_empty(cfg, profiles):
    path = store.profile_path(cfg)
    path.parent.mkdir(parents=True)
    path.write_text("")
    assert store.load_profile(cfg) == {}
```
- The `profiles` fixture points the store at `tmp_path` and creates a fake source run folder.
- Re-measuring one condition (`startup.warm`) must replace only that section; `startup.cold` and
  `capacity` survive. Each section records its source folder and its own `setup`, because sections are
  measured on different days with different settings.
- `measured_at` comes from the run's `environment.json`, not from the time the profile was written.
- An empty file loads as `{}` (YAML reads it as `None`), so the next update doesn't crash.

## `tests/test_profiling.py`

**What it's for.** Tests the pure logic of the Stage 3 profilers: the capacity verdicts under the SLO
(`pas.profiling.capacity`) and the startup-phase arithmetic and log parsing (`pas.profiling.startup`).
The measurements themselves need a cluster; these tests check that the numbers are turned into the
right conclusions.

### Lines 1–13: Imports
```python
"""Profilers (pas.profiling): capacity verdicts under the SLO, startup-phase arithmetic and log parsing."""

import math
import subprocess

import pytest

from pas.backends import get_backend
from pas.config import load_config
from pas.profiling import startup
from pas.profiling.capacity import _meets_slo, judge_capacity
from pas.slo import SloModel
from pas.util import PasError
```
Standard imports; `_meets_slo` and `startup._phases` are private helpers tested directly.

### Lines 16–43: Capacity verdicts
```python
def test_a_step_without_tpot_is_judged_on_ttft_only():
    slo = SloModel(load_config(sets=["slo.mode=fixed"]))
    entry = {"errors": 0, "ttft_p95_s": 0.1, "tpot_p95_s": float("nan")}   # 1-token outputs: no TPOT
    assert _meets_slo(slo, 128, entry)
    assert not _meets_slo(slo, 128, {**entry, "errors": 1})
    assert not _meets_slo(slo, 128, {"ok": 0, "errors": 5})                  # every request failed


def test_usable_rate_ignores_a_lucky_pass_above_a_failure():
    mix = {"input_tokens": 128, "max_req_per_s": 1.0, "closed_loop": [{"concurrency": 1, "ttft_p50_s": 0.5}],
           "open_loop": [
               {"rate_per_s": 0.2, "errors": 0, "ttft_p95_s": 1.0, "tpot_p95_s": 0.03},
               {"rate_per_s": 0.3, "errors": 0, "ttft_p95_s": 3.0, "tpot_p95_s": 0.03},   # > 5 x 0.5
               {"rate_per_s": 0.4, "errors": 0, "ttft_p95_s": 2.0, "tpot_p95_s": 0.03},   # lucky pass
           ]}
    out = judge_capacity(load_config(sets=["slo.mode=scaled", "slo.ttft_scale=5"]), {"m": mix})["m"]
    assert [e["meets_slo"] for e in out["open_loop"]] == [True, False, True]
    assert out["max_rate_meeting_slo"] == 0.2
    assert out["ttft_limit_s"] == pytest.approx(2.5)
    assert math.isclose(out["open_loop"][0]["rate_per_s"], 0.2)


def test_usable_rate_never_exceeds_the_closed_loop_maximum():
    ok = {"errors": 0, "ttft_p95_s": 0.1, "tpot_p95_s": 0.01}
    mix = {"input_tokens": 512, "max_req_per_s": 0.25, "closed_loop": [{"concurrency": 1, "ttft_p50_s": 2.0}],
           "open_loop": [{"rate_per_s": 0.2, **ok}, {"rate_per_s": 0.3, **ok}]}   # 0.3 "passes" above max
    out = judge_capacity(load_config(sets=["slo.mode=scaled"]), {"m": mix})["m"]
    assert out["max_rate_meeting_slo"] == 0.25
```
- A step whose outputs are one token has `nan` TPOT. It must be judged on TTFT only (a careless
  `tpot <= limit` is false for `nan`). Any error, or a step where everything failed (no latency fields),
  fails the SLO instead of crashing.
- Usable rate is conservative: a pass at 0.4 req/s above a failure at 0.3 doesn't count, so the result is
  0.2. The TTFT limit is 5 × this shape's idle TTFT (0.5 s) = 2.5 s.
- Usable rate is capped at the closed-loop maximum: above it the queue grows, just too slowly for a short
  step to show (NOTES.md, Stage 4, "SLO model"). This rate is what an autoscaler will use as one
  replica's capacity, so overstating it would under-provision.

### Lines 46–72: Startup phases and log parsing
```python
# ---------------------------------------------------------------- startup

def test_startup_phases_are_consecutive_and_sum_to_the_total():
    markers = [("a", "x"), ("b", "y")]
    t = {"scale": 100.0, "created": 100.2, "scheduled": 100.3, "init_done": 105.3, "ready": 109.0}
    logs = {"process_start": 106.0, "a": 107.0, "b": 108.5}
    p = startup._phases(t, logs, markers, first_token_at=109.4)
    assert list(p)[:8] == ["api", "scheduling", "init_emulated_delay", "container_start", "a", "b",
                           "ready_detection", "first_token"]
    assert p["init_emulated_delay"] == pytest.approx(5.0) and p["b"] == pytest.approx(1.5)
    assert sum(p[k] for k in list(p)[:8]) == pytest.approx(p["total_to_first_token"])
    assert p["total_to_ready"] == pytest.approx(9.0)


def test_startup_log_parsing(cfg, monkeypatch):
    log = ("2026-10-05T20:17:12.128141163Z warn: something\n"
           "2026-10-05T20:17:12.143519089Z I srv load_model: loading model '/models/x.gguf'\n"
           "2026-10-05T20:17:12.914344318Z I srv load_model: initializing, n_slots = 4\n"
           "2026-10-05T20:17:12.937340717Z I srv llama_server: model loaded\n"
           "2026-10-05T20:17:12.937401311Z I srv llama_server: listening on http://0.0.0.0:8080\n")
    monkeypatch.setattr(startup, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, stdout=log))
    markers = get_backend(cfg).startup_log_markers
    times = startup._log_times(cfg, "pod", markers)
    assert times["weights_load"] - times["runtime_init"] == pytest.approx(0.770825, abs=1e-5)
    assert times["process_start"] < times["runtime_init"]
    with pytest.raises(PasError):   # a missing marker must fail loudly, not give a wrong phase
        startup._log_times(cfg, "pod", markers + [("never", "no such line")])
```
- `_phases` turns milestone times into consecutive durations: the first 8 names come in order, and they
  add up to the total. A gap or overlap between phases would make the cold-start breakdown not sum up.
- Log parsing uses a llama.cpp log excerpt with nanosecond timestamps, faking only `run`. The
  `runtime_init` → `weights_load` gap must be 0.770825 s (Python parses only microseconds, hence the
  tolerance), and the first log line, even a warning, marks `process_start`.
- A marker that never appears must raise `PasError`; a silently missing marker would produce a wrong
  phase length.

## `tests/test_slo.py`

**What it's for.** Tests `pas.slo.SloModel`, the one definition of "meets the
[SLO](00-index.md#concepts-explained-once-here-pages-link-back)" used by replay, analysis and capacity
verdicts. A wrong limit here would shift every attainment number in the project.

### Lines 1–12: Imports and a scaled SLO
```python
"""The SLO model (pas.slo): per-request limits, verdicts, and saving/restoring the SLO with results."""

import pytest

from pas.config import load_config
from pas.slo import SloModel, fit_line
from pas.util import PasError


def _scaled():
    cfg = load_config(sets=["slo.mode=scaled", "slo.ttft_scale=5", "slo.tpot_ms=100"])
    return SloModel(cfg, [(100, 0.5), (1100, 4.5)])     # idle TTFT = 0.1 + 0.004 * tokens
```
`_scaled()` builds an SLO from two idle points whose line is 0.1 s + 4 ms per token, so limits are easy
to compute by hand.

### Lines 15–37: Line fit, limits and verdicts
```python
def test_fit_line():
    a, b = fit_line([(0, 1.0), (10, 3.0), (20, 5.0)])
    assert a == pytest.approx(1.0) and b == pytest.approx(0.2)
    assert fit_line([(5, 2.0)]) == (2.0, 0.0)          # one point: flat line
    with pytest.raises(ValueError):
        fit_line([])


def test_scaled_limits_grow_with_prompt_length():
    slo = _scaled()
    assert slo.ttft_limit_s(100) == pytest.approx(2.5)
    assert slo.ttft_limit_s(1100) == pytest.approx(22.5)


def test_judge():
    slo = _scaled()
    assert slo.judge(100, 2.4, 0.05) == {"ttft_ok": True, "tpot_ok": True, "slo_ok": True}
    assert slo.judge(100, 2.6, 0.05)["slo_ok"] is False
    assert slo.judge(100, 1.0, 0.2)["tpot_ok"] is False
    assert slo.judge(100, None, None) == {"ttft_ok": False, "tpot_ok": False, "slo_ok": False}   # failed request
    assert slo.judge(100, 0.5, 0.01, completed=False)["slo_ok"] is False   # broke mid-stream
    assert slo.judge(100, 1.0, None)["tpot_ok"] is True                    # 1-token output: TPOT not judged
    assert slo.judge(100, 2.4, 0.05, ttft_scale=0.8)["ttft_ok"] is False   # limit 2.5 x 0.8 = 2.0 s
```
- `fit_line` is a least-squares line; one point gives a flat line and no points raises.
- Limits grow with prompt length: 5 × (0.1 + 0.4) = 2.5 s at 100 tokens, 22.5 s at 1100.
- `judge`: a failed request fails both checks; a request that broke mid-stream fails even though its
  first token was fast (on scale-down this is how an aborted in-flight request is counted); a missing
  TPOT on a 1-token output is not judged; `ttft_scale` tightens the limit (analysis uses it for the
  machine-speed correction).

### Lines 40–60: Modes, errors and saving the SLO
```python
def test_fixed_slo_ignores_prompt_length():
    slo = SloModel(load_config(sets=["slo.mode=fixed", "slo.ttft_ms=2000"]))
    assert slo.ttft_limit_s(10) == slo.ttft_limit_s(10_000) == 2.0


def test_scaled_slo_without_measurements_fails_loudly():
    with pytest.raises(PasError):
        SloModel(load_config(sets=["slo.mode=scaled"]), [])


def test_idle_ttft_is_scaled_mode_only():
    with pytest.raises(PasError):
        SloModel(load_config(sets=["slo.mode=fixed"])).idle_ttft_s(100)


@pytest.mark.parametrize("slo", [_scaled(), SloModel(load_config(sets=["slo.mode=fixed", "slo.ttft_ms=1500"]))])
def test_saved_slo_judges_like_the_original(slo):
    again = SloModel.from_description(slo.describe())
    assert again.describe() == slo.describe()
    for n in (10, 100, 2000):
        assert again.ttft_limit_s(n) == slo.ttft_limit_s(n)
```
- Fixed mode ignores prompt length. Scaled mode without measurements, or asking a fixed SLO for its idle
  TTFT, must raise `PasError` (the second was a crash fixed in the 2026-10-09 review).
- `describe` → `from_description` must give an SLO with the same limits, for both modes. Each run saves
  its SLO, so old runs are never silently re-judged after the profile changes.

## `tests/test_trace.py`

**What it's for.** Tests `pas.trace`: loading a window of the BurstGPT trace and describing it, and that the array loader (`load_workload`) agrees with `load_trace`. Uses the
`burstgpt` fixture, which writes a tiny CSV in BurstGPT format and returns a config pointing at it (with
`spread_within_second` off unless a test turns it on, so times are exact).

### Lines 1–11: Imports and sample rows
```python
"""Trace loading and description (pas.trace), on small synthetic BurstGPT-format files."""

import pytest

from pas import trace
from pas.config import load_config
from pas.trace import describe, load_trace
from pas.util import PasError

ROWS = [(5, "ChatGPT", 100, 10), (10, "GPT-4", 200, 0), (20, "ChatGPT", 5000, 2000), (30, "ChatGPT", 0, 5),
        (40, "GPT-4", 300, 30), (60, "ChatGPT", 400, 40)]
```
`ROWS` holds the edge cases: a failed request (0 response tokens), an over-long one, a 0-token prompt,
two models, and a row outside the window.

### Lines 14–27: Window, filters and clamping
```python
def test_window_filters_and_clamps(burstgpt):
    reqs = load_trace(burstgpt(ROWS, window_start_s=10, window_duration_s=40,
                               max_input_tokens=2048, max_output_tokens=512))
    # t=10 failed (0 response tokens) is skipped; t=60 is outside [10, 50).
    assert [r.trace_t for r in reqs] == [20, 30, 40]
    assert [r.t for r in reqs] == [10, 20, 30]                          # relative to the window start
    assert (reqs[0].input_tokens, reqs[0].output_tokens) == (2048, 512)  # clamped
    assert reqs[1].input_tokens == 1                                    # 0 prompt tokens -> at least 1


def test_model_filter_and_time_compression(burstgpt):
    reqs = load_trace(burstgpt(ROWS, window_start_s=0, window_duration_s=100, time_compression=2,
                               models="[GPT-4]", skip_failed="false"))
    assert [r.trace_t for r in reqs] == [10, 40] and [r.t for r in reqs] == [5, 20]   # half the time
```
- The window is `[10, 50)`: the failed row is skipped, t=60 is outside, and times become relative to
  the window start. Long requests are clamped; a 0-token prompt becomes 1 token.
- A model filter keeps only GPT-4 rows; `time_compression=2` halves all times.

### Lines 30–47: Rate scaling and sub-second spread
```python
def test_rate_scale_thins_and_copies_reproducibly(burstgpt):
    many = [(t, "ChatGPT", 100, 10) for t in range(1000)]
    window = {"window_start_s": 0, "window_duration_s": 1000}
    half = load_trace(burstgpt(many, rate_scale=0.5, **window))
    assert 430 < len(half) < 570                                         # ~50% kept
    assert half == load_trace(burstgpt(many, rate_scale=0.5, **window))  # same seed, same result
    double = load_trace(burstgpt(many, rate_scale=2, duplicate_jitter_s=1.0, **window))
    assert len(double) == 2000 and sum(r.copy for r in double) == 1000
    assert all(0 <= r.t - r.trace_t <= 1.0 for r in double if r.copy)    # copies shifted by at most the jitter
    assert [r.t for r in double] == sorted(r.t for r in double)


def test_requests_sharing_a_second_are_spread_within_it(burstgpt):
    rows = [(10, "ChatGPT", 100, 10)] * 4 + [(11, "ChatGPT", 100, 10)]   # 4 requests stamped the same second
    reqs = load_trace(burstgpt(rows, window_start_s=10, window_duration_s=5, spread_within_second="true"))
    first_second = [r.t for r in reqs if r.trace_t == 10]
    assert len(set(first_second)) == 4 and all(0 <= t < 1 for t in first_second)   # distinct, inside [10, 11)
    assert all(1 <= r.t < 2 for r in reqs if r.trace_t == 11)
```
- `rate_scale=0.5` keeps about half (430–570 of 1000) and the same seed gives the same result.
  `rate_scale=2` makes exactly one copy per request, shifted by at most the jitter, and the output stays
  sorted by time.
- Four requests stamped the same second must get four distinct times inside that second. BurstGPT
  timestamps are whole seconds, and sending them in sync inflated queueing (NOTES.md, 2026-10-11).

### Lines 50–67: Missing file and description
```python
def test_missing_trace_file_is_a_user_error(tmp_path, monkeypatch):
    monkeypatch.setattr(trace, "REPO_ROOT", tmp_path)
    with pytest.raises(PasError):
        load_trace(load_config(sets=["trace.path=nope.csv"]))


def test_describe_window(burstgpt):
    cfg = burstgpt([(t, "ChatGPT", 100, 10) for t in range(0, 100, 2)], window_start_s=0, window_duration_s=100)
    d = describe(cfg, load_trace(cfg))
    assert d["requests"] == 50 and d["mean_rate_per_s"] == pytest.approx(0.5)
    assert d["interarrival_cv"] == pytest.approx(0.0)              # perfectly regular arrivals
    assert d["peak_rate_per_s_10s"] == pytest.approx(0.5)


def test_describe_handles_copies_past_the_window_end(burstgpt):
    cfg = burstgpt([(99, "ChatGPT", 100, 10)], window_start_s=0, window_duration_s=100,
                   rate_scale=3, duplicate_jitter_s=30)   # copies may land up to 30 s after the end
    assert describe(cfg, load_trace(cfg))["requests"] == 3
```
- A missing trace file is a `PasError` that tells the user what to run, not a raw traceback.
- `describe` on perfectly regular arrivals: rate 0.5/s, peak 0.5/s, inter-arrival CV 0.
- Copies jittered past the window's end must not crash `describe` (its 10-second buckets are sized by the
  last arrival); this was an edge case found in the 2026-10-09 review.

### Lines 70–80: The array loader agrees with `load_trace`

```python
def test_workload_arrays_match_load_trace_when_nothing_is_random(burstgpt):
    from pas.trace import load_workload

    cfg = burstgpt(ROWS, window_start_s=10, window_duration_s=40, max_input_tokens=2048, max_output_tokens=512,
                   time_compression=2, rate_scale=2, duplicate_jitter_s=0)
    reqs, w = load_trace(cfg), load_workload(cfg)
    assert w.t.tolist() == [r.t for r in reqs] and w.duration_s == 20
    assert w.input_tokens.tolist() == [r.input_tokens for r in reqs]
    assert w.output_tokens.tolist() == [r.output_tokens for r in reqs]
    whole_day = load_workload(cfg, 0, 100)               # an explicit window overrides the configured one
    assert len(whole_day) == 2 * 5 and whole_day.duration_s == 50
```

- `load_workload` (arrays, for the simulator and the forecaster) repeats the transformations of
  `load_trace`. Two copies of the same logic can drift apart, so this test runs both on the same file
  and requires identical times, prompt lengths and output lengths.
- The config is chosen so that nothing is random: no sub-second spread (the fixture's default), a
  whole-number `rate_scale=2` (every request exactly twice) and `duplicate_jitter_s=0`. The two loaders
  use different random generators, so with randomness they would agree only on average, and an exact
  comparison would be impossible. Window, filters, clamping, compression and duplication are all
  exercised.
- `duration_s == 20`: the 40 s window divided by `time_compression=2`.
- The last two lines check the explicit window that the forecaster uses to load whole days:
  `load_workload(cfg, 0, 100)` ignores the configured window. Five of the six rows survive (one has zero
  response tokens and is skipped as failed), each twice: 10 requests over 100 / 2 = 50 s.
- The first run also writes the `.npz` cache next to the CSV and the second reads it back, so the cache
  path is exercised too.

## `tests/test_replay.py`

**What it's for.** Tests `pas.replay`: the summary of one replay (attainment, placement, cost, timeouts),
the cost of an autoscaled replay with and without a tail, and two pre-flight checks. Cost
(replica-seconds) is the measure policies are compared by, so both ways of computing it are tested:
fixed count × time, and the area under a changing pod count. Nothing here needs a cluster: the functions
under test take plain records and snapshots, and the two `replay` calls are refused before the cluster
is touched.

### Lines 1–9: Imports

```python
"""Trace replay (pas.replay): summaries, cost with a fixed count and with an autoscaler, pre-flight checks."""

import pytest

from pas.config import load_config
from pas.replay import held_replica_seconds, replay, replay_summary
from pas.util import PasError

MAX_LAG = 0.1
```

Imports and the lag limit, as in `test_loadgen.py`.

### Lines 12–36: Summary and cost
```python
def test_replay_summary(record):
    s = replay_summary([record(pod="a", sent=0), record(pod="b", sent=1, slo_ok=False),
                        record(ok=False, sent=2), record(pod="a", sent=3)], replicas=2, max_lag_s=MAX_LAG)
    assert s["slo_attainment"] == 0.5 and s["requests_per_pod"] == {"a": 2, "b": 1}
    assert s["makespan_s"] == pytest.approx(4.0) and s["replica_seconds"] == pytest.approx(8.0)
    assert s["goodput_req_per_s"] == pytest.approx(0.5)


def test_cost_includes_a_trailing_timeout(record):
    s = replay_summary([record(sent=0.0), record(ok=False, sent=1.0, e2e=300.0)], replicas=1, max_lag_s=MAX_LAG)
    assert s["makespan_s"] == pytest.approx(301.0) and s["replica_seconds"] == pytest.approx(301.0)


def test_timeouts_stay_in_the_ttft_tail(record):
    s = replay_summary([record(sent=0.0), record(ok=False, e2e=300.0, error="ReadTimeout: ")],
                       replicas=1, max_lag_s=MAX_LAG)
    assert s["timeouts"] == 1
    assert s["ttft_s"]["n"] == 1 and s["ttft_s"]["max"] == pytest.approx(0.1)        # successes only
    assert s["ttft_incl_failures_s"]["n"] == 2 and s["ttft_incl_failures_s"]["max"] == 300.0


def test_summary_of_an_all_failed_replay_has_every_field(record):
    ok = replay_summary([record()], replicas=1, max_lag_s=MAX_LAG)
    failed = replay_summary([record(ok=False)], replicas=1, max_lag_s=MAX_LAG)
    assert set(ok) == set(failed) and failed["slo_attainment"] == 0.0
```
- Attainment counts *all* requests (a failed one is a violation): 2 of 4 → 0.5. `requests_per_pod`
  counts successes per pod. Cost = 2 replicas × 4 s makespan.
- A request given up after 300 s keeps the replicas busy: makespan runs to the last end of *any*
  request (301 s). Stopping at the last success was a bug found in the 2026-10-09 review.
- Timeouts are counted, and `ttft_incl_failures_s` keeps them in the tail (max 300 s) while `ttft_s`
  covers successes only.
- An all-failed replay still has every field.

### Lines 39–66: Cost of an autoscaled replay

```python
def snaps(*counts, start=10.0):
    """One snapshot per second from `start`, with that many pods each."""
    return [{"mono": start + i, "pods": {f"p{k}": {} for k in range(n)}} for i, n in enumerate(counts)]


def test_held_replica_seconds_is_the_area_under_the_pod_count():
    s = snaps(1, 1, 3, 3, 2)                               # at t = 10, 11, 12, 13, 14
    assert held_replica_seconds(s, 10.0, 15.0) == pytest.approx(10.0)
    assert held_replica_seconds(s, 11.5, 13.5) == pytest.approx(0.5 + 3 + 1.5)   # clipped at both ends
    assert held_replica_seconds(s, 14.0, 20.0) == pytest.approx(12.0)            # the last count holds to the end


def test_an_autoscaled_replay_costs_its_pod_seconds(record):
    s = replay_summary([record(sent=10.0, e2e=4.0)], None, MAX_LAG, snaps(1, 1, 3, 3, 2))
    assert s["replica_seconds"] == pytest.approx(8.0) and s["mean_replicas"] == pytest.approx(2.0)
    assert s["replicas"] is None
    # With a tail, the replicas still held after the last request are counted too (the last count holds).
    tail = replay_summary([record(sent=10.0, e2e=4.0)], None, MAX_LAG, snaps(1, 1, 3, 3, 2), tail_s=3.0)
    assert tail["replica_seconds"] == pytest.approx(8.0 + 2 + 2 * 2) and tail["cost_window_s"] == pytest.approx(7.0)


def test_oracle_is_refused_on_the_cluster(monkeypatch):
    cfg = load_config(sets=["autoscaler.policy=oracle", "experiment.require_ac_power=false"])
    monkeypatch.setattr("pas.replay.load_trace", lambda cfg: [object()])     # no trace file or profile needed
    monkeypatch.setattr("pas.replay.SloModel.from_profile", lambda cfg: None)
    monkeypatch.setattr("pas.replay.check_kv_capacity", lambda cfg: None)
    with pytest.raises(PasError, match="only in the simulator"):
        replay(cfg, "cluster")
```

- `snaps` builds fake cluster snapshots in the shape the `Poller` produces: one per second, each with a
  time (`mono`) and a dict of pods. Only the number of pods matters for cost, so the pods are empty dicts.
- The pod counts 1, 1, 3, 3, 2 at t = 10..14 describe a scale-up and a partial scale-down. Each count
  holds until the next snapshot:
  - over [10, 15] the area is 1 + 1 + 3 + 3 + 2 = 10 replica-seconds;
  - over [11.5, 13.5] only parts of the first and last interval count: 0.5 × 1 + 1 × 3 + 0.5 × 3;
  - over [14, 20] the last count (2) holds to the end: 2 × 6 = 12.
- `replay_summary` with `replicas=None` takes its cost from the snapshots, over the replay's own span.
  One request sent at t = 10 that takes 4 s gives the span [10, 14]: 1 + 1 + 3 + 3 = 8 replica-seconds,
  a mean of 2 replicas. `replicas` stays `None` in the summary, marking the run as autoscaled.
- The same replay with `tail_s=3.0` is charged over [10, 17]: the 8 replica-seconds of the span, plus
  what was still held in the 3 s after the last request ended. The snapshot at t = 14 (2 pods) holds
  for its own second (2) and, being the last one, for the 2 s after it (2 × 2), so the tail adds 6.
  `cost_window_s` is 4 + 3 = 7. This is the behaviour the tail exists for: replicas an autoscaler keeps
  after the traffic are part of the cost.
- `test_oracle_is_refused_on_the_cluster`: `oracle` needs the true future, which only the simulator
  has, so `replay` must raise a `PasError` saying so before it deploys anything. The refusal comes
  after `replay` has loaded the trace window, built the SLO from the capacity profile and checked the
  KV-cache size. Like the KV-cache test below, this test replaces those three steps with stand-ins
  (`monkeypatch`), so it needs neither the trace file nor a profile and fails only if the oracle check
  itself is wrong.
- The rest of an autoscaled `replay` needs a real cluster and has no unit test (the controller it
  starts is tested in `tests/test_controller.py`, page 13).

### Lines 69–74: The KV-cache check

```python
def test_replay_refuses_a_kv_cache_too_small_for_the_trace(monkeypatch):
    cfg = load_config(sets=["backend.params.ctx_size=4096", "experiment.require_ac_power=false"])
    monkeypatch.setattr("pas.replay.load_trace", lambda cfg: [object()])
    monkeypatch.setattr("pas.replay.SloModel.from_profile", lambda cfg: None)
    with pytest.raises(PasError, match="KV cache too small"):
        replay(cfg, "local")
```

- With `ctx_size=4096` the trace's worst case (slots × (2048 + 512) tokens) doesn't fit, and `replay`
  must refuse before sending anything (NOTES.md, 2026-10-11). The trace and the SLO are faked, so the
  check is reached without a trace file or a profile.

## `tests/test_analysis.py`

**What it's for.** Tests `pas.analysis`, which compares finished replays. It builds synthetic results
folders and checks that rows are recomputed from the per-request records, judged against each run's
saved SLO, and corrected for machine speed.

### Lines 1–26: Imports, the SLO and a fake run folder
```python
"""Comparing finished replays (pas.analysis), on synthetic results folders."""

import json

import pytest
import yaml

from pas import analysis
from pas.config import load_config
from pas.slo import SloModel
from pas.util import PasError

# Scaled SLO with an idle TTFT of 0.2 s for every prompt length: TTFT limit 5 x 0.2 = 1.0 s.
SLO = SloModel(load_config(sets=["slo.mode=scaled", "slo.ttft_scale=5"]), [(100, 0.2)])


def _write_run(tmp_path, name, replicas, records, ratio=None):
    d = tmp_path / name
    d.mkdir()
    (d / "config.yaml").write_text(yaml.safe_dump({"autoscaler": {"params": {"static": {"replicas": replicas}}}}))
    (d / "summary.json").write_text(json.dumps({"replicas": replicas}))   # old-style: fields missing on purpose
    (d / "slo.json").write_text(json.dumps(SLO.describe()))
    if ratio:
        (d / "session_check.json").write_text(json.dumps({"ratio": ratio}))
    (d / "requests.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    return d
```
- `SLO`: idle TTFT 0.2 s at every length, so the TTFT limit is 1.0 s.
- `_write_run` writes the files a replay leaves behind. `summary.json` deliberately holds only
  `replicas`, like a summary from older code, to prove analysis doesn't rely on it.

### Lines 29–53: Rows and groups
```python
def test_rows_are_recomputed_from_the_records(tmp_path, record):
    recs = [record(ttft=0.5, pod="a"), record(ttft=0.9, pod="b"), record(ttft=1.5, pod="a"),
            record(ok=False, e2e=300.0, error="ReadTimeout: ")]
    row = analysis.run_row(analysis.load_run(_write_run(tmp_path, "r1", 2, recs, ratio=1.25)), max_lag_s=0.1)
    assert row["timeouts"] == 1                          # recomputed, although summary.json lacks it
    assert row["slo_attainment"] == pytest.approx(0.5)   # 0.5 s and 0.9 s pass; 1.5 s and the timeout fail
    # Machine at 125% -> limit 1.0 / 1.25 = 0.8 s: only the 0.5 s request still passes.
    assert row["slo_attainment_machine_adjusted"] == pytest.approx(0.25)
    assert row["ttft_p99_s"] > 290                       # the timeout is in the tail, not hidden
    assert row["pod_imbalance"] == pytest.approx(4 / 3)  # pod a served 2 of 3: 1.33x an even share (1.5)
    row2 = analysis.run_row(analysis.load_run(_write_run(tmp_path, "r2", 2, [record(ttft=0.5)] * 4)), max_lag_s=0.1)
    g = analysis.by_setting([row, row2])
    assert len(g) == 1 and g[0]["runs"] == 2 and g[0]["slo_attainment_spread"] == pytest.approx(0.5)
    assert g[0]["machine_ratio_mean"] == pytest.approx(1.25)   # the run without a session check is skipped


def test_a_pod_that_served_nothing_counts_as_imbalance(tmp_path, record):
    recs = [record(pod="a")] * 4                        # 2 replicas, but only pod a ever answered
    row = analysis.run_row(analysis.load_run(_write_run(tmp_path, "r", 2, recs)), max_lag_s=0.1)
    assert row["pod_imbalance"] == pytest.approx(2.0)  # busiest pod got twice an even share


def test_a_run_where_every_request_failed(tmp_path, record):
    row = analysis.run_row(analysis.load_run(_write_run(tmp_path, "r", 1, [record(ok=False)] * 3)), max_lag_s=0.1)
    assert row["slo_attainment"] == 0.0 and row["tpot_p95_s"] is None
```
- `timeouts` is recomputed although `summary.json` lacks it.
- Attainment: 0.5 s and 0.9 s pass, 1.5 s and the timeout fail → 0.5. With the machine at 125% speed
  the limit shrinks to 0.8 s, so only one request passes → 0.25.
- The timeout appears in the p99 TTFT (> 290 s) instead of being hidden; pod imbalance is 2 / 1.5 = 1.33 (pod a served 2 of 3 requests on 2 replicas).
- `by_setting` groups both runs (same replica count): spread 0.5, and the run without a session check
  is left out of the machine-ratio mean instead of counting as 0.
- A pod that served nothing still counts as imbalance: with 2 replicas and every request on pod a,
  the busiest pod got twice an even share.
- An all-failed run gives attainment 0 and no TPOT, without crashing.

### Lines 56–67: Rejecting non-replays and the full report
```python
def test_a_non_replay_folder_is_rejected(tmp_path):
    with pytest.raises(PasError):
        analysis.load_run(tmp_path)


def test_analyze_writes_charts_and_table(tmp_path, results_root, record):
    runs = [_write_run(tmp_path, f"r{n}", n, [record(ttft=0.1 * n, sent=float(i)) for i in range(5)])
            for n in (1, 2)]
    out = analysis.analyze(load_config(), runs)
    for f in ("runs.json", "by_replicas.json", "README.md", "slo_attainment.png", "cost_vs_slo.png", "ttft_cdf.png"):
        assert (out / f).exists(), f
    assert "| r1 | 1 |" in (out / "README.md").read_text()
```
- A folder without `requests.jsonl` is a `PasError`.
- `analyze` end to end: all JSON files, the README table and the three charts are written (the
  `results_root` fixture keeps the output in `tmp_path`).
