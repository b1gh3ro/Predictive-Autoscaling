"""Stage 3 tests: statistics, load-generation helpers, results folders, profile file,
startup-phase arithmetic and log parsing, emulated startup delay. No cluster needed."""

import json
import random
import subprocess

import pytest

from pas.config import load_config, server_url
from pas.deploy.manifests import EMULATED_DELAY_CONTAINER, llm_manifests
from pas.loadgen import poisson_arrivals, step_summary
from pas.stats import percentile, summarize


def test_percentile_matches_linear_interpolation():
    v = [1.0, 2.0, 3.0, 4.0]
    assert percentile(v, 0) == 1.0 and percentile(v, 100) == 4.0
    assert percentile(v, 50) == 2.5            # halfway between 2 and 3
    assert percentile(v, 25) == pytest.approx(1.75)


def test_summarize_ignores_none_and_handles_empty():
    s = summarize([3.0, None, 1.0, 2.0])
    assert s["n"] == 3 and s["p50"] == 2.0 and s["min"] == 1.0 and s["max"] == 3.0
    assert s["std"] == pytest.approx(1.0)
    assert summarize([]) == {"n": 0}


def test_poisson_arrivals_rate_and_reproducibility():
    a = poisson_arrivals(10, seed=1, min_s=200, max_s=200)
    assert a == poisson_arrivals(10, seed=1, min_s=200, max_s=200)   # same seed, same schedule
    assert all(0 < x < 200 for x in a) and a == sorted(a)
    assert 1800 < len(a) < 2200                                            # ~ rate * duration
    gaps = [b - a_ for a_, b in zip(a, a[1:], strict=False)]
    assert sum(gaps) / len(gaps) == pytest.approx(0.1, rel=0.1)           # mean gap = 1 / rate


def _rec(sent, e2e, tokens=10, ok=True, ttft=0.1, tpot=0.01, wall_offset=1000.0, lag=None):
    return {"sent_at": sent + wall_offset, "sent_mono": sent, "e2e_s": e2e, "ok": ok, "completion_tokens": tokens,
            "prompt_tokens": 5, "ttft_s": ttft, "tpot_s": tpot, "lag_s": lag}


def test_step_summary_throughput_uses_wall_time():
    s = step_summary([_rec(0.0, 1.0), _rec(1.0, 1.0), _rec(0.5, 0.2, ok=False)])
    assert s["requests"] == 3 and s["ok"] == 2 and s["errors"] == 1
    assert s["wall_s"] == pytest.approx(2.0)          # first send at 0, last finish at 2
    assert s["output_tok_per_s"] == pytest.approx(10.0)
    assert step_summary([_rec(0, 1, ok=False)])["ok"] == 0


def test_step_summary_ignores_wall_clock_jumps():
    # The second request's wall time jumped back 0.8 s (WSL time sync); monotonic times are fine.
    s = step_summary([_rec(0.0, 1.0), _rec(1.0, 1.0, wall_offset=999.2)])
    assert s["wall_s"] == pytest.approx(2.0)


def test_step_summary_flags_a_lagging_load_generator():
    assert not step_summary([_rec(0, 1, lag=0.001), _rec(1, 1, lag=0.002)])["generator_lagging"]
    assert step_summary([_rec(0, 1, lag=0.5), _rec(1, 1, lag=0.6)])["generator_lagging"]


def test_slo_check_without_tpot():
    from pas.profiling.capacity import _meets_slo
    from pas.slo import SloModel

    slo = SloModel(load_config(sets=["slo.mode=fixed"]))
    entry = {"errors": 0, "ttft_p95_s": 0.1, "tpot_p95_s": float("nan")}   # 1-token outputs: no TPOT
    assert _meets_slo(slo, 128, entry)
    assert not _meets_slo(slo, 128, {**entry, "errors": 1})
    assert not _meets_slo(slo, 128, {"ok": 0, "errors": 5})                  # every request failed


def test_fmt_summary_never_uses_scientific_notation_for_large_numbers():
    from pas.stats import fmt_summary

    out = fmt_summary(summarize([2.5, 2.6, 2.7]), scale=1000, unit="ms")
    assert "e+" not in out and "2600ms" in out


def test_server_url_targets():
    cfg = load_config()
    assert server_url(cfg, "local") == f"http://localhost:{cfg.backend.local_host_port}"
    assert server_url(cfg, "cluster") == f"http://localhost:{cfg.cluster.llm_host_port}"


