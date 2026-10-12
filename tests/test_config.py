"""Config loading (pas.config) and policy settings (pas.plugins): overrides, strictness, validation."""

import pydantic
import pytest

from pas.config import deep_merge, load_config, parse_set, server_url
from pas.plugins import params
from pas.util import PasError


def test_base_config_loads(cfg):
    assert cfg.backend.kind == "llamacpp"
    assert cfg.request_action.policy == "drain"


def test_set_override_parses_yaml_types():
    cfg = load_config(sets=["backend.params.threads=8", "slo.ttft_ms=500", "experiment.name=x"])
    assert cfg.backend.params["threads"] == 8          # int, not "8"
    assert cfg.backend.params["parallel"] == 4         # sibling keys survive the merge
    assert cfg.slo.ttft_ms == 500
    assert cfg.experiment.name == "x"


def test_override_file_merges(tmp_path):
    f = tmp_path / "o.yaml"
    f.write_text("cluster:\n  max_replicas: 9\n")
    cfg = load_config(files=[f])
    assert cfg.cluster.max_replicas == 9
    assert cfg.cluster.min_replicas == 1


def test_misspelled_key_is_an_error():
    with pytest.raises(pydantic.ValidationError):
        load_config(sets=["slo.ttft_m=100"])


def test_deep_merge_does_not_mutate_inputs():
    a = {"x": {"y": 1}}
    deep_merge(a, {"x": {"z": 2}})
    assert a == {"x": {"y": 1}}


def test_set_without_equals_is_a_user_error():
    with pytest.raises(PasError):   # a user error: clean message, no traceback
        parse_set("a.b")


@pytest.mark.parametrize("bounds", [(2, 1, 4), (1, 5, 4), (3, 3, 2)])
def test_replica_bounds_must_be_ordered(bounds):
    lo, initial, hi = bounds
    with pytest.raises(pydantic.ValidationError):
        load_config(sets=[f"cluster.min_replicas={lo}", f"cluster.initial_replicas={initial}",
                          f"cluster.max_replicas={hi}"])


def test_missing_model_file_is_a_user_error():
    cfg = load_config(sets=["model.file=does-not-exist.gguf"])
    with pytest.raises(PasError):
        cfg.model.require_local_path()


def test_server_url_targets(cfg):
    assert server_url(cfg, "local") == f"http://localhost:{cfg.backend.local_host_port}"
    assert server_url(cfg, "cluster") == f"http://localhost:{cfg.cluster.llm_host_port}"


# ---------------------------------------------------------------- backend and policy settings

def test_backend_params_typo_is_rejected_at_load():
    with pytest.raises(pydantic.ValidationError):
        load_config(sets=["backend.params.thread=8"])


def test_unknown_backend_is_a_user_error():
    with pytest.raises(PasError):
        load_config(sets=["backend.kind=nope"])


def test_policy_params_are_validated_and_typed():
    p = params(load_config(sets=["autoscaler.params.static.replicas=3"]), "autoscaler")
    assert p.replicas == 3
    drain = params(load_config(sets=["request_action.params.drain.timeout_s=123"]), "request_action")
    assert drain.timeout_s == 123 and drain.settle_s >= 0


@pytest.mark.parametrize("override", [
    "request_action.params.drain.timout_s=5",     # typo inside a block
    "request_action.params.migrate={}",           # block for a policy that doesn't exist
    "autoscaler.params.static.replicas=0",        # out of range
])
def test_bad_policy_params_fail_at_load(override):
    with pytest.raises((PasError, pydantic.ValidationError)):
        load_config(sets=[override])


def test_bad_policy_params_name_their_place_in_the_config():
    with pytest.raises(PasError, match=r"request_action\.params\.drain: timeout_s"):
        load_config(sets=["request_action.params.drain.timeout_s=0"])


def test_unimplemented_policy_fails_at_load():
    with pytest.raises(PasError, match="not implemented"):
        load_config(sets=["request_action.policy=migrate"])


def test_switching_policy_needs_no_other_edits():
    cfg = load_config(sets=["request_action.policy=abort"])   # the drain block may stay in place
    assert type(params(cfg, "request_action")).__name__ == "NoParams"
