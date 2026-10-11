"""Stage 4 tests: SLO model, capacity re-judging, trace loading, replay summaries. No cluster needed."""

import math

import pydantic
import pytest

from pas.config import load_config
from pas.slo import SloModel, fit_line


def test_fit_line():
    a, b = fit_line([(0, 1.0), (10, 3.0), (20, 5.0)])
    assert a == pytest.approx(1.0) and b == pytest.approx(0.2)
    assert fit_line([(5, 2.0)]) == (2.0, 0.0)          # one point: flat line
    with pytest.raises(ValueError):
        fit_line([])


def test_scaled_slo_limits_grow_with_prompt_length():
    cfg = load_config(sets=["slo.mode=scaled", "slo.ttft_scale=5", "slo.tpot_ms=100"])
    slo = SloModel(cfg, [(100, 0.5), (1100, 4.5)])     # idle TTFT = 0.1 + 0.004 * tokens
    assert slo.ttft_limit_s(100) == pytest.approx(2.5)
    assert slo.ttft_limit_s(1100) == pytest.approx(22.5)
    assert slo.judge(100, 2.4, 0.05) == {"ttft_ok": True, "tpot_ok": True, "slo_ok": True}
    assert slo.judge(100, 2.6, 0.05)["slo_ok"] is False
    assert slo.judge(100, 1.0, 0.2)["tpot_ok"] is False
    assert slo.judge(100, None, None) == {"ttft_ok": False, "tpot_ok": False, "slo_ok": False}   # failed request
    # Broke mid-stream: a fast first token, but the request never completed.
    assert slo.judge(100, 0.5, 0.01, completed=False)["slo_ok"] is False
    assert slo.judge(100, 1.0, None)["tpot_ok"] is True       # 1-token output: TPOT not judged


def test_fixed_slo_ignores_prompt_length():
    slo = SloModel(load_config(sets=["slo.mode=fixed", "slo.ttft_ms=2000"]))
    assert slo.ttft_limit_s(10) == slo.ttft_limit_s(10_000) == 2.0


def test_scaled_slo_without_measurements_fails_loudly():
    from pas.util import PasError

    with pytest.raises(PasError):
        SloModel(load_config(sets=["slo.mode=scaled"]), [])


def test_judge_capacity_recomputes_usable_rate():
    from pas.profiling.capacity import judge_capacity

    mix = {"input_tokens": 128, "max_req_per_s": 1.0, "closed_loop": [{"concurrency": 1, "ttft_p50_s": 0.5}],
           "open_loop": [
               {"rate_per_s": 0.2, "errors": 0, "ttft_p95_s": 1.0, "tpot_p95_s": 0.03},
               {"rate_per_s": 0.3, "errors": 0, "ttft_p95_s": 3.0, "tpot_p95_s": 0.03},   # > 5 x 0.5
               {"rate_per_s": 0.4, "errors": 0, "ttft_p95_s": 2.0, "tpot_p95_s": 0.03},   # lucky pass
           ]}
    out = judge_capacity(load_config(sets=["slo.mode=scaled", "slo.ttft_scale=5"]), {"m": mix})["m"]
    assert [e["meets_slo"] for e in out["open_loop"]] == [True, False, True]
    assert out["max_rate_meeting_slo"] == 0.2            # a pass above a fail doesn't count
    assert out["ttft_limit_s"] == pytest.approx(2.5)
    assert math.isclose(out["open_loop"][0]["rate_per_s"], 0.2)


def test_usable_rate_never_exceeds_the_closed_loop_maximum():
    from pas.profiling.capacity import judge_capacity

    ok = {"errors": 0, "ttft_p95_s": 0.1, "tpot_p95_s": 0.01}
    mix = {"input_tokens": 512, "max_req_per_s": 0.25, "closed_loop": [{"concurrency": 1, "ttft_p50_s": 2.0}],
           "open_loop": [{"rate_per_s": 0.2, **ok}, {"rate_per_s": 0.3, **ok}]}   # 0.3 "passes" above max
    out = judge_capacity(load_config(sets=["slo.mode=scaled"]), {"m": mix})["m"]
    assert out["max_rate_meeting_slo"] == 0.25