def test_emulated_delay_adds_init_container_only_when_set():
    def pod(cfg):
        return next(o for o in llm_manifests(cfg) if o["kind"] == "Deployment")["spec"]["template"]["spec"]

    assert pod(load_config())["initContainers"] == []
    init = pod(load_config(sets=["cluster.emulated_startup_delay_s=45"]))["initContainers"]
    assert len(init) == 1 and init[0]["name"] == EMULATED_DELAY_CONTAINER
    assert init[0]["command"] == ["sh", "-c", "sleep 45"]
    # It must hold the same resources as the server: the point is to emulate a replica that costs while loading.
    main = pod(load_config())["containers"][0]
    assert init[0]["resources"] == main["resources"]


def test_run_dir_never_overwrites(tmp_path, monkeypatch):
    from pas import results

    monkeypatch.setattr(results, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(results, "environment_snapshot", lambda cfg: {"stub": True})
    cfg = load_config(sets=["experiment.name=t"])
    a, b = results.RunDir(cfg, "x"), results.RunDir(cfg, "x")    # same second -> must not collide
    assert a.path != b.path and a.path.exists() and b.path.exists()
    assert (a.path / "config.yaml").exists()
    a.append_jsonl("r.jsonl", {"i": 1})
    a.append_jsonl("r.jsonl", {"i": 2})
    assert [json.loads(x)["i"] for x in (a.path / "r.jsonl").read_text().splitlines()] == [1, 2]


def test_require_ac_power(monkeypatch):
    from pas import results
    from pas.util import PasError

    monkeypatch.setattr(results, "power_source", lambda: "battery")
    with pytest.raises(PasError):
        results.require_ac_power(load_config())
    assert results.require_ac_power(load_config(sets=["experiment.require_ac_power=false"])) == "battery"


def test_update_profile_replaces_only_its_section(tmp_path, monkeypatch):
    from pas.profiling import store

    monkeypatch.setattr(store, "REPO_ROOT", tmp_path)
    cfg = load_config()
    src = tmp_path / "results" / "run1"
    src.mkdir(parents=True)
    store.update_profile(cfg, ["startup", "warm"], {"x": 1}, src)
    store.update_profile(cfg, ["startup", "cold"], {"x": 2}, src)
    store.update_profile(cfg, ["capacity"], {"y": 3}, src)
    store.update_profile(cfg, ["startup", "warm"], {"x": 4}, src)   # re-measure one condition
    p = store.load_profile(cfg)
    assert p["startup"]["warm"]["x"] == 4 and p["startup"]["cold"]["x"] == 2 and p["capacity"]["y"] == 3
    assert p["startup"]["warm"]["source"] == "results/run1" and p["model"] == cfg.model.name
    assert p["startup"]["warm"]["setup"]["params"] == cfg.backend.params   # each section records its own setup


def test_empty_profile_file_is_treated_as_empty(tmp_path, monkeypatch):
    from pas.profiling import store

    monkeypatch.setattr(store, "REPO_ROOT", tmp_path)
    cfg = load_config()
    path = store.profile_path(cfg)
    path.parent.mkdir(parents=True)
    path.write_text("")
    assert store.load_profile(cfg) == {}


def test_startup_phases_are_consecutive_and_sum_to_total():
    from pas.profiling.startup import _phases

    markers = [("a", "x"), ("b", "y")]
    t = {"scale": 100.0, "created": 100.2, "scheduled": 100.3, "init_done": 105.3, "ready": 109.0}
    logs = {"process_start": 106.0, "a": 107.0, "b": 108.5}
    p = _phases(t, logs, markers, first_token_at=109.4)
    assert list(p)[:8] == ["api", "scheduling", "init_emulated_delay", "container_start", "a", "b",
                           "ready_detection", "first_token"]
    assert p["init_emulated_delay"] == pytest.approx(5.0) and p["b"] == pytest.approx(1.5)
    assert sum(p[k] for k in list(p)[:8]) == pytest.approx(p["total_to_first_token"])
    assert p["total_to_ready"] == pytest.approx(9.0)


def test_startup_log_parsing(monkeypatch):
    from pas.profiling import startup
    from pas.util import PasError

    log = ("2026-10-05T20:17:12.128141163Z warn: something\n"
           "2026-10-05T20:17:12.143519089Z I srv load_model: loading model '/models/x.gguf'\n"
           "2026-10-05T20:17:12.914344318Z I srv load_model: initializing, n_slots = 4\n"
           "2026-10-05T20:17:12.937340717Z I srv llama_server: model loaded\n"
           "2026-10-05T20:17:12.937401311Z I srv llama_server: listening on http://0.0.0.0:8080\n")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=log))
    cfg = load_config()
    from pas.backends import get_backend
    markers = get_backend(cfg).startup_log_markers
    times = startup._log_times(cfg, "pod", markers)
    assert times["weights_load"] - times["runtime_init"] == pytest.approx(0.770825, abs=1e-5)
    assert times["process_start"] < times["runtime_init"]
    with pytest.raises(PasError):   # a missing marker must fail loudly, not give a wrong phase
        startup._log_times(cfg, "pod", markers + [("never", "no such line")])


