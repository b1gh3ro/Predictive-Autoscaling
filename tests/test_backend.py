"""The llama.cpp backend (pas.backends) and server metrics parsing (pas.metrics)."""

from pas.backends import get_backend
from pas.backends.base import Metric
from pas.config import load_config
from pas.metrics import parse_prometheus_text


def test_prometheus_text_parser_sums_labelled_series_and_skips_junk():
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
    assert s["vllm:num_requests_waiting"] == 3


def test_canonical_metrics_leave_unexposed_ones_absent(cfg):
    b = get_backend(cfg)
    canon = b.canonical_metrics({"llamacpp:requests_deferred": 5, "llamacpp:requests_processing": 2})
    assert canon[Metric.WAITING] == 5 and canon[Metric.RUNNING] == 2
    assert Metric.KV_USAGE not in canon   # not exposed: absent, not zero


def test_metric_kind():
    assert Metric.GENERATION_TOKENS_TOTAL.is_counter and not Metric.RUNNING.is_counter


def test_container_spec_flags(cfg):
    args = get_backend(cfg).container_spec().args
    assert "--metrics" in args and "--no-cache-prompt" in args


def test_backend_params_reach_the_command_line():
    b = get_backend(load_config(sets=["backend.params.parallel=6"]))
    assert b.params.parallel == 6 and b.max_concurrency == 6
    args = b.container_spec().args
    assert args[args.index("-np") + 1] == "6"


def test_sse_parsing(cfg):
    b = get_backend(cfg)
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


def test_responses_name_the_serving_pod(cfg):
    b = get_backend(cfg)
    chunk = b.parse_sse_line('data: {"model":"llm-server-abc","choices":[{"text":"x","finish_reason":null}]}')
    assert b.served_by(chunk) == "llm-server-abc"
    args = b.container_spec().args
    assert args[args.index("-a") + 1] == f"{cfg.model.name},$(POD_NAME)"   # llama.cpp reports the LAST alias
