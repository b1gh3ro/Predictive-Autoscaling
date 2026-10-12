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
