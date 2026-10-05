"""Shared helpers (pas.util) and backend parameter validation."""

import pydantic
import pytest

from pas.backends import get_backend
from pas.config import load_config
from pas.util import PasError, wait_until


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


def test_backend_params_typo_is_rejected_at_load():
    with pytest.raises(pydantic.ValidationError):
        load_config(sets=["backend.params.thread=8"])


def test_backend_params_are_typed():
    b = get_backend(load_config(sets=["backend.params.parallel=6"]))
    assert b.params.parallel == 6 and b.max_concurrency == 6
    assert "-np" in (args := b.container_spec().args) and args[args.index("-np") + 1] == "6"


def test_unknown_backend_is_a_user_error():
    with pytest.raises(PasError):
        load_config(sets=["backend.kind=nope"])


def test_missing_model_is_a_user_error():
    cfg = load_config(sets=["model.file=does-not-exist.gguf"])
    with pytest.raises(PasError):
        cfg.model.require_local_path()


@pytest.mark.parametrize("bounds", [(2, 1, 4), (1, 5, 4), (3, 3, 2)])
def test_replica_bounds_must_be_ordered(bounds):
    lo, initial, hi = bounds
    with pytest.raises(pydantic.ValidationError):
        load_config(sets=[f"cluster.min_replicas={lo}", f"cluster.initial_replicas={initial}",
                          f"cluster.max_replicas={hi}"])


def test_drain_param_typo_is_rejected():
    from pas.deploy.manifests import llm_manifests
    with pytest.raises(pydantic.ValidationError):
        llm_manifests(load_config(sets=["request_action.params.drain_timout_s=5"]))


def test_cli_reports_user_errors_without_traceback(capsys):
    from pas.cli import main
    assert main(["config", "--set", "no-equals-sign"]) == 1
    assert "error: --set expects" in capsys.readouterr().err


def test_cli_reports_failed_commands_without_traceback(capsys, monkeypatch):
    import subprocess

    from pas import cli

    def boom(cfg, args):
        raise subprocess.CalledProcessError(3, ["kubectl", "get", "x"], stderr="not found")

    monkeypatch.setattr(cli, "cmd_config", boom)
    assert cli.main(["config"]) == 1
    err = capsys.readouterr().err
    assert "command failed (exit 3): kubectl get x" in err and "not found" in err