def test_prompt_factory_reaches_exact_length():
    """Fake tokenizer: words count 1 token, except 'information' = 2. The factory must land exactly."""
    from pas.backends import get_backend
    from pas.prompts import PromptFactory

    pf = PromptFactory("http://unused", get_backend(load_config()), seed=3)
    pf._count = lambda client, text: sum(2 if w == "information" else 1 for w in text.split())
    pf.rng = random.Random(3)
    for n in (1, 5, 64, 300):
        assert pf._count(None, pf.make(n)) == n
    prompts = pf.make_many(20, 5)
    assert len(set(prompts)) == 5    # distinct: no shared prefixes for a prefix cache to exploit


def test_closed_loop_runs_until_min_requests(monkeypatch):
    """With fast fake requests, the step must keep going until min_requests were started, even past min_s."""
    import asyncio

    from pas import loadgen
    from pas.client import RequestResult

    async def fake(url, backend, prompt, max_tokens):
        await asyncio.sleep(0.01)
        return RequestResult(ok=True, ttft_s=0.001, tpot_s=0.001, e2e_s=0.01, prompt_tokens=1, completion_tokens=2)

    monkeypatch.setattr(loadgen, "complete_on_new_connection", fake)
    recs = asyncio.run(loadgen.closed_loop("u", None, ["p"], 2, concurrency=2, min_s=0.0, max_s=5.0, min_requests=25))
    # Exactly 25: the count is checked and incremented with no await in between, so the
    # two clients can't both pass the check for request number 25.
    assert len(recs) == 25
    recs = asyncio.run(loadgen.closed_loop("u", None, ["p"], 2, concurrency=1, min_s=0.0, max_s=0.05, min_requests=10**6))
    assert len(recs) < 10                 # ...but never runs past max_s


def test_git_dirty_ignores_profiles(monkeypatch):
    from pas import results

    cfg = load_config()
    # Keep the test free of Docker and of hashing the model file.
    monkeypatch.setattr(results.shutil, "which", lambda name: None)
    monkeypatch.setattr(results, "file_sha256", lambda path: "x")
    monkeypatch.setattr(results, "_git", lambda *a: "?? profiles/laptop-cpu/x.yaml" if a[0] == "status" else "abc")
    monkeypatch.setattr(results, "power_source", lambda: "ac")
    assert results.environment_snapshot(cfg)["git_dirty"] is False
    monkeypatch.setattr(results, "_git", lambda *a: " M src/pas/cli.py" if a[0] == "status" else "abc")
    assert results.environment_snapshot(cfg)["git_dirty"] is True


def test_capacity_line_prints_without_tpot():
    from pas.profiling.capacity import _line

    step = {"ok": 2, "errors": 0, "req_per_s": 1.0, "output_tok_per_s": 1.0, "generator_lagging": False,
            "ttft_s": {"p50": 0.1, "p95": 0.2}, "tpot_s": {"n": 0}}
    assert "nan" in _line("x", step)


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


def test_profile_records_when_data_was_measured(tmp_path, monkeypatch):
    from pas.profiling import store

    monkeypatch.setattr(store, "REPO_ROOT", tmp_path)
    src = tmp_path / "results" / "run"
    src.mkdir(parents=True)
    (src / "environment.json").write_text(json.dumps({"time_utc": "2026-10-05T12:00:00+00:00"}))
    store.update_profile(load_config(), ["capacity"], {}, src)
    assert store.load_profile(load_config())["capacity"]["measured_at"] == "2026-10-05T12:00:00+00:00"