# ---------------------------------------------------------------- trace loading

def _trace_cfg(tmp_path, monkeypatch, rows, **sets):
    """A config pointing at a small synthetic BurstGPT-format CSV in tmp_path."""
    from pas import trace

    path = tmp_path / "t.csv"
    path.write_text("Timestamp,Model,Request tokens,Response tokens,Total tokens,Log Type\n"
                    + "".join(f"{t},{m},{i},{o},{i + o},API log\n" for t, m, i, o in rows))
    monkeypatch.setattr(trace, "REPO_ROOT", tmp_path)
    sets.setdefault("spread_within_second", "false")   # exact times, unless a test asks for the spread
    return load_config(sets=["trace.path=t.csv", *[f"trace.{k}={v}" for k, v in sets.items()]])


ROWS = [(5, "ChatGPT", 100, 10), (10, "GPT-4", 200, 0), (20, "ChatGPT", 5000, 2000), (30, "ChatGPT", 0, 5),
        (40, "GPT-4", 300, 30), (60, "ChatGPT", 400, 40)]


def test_window_filters_and_clamps(tmp_path, monkeypatch):
    from pas.trace import load_trace

    cfg = _trace_cfg(tmp_path, monkeypatch, ROWS, window_start_s=10, window_duration_s=40,
                     max_input_tokens=2048, max_output_tokens=512)
    reqs = load_trace(cfg)
    # t=10 failed (0 response tokens) is skipped; t=60 is outside [10, 50).
    assert [r.trace_t for r in reqs] == [20, 30, 40]
    assert [r.t for r in reqs] == [10, 20, 30]                       # relative to the window start
    assert (reqs[0].input_tokens, reqs[0].output_tokens) == (2048, 512)  # clamped
    assert reqs[1].input_tokens == 1                                 # 0 prompt tokens -> at least 1


def test_model_filter_and_compression(tmp_path, monkeypatch):
    from pas.trace import load_trace

    cfg = _trace_cfg(tmp_path, monkeypatch, ROWS, window_start_s=0, window_duration_s=100,
                     time_compression=2, models="[GPT-4]", skip_failed="false")
    reqs = load_trace(cfg)
    assert [r.trace_t for r in reqs] == [10, 40] and [r.t for r in reqs] == [5, 20]   # half the time


def test_rate_scale_thins_and_copies_reproducibly(tmp_path, monkeypatch):
    from pas.trace import load_trace

    many = [(t, "ChatGPT", 100, 10) for t in range(1000)]
    half = load_trace(_trace_cfg(tmp_path, monkeypatch, many, window_start_s=0, window_duration_s=1000, rate_scale=0.5))
    assert 430 < len(half) < 570                                    # ~50% kept
    assert half == load_trace(_trace_cfg(tmp_path, monkeypatch, many, window_start_s=0,
                                         window_duration_s=1000, rate_scale=0.5))   # same seed, same result
    double = load_trace(_trace_cfg(tmp_path, monkeypatch, many, window_start_s=0, window_duration_s=1000,
                                   rate_scale=2, duplicate_jitter_s=1.0))
    assert len(double) == 2000 and sum(r.copy for r in double) == 1000
    copies = [r for r in double if r.copy]
    assert all(0 <= r.t - (r.trace_t - 0) <= 1.0 for r in copies)  # copies shifted by at most the jitter
    assert [r.t for r in double] == sorted(r.t for r in double)


def test_missing_trace_file_is_a_user_error(tmp_path, monkeypatch):
    from pas import trace
    from pas.util import PasError

    monkeypatch.setattr(trace, "REPO_ROOT", tmp_path)
    with pytest.raises(PasError):
        trace.load_trace(load_config(sets=["trace.path=nope.csv"]))


def test_describe_window(tmp_path, monkeypatch):
    from pas.trace import describe, load_trace

    cfg = _trace_cfg(tmp_path, monkeypatch, [(t, "ChatGPT", 100, 10) for t in range(0, 100, 2)],
                     window_start_s=0, window_duration_s=100)
    d = describe(cfg, load_trace(cfg))
    assert d["requests"] == 50 and d["mean_rate_per_s"] == pytest.approx(0.5)
    assert d["interarrival_cv"] == pytest.approx(0.0)              # perfectly regular arrivals
    assert d["peak_rate_per_s_10s"] == pytest.approx(0.5)


