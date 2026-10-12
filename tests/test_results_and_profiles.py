"""Results folders and provenance (pas.results), and the profile file (pas.profiling.store)."""

import json

import pytest

from pas import results
from pas.config import load_config
from pas.profiling import store
from pas.util import PasError


def test_run_dir_never_overwrites(results_root):
    cfg = load_config(sets=["experiment.name=t"])
    a, b = results.RunDir(cfg, "x"), results.RunDir(cfg, "x")    # same second -> must not collide
    assert a.path != b.path and a.path.exists() and b.path.exists()
    assert (a.path / "config.yaml").exists()
    a.append_jsonl("r.jsonl", {"i": 1})
    a.append_jsonl("r.jsonl", {"i": 2})
    assert [json.loads(x)["i"] for x in (a.path / "r.jsonl").read_text().splitlines()] == [1, 2]


def test_require_ac_power(cfg, monkeypatch):
    monkeypatch.setattr(results, "power_source", lambda: "battery")
    with pytest.raises(PasError):
        results.require_ac_power(cfg)
    assert results.require_ac_power(load_config(sets=["experiment.require_ac_power=false"])) == "battery"


@pytest.mark.parametrize("status,dirty", [
    ("?? profiles/laptop-cpu/x.yaml\0", False),   # measurement output
    (" M NOTES.md\0 M docs/GUIDE.md\0", False),   # documentation
    (" M src/pas/cli.py\0", True),               # first entry starts with a space: must survive
    (" M configs/base.yaml\0", True),
    ("", False),
])
def test_only_code_changes_make_a_run_dirty(monkeypatch, status, dirty):
    monkeypatch.setattr(results, "_git", lambda *a: status if a[0] == "status" else "abc")
    results.code_state.cache_clear()
    try:
        assert results.code_state() == {"git_commit": "abc", "git_dirty": dirty}
    finally:
        results.code_state.cache_clear()


def test_git_output_keeps_its_leading_space(monkeypatch):
    import subprocess

    monkeypatch.setattr(results, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=" M src/x.py\0\n"))
    assert results._git("status") == " M src/x.py\0"


def test_code_state_is_read_once_per_process(monkeypatch):
    calls = []
    monkeypatch.setattr(results, "_git", lambda *a: calls.append(a) or "abc")
    results.code_state.cache_clear()
    try:
        results.code_state()
        results.code_state()   # e.g. the 8th replay of a long script: still the code the process started with
        assert len(calls) == 2  # rev-parse + status, once
    finally:
        results.code_state.cache_clear()


# ---------------------------------------------------------------- profile file

@pytest.fixture
def profiles(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "REPO_ROOT", tmp_path)
    src = tmp_path / "results" / "run1"
    src.mkdir(parents=True)
    return src


def test_update_profile_replaces_only_its_section(cfg, profiles):
    store.update_profile(cfg, ["startup", "warm"], {"x": 1}, profiles)
    store.update_profile(cfg, ["startup", "cold"], {"x": 2}, profiles)
    store.update_profile(cfg, ["capacity"], {"y": 3}, profiles)
    store.update_profile(cfg, ["startup", "warm"], {"x": 4}, profiles)   # re-measure one condition
    p = store.load_profile(cfg)
    assert p["startup"]["warm"]["x"] == 4 and p["startup"]["cold"]["x"] == 2 and p["capacity"]["y"] == 3
    assert p["startup"]["warm"]["source"] == "results/run1" and p["model"] == cfg.model.name
    assert p["startup"]["warm"]["setup"]["params"] == cfg.backend.params   # each section records its own setup


def test_profile_records_when_data_was_measured(cfg, profiles):
    (profiles / "environment.json").write_text(json.dumps({"time_utc": "2026-10-05T12:00:00+00:00"}))
    store.update_profile(cfg, ["capacity"], {}, profiles)
    assert store.load_profile(cfg)["capacity"]["measured_at"] == "2026-10-05T12:00:00+00:00"


def test_empty_profile_file_is_treated_as_empty(cfg, profiles):
    path = store.profile_path(cfg)
    path.parent.mkdir(parents=True)
    path.write_text("")
    assert store.load_profile(cfg) == {}
