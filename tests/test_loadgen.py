"""Load generation (pas.loadgen) and exact-length prompts (pas.prompts), with fake requests."""

import asyncio
import random

import pytest

from pas import loadgen
from pas.client import RequestResult
from pas.loadgen import compact_step, poisson_arrivals, step_line, step_summary, ttft_or_giveup
from pas.util import PasError

MAX_LAG = 0.1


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
