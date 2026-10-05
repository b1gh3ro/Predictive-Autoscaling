"""Stage 1 tests: config system, Prometheus parsing, SSE stream parsing.

These run without Docker or a model. They pin down the plumbing that every
later measurement relies on.
"""

import pydantic
import pytest

from pas.backends import get_backend
from pas.backends.base import Metric
from pas.config import deep_merge, load_config, parse_set
from pas.metrics import parse_prometheus_text
from pas.util import PasError


def test_base_config_loads():
    cfg = load_config()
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


def test_typo_is_an_error():
    # A misspelled key must fail loudly instead of being ignored.
    with pytest.raises(pydantic.ValidationError):
        load_config(sets=["slo.ttft_m=100"])


def test_deep_merge_does_not_mutate_inputs():
    a = {"x": {"y": 1}}
    deep_merge(a, {"x": {"z": 2}})
    assert a == {"x": {"y": 1}}


def test_parse_set_requires_equals():
    with pytest.raises(PasError):   # a user error: clean message, no traceback
        parse_set("a.b")


def test_prometheus_parser_handles_labels_and_comments():
    text = (
        "# HELP llamacpp:requests_deferred x\n"
        "# TYPE llamacpp:requests_deferred gauge\n"
        "llamacpp:requests_deferred 3\n"
        'vllm:num_requests_waiting{model_name="a"} 2\n'
        'vllm:num_requests_waiting{model_name="b"} 1\n'
        "weird_line_without_value\n"
    )
    s = parse_prometheus_text(text)
    assert s["llamacpp:requests_deferred"] == 3
    assert s["vllm:num_requests_waiting"] == 3   # labeled series summed


def test_llamacpp_canonical_metrics_and_spec():
    b = get_backend(load_config())
    canon = b.canonical_metrics({"llamacpp:requests_deferred": 5, "llamacpp:requests_processing": 2})
    assert canon[Metric.WAITING] == 5 and canon[Metric.RUNNING] == 2
    assert Metric.KV_USAGE not in canon   # not exposed: absent, not zero
    args = b.container_spec().args
    assert "--metrics" in args and "--no-cache-prompt" in args


def test_sse_parsing():
    b = get_backend(load_config())
    tok = b.parse_sse_line('data: {"choices":[{"text":"Hi","finish_reason":null}]}')
    assert tok.is_token and tok.text == "Hi"
    # An empty-text chunk with no finish_reason is still a token (partial UTF-8).
    assert b.parse_sse_line('data: {"choices":[{"text":"","finish_reason":null}]}').is_token
    end = b.parse_sse_line('data: {"choices":[{"text":"","finish_reason":"length"}],'
                           '"usage":{"completion_tokens":20,"prompt_tokens":5}}')
    assert not end.is_token and end.completion_tokens == 20 and end.finish_reason == "length"
    # vLLM style: last token arrives together with finish_reason.
    assert b.parse_sse_line('data: {"choices":[{"text":"x","finish_reason":"length"}]}').is_token
    assert b.parse_sse_line("data: [DONE]").done
    assert b.parse_sse_line(": keep-alive") is None