# ---------------------------------------------------------------- replay

def _rec(ok=True, slo_ok=True, pod="p1", sent=0.0, e2e=1.0):
    return {"ok": ok, "slo_ok": slo_ok, "ttft_ok": slo_ok, "tpot_ok": True, "served_by": pod if ok else None,
            "sent_at": sent, "sent_mono": sent, "e2e_s": e2e, "completion_tokens": 10, "prompt_tokens": 5,
            "ttft_s": 0.1 if ok else None, "tpot_s": 0.01 if ok else None, "lag_s": 0.0}


def test_replay_summary():
    from pas.replay import replay_summary

    s = replay_summary([_rec(pod="a", sent=0), _rec(pod="b", sent=1, slo_ok=False), _rec(ok=False, slo_ok=False, sent=2),
                        _rec(pod="a", sent=3)], replicas=2)
    assert s["slo_attainment"] == 0.5 and s["requests_per_pod"] == {"a": 2, "b": 1}
    assert s["makespan_s"] == pytest.approx(4.0) and s["replica_seconds"] == pytest.approx(8.0)
    assert s["goodput_req_per_s"] == pytest.approx(0.5)


def test_replay_cost_includes_a_trailing_timeout():
    from pas.replay import replay_summary

    late_failure = {**_rec(ok=False, slo_ok=False, sent=1.0), "e2e_s": 300.0}   # timed out at t = 301
    s = replay_summary([_rec(sent=0.0), late_failure], replicas=1)
    assert s["makespan_s"] == pytest.approx(301.0) and s["replica_seconds"] == pytest.approx(301.0)


def test_static_policy_params():
    from pas.replay import replicas_for
    from pas.util import PasError

    assert replicas_for(load_config(sets=["autoscaler.params.replicas=3"])) == 3
    with pytest.raises(PasError):                      # autoscalers arrive in Stage 5
        replicas_for(load_config(sets=["autoscaler.policy=keda"]))
    with pytest.raises(pydantic.ValidationError):      # typo in the params
        replicas_for(load_config(sets=["autoscaler.params.replica=3"]))


# ---------------------------------------------------------------- pod identity

def test_llamacpp_reports_the_serving_pod():
    from pas.backends import get_backend

    b = get_backend(load_config())
    chunk = b.parse_sse_line('data: {"model":"llm-server-abc","choices":[{"text":"x","finish_reason":null}]}')
    assert b.served_by(chunk) == "llm-server-abc"
    args = b.container_spec().args
    assert args[args.index("-a") + 1] == f"{load_config().model.name},$(POD_NAME)"   # pod name is the LAST alias


