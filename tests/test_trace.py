"""Trace loading and description (pas.trace), on small synthetic BurstGPT-format files."""

import pytest

from pas import trace
from pas.config import load_config
from pas.trace import describe, load_trace
from pas.util import PasError

ROWS = [(5, "ChatGPT", 100, 10), (10, "GPT-4", 200, 0), (20, "ChatGPT", 5000, 2000), (30, "ChatGPT", 0, 5),
        (40, "GPT-4", 300, 30), (60, "ChatGPT", 400, 40)]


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


def test_workload_arrays_match_load_trace_when_nothing_is_random(burstgpt, monkeypatch):
    from pas.trace import load_workload

    cfg = burstgpt(ROWS, window_start_s=10, window_duration_s=40, max_input_tokens=2048, max_output_tokens=512,
                   time_compression=2, rate_scale=2, duplicate_jitter_s=0)
    reqs, w = load_trace(cfg), load_workload(cfg)
    assert w.t.tolist() == [r.t for r in reqs] and w.duration_s == 20
    assert w.input_tokens.tolist() == [r.input_tokens for r in reqs]
    assert w.output_tokens.tolist() == [r.output_tokens for r in reqs]
    whole_day = load_workload(cfg, 0, 100)               # an explicit window overrides the configured one
    assert len(whole_day) == 2 * 5 and whole_day.duration_s == 50
