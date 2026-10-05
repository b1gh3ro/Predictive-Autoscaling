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
