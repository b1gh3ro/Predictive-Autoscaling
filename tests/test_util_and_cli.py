"""Shared helpers (pas.util, pas.stats) and the command line (pas.cli)."""

import subprocess

import pytest

from pas.stats import flat, fmt_summary, percentile, summarize
from pas.util import Stamp, wait_until


def test_wait_until_succeeds_after_retries():
    calls = iter([False, False, True])
    assert wait_until(lambda: next(calls), timeout_s=5, interval_s=0)


def test_wait_until_times_out():
    assert not wait_until(lambda: False, timeout_s=0.05, interval_s=0.01)


def test_wait_until_retries_listed_exceptions_only():
    state = {"n": 0}

    def flaky():
        state["n"] += 1
        if state["n"] < 3:
            raise ConnectionError
        return True

    assert wait_until(flaky, timeout_s=5, interval_s=0, retry_on=(ConnectionError,))
    with pytest.raises(ZeroDivisionError):   # not in retry_on -> propagates
        wait_until(lambda: 1 / 0, timeout_s=1, interval_s=0, retry_on=(ConnectionError,))


def test_stamp_offset_changes_only_when_the_wall_clock_jumps():
    a, b = Stamp(wall=1000.0, mono=10.0), Stamp(wall=1005.0, mono=15.0)
    assert a.offset == b.offset                               # both clocks moved 5 s
    assert Stamp(wall=1004.2, mono=15.0).offset != a.offset   # wall clock jumped back 0.8 s


# ---------------------------------------------------------------- stats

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


def test_flat_names_fields_and_fills_missing_with_nan():
    assert flat(summarize([1.0, 2.0, 3.0]), "ttft") == {"ttft_p50_s": 2.0, "ttft_p95_s": pytest.approx(2.9)}
    empty = flat({"n": 0}, "tpot")
    assert set(empty) == {"tpot_p50_s", "tpot_p95_s"} and all(v != v for v in empty.values())   # NaN != NaN


def test_fmt_summary_never_uses_scientific_notation():
    out = fmt_summary(summarize([2.5, 2.6, 2.7]), scale=1000, unit="ms")
    assert "e+" not in out and "2600ms" in out


# ---------------------------------------------------------------- cli

def test_cli_reports_user_errors_without_traceback(capsys):
    from pas.cli import main

    assert main(["config", "--set", "no-equals-sign"]) == 1
    assert "error: --set expects" in capsys.readouterr().err


def test_cli_reports_failed_commands_without_traceback(capsys, monkeypatch):
    from pas import cli

    def boom(cfg, args):
        raise subprocess.CalledProcessError(3, ["kubectl", "get", "x"], stderr="not found")

    monkeypatch.setattr(cli, "cmd_config", boom)
    assert cli.main(["config"]) == 1
    err = capsys.readouterr().err
    assert "command failed (exit 3): kubectl get x" in err and "not found" in err


def test_local_serve_substitutes_the_pod_name(cfg, monkeypatch, tmp_path):
    from pas import cli
    from pas.config import ModelCfg

    seen = []
    monkeypatch.setattr(cli, "run", lambda cmd, **k: seen.append(cmd))
    monkeypatch.setattr(cli, "wait_until", lambda *a, **k: True)
    monkeypatch.setattr(ModelCfg, "require_local_path", lambda self: tmp_path / "model.gguf")   # no model file needed
    assert cli.main(["serve"]) == 0
    docker_run = next(c for c in seen if c[:2] == ["docker", "run"])
    assert f"{cfg.model.name},{cli.CONTAINER}" in docker_run and not any("$(" in a for a in docker_run)
