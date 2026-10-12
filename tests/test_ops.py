"""Runtime operations on the replicas (pas.deploy.ops), with kubectl and Prometheus faked."""

import pytest

from pas.config import load_config
from pas.deploy import ops
from pas.util import PasError


def test_wait_idle_treats_missing_data_as_busy(monkeypatch, no_sleep):
    values = iter([None, None, 0, 0, 0, 0, 0, 0, 0, 0])   # no data at first, then idle
    monkeypatch.setattr(ops.Prometheus, "query_scalar", lambda self, q: next(values))
    monkeypatch.setattr("pas.util.time.monotonic", iter(range(100)).__next__)   # one fake clock for both modules
    assert ops.wait_idle(load_config(sets=["cluster.scrape_interval_s=2"]), timeout_s=1000)
    monkeypatch.setattr(ops.Prometheus, "query_scalar", lambda self, q: None)
    monkeypatch.setattr("pas.util.time.monotonic", iter(range(0, 10_000, 100)).__next__)
    assert not ops.wait_idle(load_config(), timeout_s=500)   # never idle without data


def test_a_terminating_pod_is_not_ready():
    ready = {"metadata": {}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
    assert ops.is_ready(ready)
    assert not ops.is_ready({**ready, "metadata": {"deletionTimestamp": "2026-10-11T00:00:00Z"}})


def test_prepare_replicas_runs_the_steps_in_order_and_fails_loudly(cfg, monkeypatch):
    calls = []
    monkeypatch.setattr(ops, "cluster_exists", lambda cfg: True)
    monkeypatch.setattr(ops, "apply_model_server", lambda cfg: calls.append("apply"))
    monkeypatch.setattr(ops, "scale_and_settle", lambda cfg, n: calls.append(f"scale {n}"))
    monkeypatch.setattr(ops, "wait_for_scrape_targets", lambda cfg: calls.append("scraped") or True)
    monkeypatch.setattr(ops, "wait_idle", lambda cfg: calls.append("idle") or False)
    with pytest.raises(PasError, match="still busy"):
        ops.prepare_replicas(cfg, 3)
    assert calls == ["apply", "scale 3", "scraped", "idle"]
    calls.clear()
    ops.prepare_replicas(cfg, 1, scraped=False, idle=False)
    assert calls == ["apply", "scale 1"]


def test_a_failing_restore_never_hides_the_measurements_own_error(monkeypatch, capsys):
    def broken_restore():
        raise RuntimeError("cluster is gone")

    monkeypatch.setattr(ops, "restore_base_config", broken_restore)
    monkeypatch.setattr(ops.sys.stdout, "reconfigure", lambda **k: None, raising=False)
    with pytest.raises(ValueError, match="the real problem"), ops.measurement_session():
        raise ValueError("the real problem")
    assert "could not restore" in capsys.readouterr().err
    with pytest.raises(RuntimeError, match="cluster is gone"), ops.measurement_session():
        pass   # measurement fine: a failing restore is the error


def test_measurement_session_restores_the_cluster_even_after_a_crash(monkeypatch):
    restored = []
    monkeypatch.setattr(ops, "restore_base_config", lambda: restored.append(True))
    monkeypatch.setattr(ops.sys.stdout, "reconfigure", lambda **k: None, raising=False)
    with pytest.raises(RuntimeError), ops.measurement_session():
        raise RuntimeError("measurement crashed")
    assert restored == [True]
