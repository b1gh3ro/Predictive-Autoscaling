"""Shared test fixtures. Unit tests need no Docker, cluster or model file."""

import pytest

from pas.config import load_config


@pytest.fixture(autouse=True)
def plugged_in(monkeypatch):
    """Unit tests never ask Windows (powershell.exe) for the power source: slow and machine-dependent."""
    monkeypatch.setattr("pas.results.power_source", lambda: "ac")


@pytest.fixture
def cfg():
    """The base config (configs/base.yaml, no overrides)."""
    return load_config()


@pytest.fixture
def record():
    """Factory for one request record, as loadgen and replay write it to requests.jsonl.

    `sent` is the monotonic send time; the wall-clock time is `sent + wall_offset`
    (a different offset on one record = the wall clock jumped). The SLO flags
    default to the request's success.
    """
    def make(sent=0.0, e2e=1.0, ok=True, ttft=0.1, tpot=0.01, tokens=10, input_tokens=100, pod="p1",
             lag=None, error=None, slo_ok=None, wall_offset=1000.0):
        slo_ok = ok if slo_ok is None else slo_ok
        return {"ok": ok, "sent_at": sent + wall_offset, "sent_mono": sent, "e2e_s": e2e,
                "ttft_s": ttft if ok else None, "tpot_s": tpot if ok else None,
                "completion_tokens": tokens, "prompt_tokens": input_tokens, "input_tokens": input_tokens,
                "served_by": pod if ok else None, "lag_s": lag, "error": error,
                "slo_ok": slo_ok, "ttft_ok": slo_ok, "tpot_ok": True}
    return make


@pytest.fixture
def results_root(tmp_path, monkeypatch):
    """Results folders go to tmp_path, with a stub environment snapshot (no git, Docker or hashing)."""
    from pas import results

    monkeypatch.setattr(results, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(results, "environment_snapshot", lambda cfg, power=None: {"stub": True})
    return tmp_path


@pytest.fixture
def burstgpt(tmp_path, monkeypatch):
    """Factory: a config pointing at a small synthetic BurstGPT-format CSV.

    rows = [(timestamp, model, request tokens, response tokens), ...];
    keyword arguments become `trace.<key>=<value>` overrides.
    """
    from pas import trace

    monkeypatch.setattr(trace, "REPO_ROOT", tmp_path)

    def make(rows, **sets):
        (tmp_path / "t.csv").write_text(
            "Timestamp,Model,Request tokens,Response tokens,Total tokens,Log Type\n"
            + "".join(f"{t},{m},{i},{o},{i + o},API log\n" for t, m, i, o in rows))
        sets.setdefault("spread_within_second", "false")   # exact times, unless a test asks for the spread
        return load_config(sets=["trace.path=t.csv", *[f"trace.{k}={v}" for k, v in sets.items()]])
    return make


@pytest.fixture
def no_sleep(monkeypatch):
    """wait_until polls without actually sleeping."""
    monkeypatch.setattr("pas.util.time.sleep", lambda s: None)