def test_pod_name_reaches_the_container():
    from pas.deploy.manifests import llm_manifests

    dep = next(o for o in llm_manifests(load_config()) if o["kind"] == "Deployment")
    env = dep["spec"]["template"]["spec"]["containers"][0]["env"]
    assert {"name": "POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}} in env


def test_local_serve_substitutes_the_pod_name(monkeypatch):
    from pas import cli

    seen = []
    monkeypatch.setattr(cli, "run", lambda cmd, **k: seen.append(cmd))
    monkeypatch.setattr(cli, "wait_until", lambda *a, **k: True)
    cli.main(["serve"])
    docker_run = next(c for c in seen if c[:2] == ["docker", "run"])
    assert f"{load_config().model.name},{cli.CONTAINER}" in docker_run and not any("$(" in a for a in docker_run)


def test_describe_handles_copies_past_the_window_end(tmp_path, monkeypatch):
    from pas.trace import describe, load_trace

    cfg = _trace_cfg(tmp_path, monkeypatch, [(99, "ChatGPT", 100, 10)], window_start_s=0, window_duration_s=100,
                     rate_scale=3, duplicate_jitter_s=30)   # copies may land up to 30 s after the end
    d = describe(cfg, load_trace(cfg))
    assert d["requests"] == 3


def test_idle_ttft_is_scaled_mode_only():
    from pas.util import PasError

    with pytest.raises(PasError):
        SloModel(load_config(sets=["slo.mode=fixed"])).idle_ttft_s(100)


def test_requests_sharing_a_second_are_spread_within_it(tmp_path, monkeypatch):
    from pas.trace import load_trace

    rows = [(10, "ChatGPT", 100, 10)] * 4 + [(11, "ChatGPT", 100, 10)]   # 4 requests stamped the same second
    reqs = load_trace(_trace_cfg(tmp_path, monkeypatch, rows, window_start_s=10, window_duration_s=5,
                                 spread_within_second="true"))
    first_second = [r.t for r in reqs if r.trace_t == 10]
    assert len(set(first_second)) == 4 and all(0 <= t < 1 for t in first_second)   # distinct, inside [10, 11)
    assert all(1 <= r.t < 2 for r in reqs if r.trace_t == 11)


def test_open_loop_saves_each_record_as_it_ends_and_survives_errors(monkeypatch):
    import asyncio

    from pas import loadgen
    from pas.client import RequestResult

    async def fake(client, url, backend, prompt, max_tokens):
        if prompt == "boom":
            raise RuntimeError("unexpected")          # not an HTTP error: used to end the whole replay
        await asyncio.sleep(0.01 if prompt == "fast" else 0.05)
        return RequestResult(ok=True, ttft_s=0.001, e2e_s=0.01, prompt_tokens=1, completion_tokens=2)

    monkeypatch.setattr(loadgen, "stream_completion", fake)
    seen = []
    plan = [loadgen.Planned(0.0, "slow", 2), loadgen.Planned(0.0, "fast", 2), loadgen.Planned(0.0, "boom", 2)]
    recs = asyncio.run(loadgen.open_loop("u", None, plan, on_record=lambda r: seen.append(r)))
    assert len(recs) == 3 and len(seen) == 3
    assert [r["ok"] for r in seen] == [False, True, True]   # saved in the order they ended: boom, fast, slow
    assert "RuntimeError" in seen[0]["error"]


def test_replay_refuses_a_kv_cache_too_small_for_the_trace(monkeypatch):
    from pas.replay import replay
    from pas.util import PasError

    cfg = load_config(sets=["backend.params.ctx_size=4096", "experiment.require_ac_power=false"])
    monkeypatch.setattr("pas.replay.load_trace", lambda cfg: [object()])
    monkeypatch.setattr("pas.replay.SloModel.from_profile", lambda cfg: None)
    with pytest.raises(PasError, match="KV cache too small"):
        replay(cfg, "local")


def test_replay_summary_counts_timeouts_in_the_ttft_tail():
    from pas.replay import replay_summary

    timeout = {**_rec(ok=False, slo_ok=False, sent=0.0), "e2e_s": 300.0, "error": "ReadTimeout: "}
    s = replay_summary([_rec(sent=0.0), timeout], replicas=1)
    assert s["timeouts"] == 1
    assert s["ttft_s"]["n"] == 1 and s["ttft_s"]["max"] == pytest.approx(0.1)        # successes only
    assert s["ttft_incl_failures_s"]["n"] == 2 and s["ttft_incl_failures_s"]["max"] == 300.0


def test_wait_idle_treats_missing_data_as_busy(monkeypatch):
    from pas.deploy import cluster

    values = iter([None, None, 0, 0, 0, 0, 0, 0, 0, 0])   # no data at first, then idle
    monkeypatch.setattr(cluster.Prometheus, "query_scalar", lambda self, q: next(values))
    monkeypatch.setattr(cluster.time, "monotonic", iter(range(100)).__next__)
    monkeypatch.setattr("pas.util.time.sleep", lambda s: None)
    cfg = load_config(sets=["cluster.scrape_interval_s=2"])
    assert cluster.wait_idle(cfg, timeout_s=1000)
    always_missing = load_config()
    monkeypatch.setattr(cluster.Prometheus, "query_scalar", lambda self, q: None)
    monkeypatch.setattr("pas.util.time.monotonic", iter(range(0, 10_000, 100)).__next__)
    assert not cluster.wait_idle(always_missing, timeout_s=500)   # never idle without data
