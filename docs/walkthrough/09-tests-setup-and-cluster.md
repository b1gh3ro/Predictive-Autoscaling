# Tests: config, backend, cluster objects, operations, CLI

This page covers the unit tests for everything up to the cluster: shared
fixtures, config loading, the llama.cpp backend, the generated Kubernetes
objects, cluster operations, the Stage 5 autoscalers and their reaction
profiler, helpers and the CLI, the drain hook, and the test
that guards this walkthrough. None of them needs Docker, a cluster or a model
file; run them all with `uv run pytest -q`. For each test, the text says what
it proves and which bug it would catch.

## `tests/conftest.py`

**What it's for.** pytest loads this file automatically and makes its
fixtures available to every test by argument name: a test that takes a
`cfg` parameter gets the base config. The fixtures here are shared by several
test files; the measurement tests (page 10) use most of them.

### Lines 1–11: imports and the base config

```python
"""Shared test fixtures. Unit tests need no Docker, cluster or model file."""

import pytest

from pas.config import load_config


@pytest.fixture(autouse=True)
def plugged_in(monkeypatch):
    """Unit tests never ask Windows (powershell.exe) for the power source: slow and machine-dependent."""
    monkeypatch.setattr("pas.results.power_source", lambda: "ac")
```

- `plugged_in` runs for every test (`autouse=True`): code that records the power source would otherwise
  ask Windows through `powershell.exe`, which is slow and makes results depend on the machine.
- `cfg` gives a fresh config per test, so one test changing it cannot affect another.

### Lines 14–17: a fake request record

```python
@pytest.fixture
def cfg():
    """The base config (configs/base.yaml, no overrides)."""
    return load_config()
```

- A fixture that returns a function (a "factory") lets one test build many
  records, each with only the fields it cares about changed.
- Failed requests get `None` latencies and no pod, as the real client writes
  them, so analysis code is tested against the real shape of a failure.

### Lines 20–36: results into a temporary folder

```python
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
```

`monkeypatch` replaces an attribute for one test and puts it back afterwards.
Here it keeps tests from writing into the real `results/` and from calling
git and Docker for the environment snapshot.

### Lines 39–46: a small synthetic trace

```python
@pytest.fixture
def results_root(tmp_path, monkeypatch):
    """Results folders go to tmp_path, with a stub environment snapshot (no git, Docker or hashing)."""
    from pas import results

    monkeypatch.setattr(results, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(results, "environment_snapshot", lambda cfg, power=None: {"stub": True})
    return tmp_path
```

The CSV has the real BurstGPT columns, so the real trace loader runs on it.
Spreading arrivals within a second is random, so it is off by default to keep
expected arrival times exact.

### Lines 49–72: no real waiting

```python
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
```

## `tests/test_config.py`

**What it's for.** It tests `pas.config` (loading `configs/base.yaml`, `-c`
files and `--set` overrides) and `pas.plugins` (policy settings). The theme is
"fail loudly": a typo or an impossible value must stop the run at load time,
not silently change an experiment.

### Lines 1–34: loading and overrides

```python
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
```

- `base_config_loads`: `base.yaml` is valid against the schema; catches a
  default edited into an invalid value.
- `set_override_parses_yaml_types`: `--set` values are parsed as YAML, and
  overriding one key keeps its siblings. Catches values staying strings, or a
  shallow merge wiping the rest of `backend.params`.
- `override_file_merges`: same for a `-c` file.
- `misspelled_key_is_an_error`: `extra="forbid"` works; catches a typo
  silently ignored, so the experiment runs with the default.

### Lines 37–64: merge, user errors, bounds, URLs

```python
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
```

- `deep_merge_does_not_mutate_inputs`: catches a merge that edits the loaded
  base dict in place, which would leak one override into the next load.
- `set_without_equals`: a malformed `--set` raises `PasError`, which the CLI
  prints as one line instead of a traceback.
- `replica_bounds_must_be_ordered`: `@pytest.mark.parametrize` runs the test
  once per tuple. Each breaks min ≤ initial ≤ max in a different way.
- `missing_model_file`: a clear error naming the file, rather than a server
  that fails to start later.
- `server_url_targets`: the two targets (docker on the laptop, the cluster
  Service) use their own configured ports.

### Lines 67–108: backend and policy settings

```python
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
```

- `backend_params_typo`: backend params are checked by the backend's own
  `Params` schema at load time, not when the server starts.
- `unknown_backend`: a clean error, not a `KeyError`.
- `policy_params_are_validated_and_typed`: `params()` returns typed objects
  with defaults filled in.
- `bad_policy_params_fail_at_load`: a misspelled `timout_s` was once silently
  ignored (NOTES.md, Stage 2); this catches that bug coming back.
- `bad_policy_params_name_their_place`: the error says `request_action.params.drain: timeout_s ...`,
  so the user knows which YAML line to fix.
- `unimplemented_policy`: `migrate` is a planned scale-down action. Until it
  exists, asking for it must fail, not fall back to drain or abort.
- `switching_policy_needs_no_other_edits`: settings for policies not in use
  may stay in the file, so comparing drain and abort is a one-word override.

## `tests/test_backend.py`

**What it's for.** It tests the llama.cpp backend (`pas.backends`) and the
`/metrics` text parser (`pas.metrics`): metric names, launch flags, and the
parsing of the streamed response. A mistake here would corrupt every TTFT and
TPOT measured later.

### Lines 1–31: metrics

```python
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
```

- `parser_sums_labelled_series`: comments and malformed lines are skipped,
  and series with labels (vLLM style) are summed per name. Catches a parser
  that keeps only the last series, which would undercount vLLM queues.
- `canonical_metrics_leave_unexposed_ones_absent`: a metric the server does
  not expose must be missing, not 0. A fake 0 for KV usage would look like an
  empty cache.
- `metric_kind`: counters and gauges must be told apart, because counters are
  read with `rate()`.

### Lines 34–43: launch flags

```python
def test_container_spec_flags(cfg):
    args = get_backend(cfg).container_spec().args
    assert "--metrics" in args and "--no-cache-prompt" in args


def test_backend_params_reach_the_command_line():
    b = get_backend(load_config(sets=["backend.params.parallel=6"]))
    assert b.params.parallel == 6 and b.max_concurrency == 6
    args = b.container_spec().args
    assert args[args.index("-np") + 1] == "6"
```

- `container_spec_flags`: `--metrics` (else nothing to scrape) and
  `--no-cache-prompt` (else repeated prompts get faster and skew measurements).
- `backend_params_reach_the_command_line`: a config value really becomes a
  server flag, and `max_concurrency` (slots) follows it. Catches a hardcoded
  flag that ignores the config.

### Lines 46–66: parsing the stream, and which pod answered

```python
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
```

- `sse_parsing`: each line of the
  [stream](00-index.md#concepts-explained-once-here-pages-link-back) is
  classified as token, end, done or ignored. Token timing is TPOT, so
  miscounting a token (the empty-text one, or vLLM's last token sent with
  `finish_reason`) shifts every TPOT.
- `responses_name_the_serving_pod`: the pod name is passed as a second model
  alias, and llama.cpp reports the last alias in each chunk. That is how a
  client behind a Service learns which replica served it; per-pod analysis
  (and later victim selection) depends on it.

## `tests/test_manifests.py`

**What it's for.** It checks the Kubernetes objects generated by
`pas.deploy.manifests` and `pas.deploy.monitoring` without a cluster, and the
drift check of `pas.deploy.cluster`. The main target is the silent label
mismatch described in its docstring. Each test changes one config value and
checks that it arrives in the right place, which catches hardcoded values.

### Lines 1–22: helpers

```python
"""Generated Kubernetes objects (pas.deploy.manifests, pas.deploy.monitoring) and cluster drift.

A common silent Kubernetes failure is a label mismatch: a Service whose
selector matches no pods gives "connection refused" with no error anywhere,
and a PodMonitor that matches no pods simply records no data.
"""

import json
import subprocess

from pas.backends import get_backend
from pas.config import load_config
from pas.deploy.manifests import EMULATED_DELAY_CONTAINER, kind_config, llm_manifests
from pas.deploy.monitoring import dashboard, dashboard_configmap, helm_values, replica_queries


def _objs(cfg):
    return {o["kind"]: o for o in llm_manifests(cfg)}


def _pod(cfg):
    return _objs(cfg)["Deployment"]["spec"]["template"]["spec"]
```

`_objs` indexes the objects by kind; `_pod` digs out the pod template, which
most tests inspect.

### Lines 25–46: labels, container, resources

```python
def test_selectors_match_pod_labels(cfg):
    o = _objs(cfg)
    pod_labels = o["Deployment"]["spec"]["template"]["metadata"]["labels"]
    for sel in (o["Deployment"]["spec"]["selector"]["matchLabels"],
                o["Service"]["spec"]["selector"],
                o["PodMonitor"]["spec"]["selector"]["matchLabels"]):
        assert sel.items() <= pod_labels.items()


def test_container_matches_backend_spec(cfg):
    spec = get_backend(cfg).container_spec()
    c = _pod(cfg)["containers"][0]
    assert c["image"] == spec.image and c["args"] == spec.args
    assert c["readinessProbe"]["httpGet"]["path"] == spec.health_path


def test_guaranteed_qos_and_config_driven_resources():
    cfg = load_config(sets=["hardware.cpus_per_replica=2", "cluster.initial_replicas=3"])
    dep = _objs(cfg)["Deployment"]
    res = dep["spec"]["template"]["spec"]["containers"][0]["resources"]
    assert res["requests"] == res["limits"] == {"cpu": "2", "memory": "1Gi"}
    assert dep["spec"]["replicas"] == 3
```

- `selectors_match_pod_labels`: `<=` on `.items()` means "every selector
  label is on the pod". Catches the silent label mismatch.
- `container_matches_backend_spec`: the Deployment launches exactly what
  `container_spec()` says, the same as `pas serve`. Catches the cluster and
  local runs drifting apart.
- `guaranteed_qos`: requests equal limits (Guaranteed QoS), so a replica gets
  dedicated CPUs and its cost in CPUs is exact.

### Lines 49–67: scrape interval, order, kind node, pod name

```python
def test_scrape_interval_flows_to_podmonitor_and_ksm():
    cfg = load_config(sets=["cluster.scrape_interval_s=2"])
    assert _objs(cfg)["PodMonitor"]["spec"]["podMetricsEndpoints"][0]["interval"] == "2s"
    assert helm_values(cfg)["kube-state-metrics"]["prometheus"]["monitor"]["interval"] == "2s"


def test_namespace_is_applied_first(cfg):
    assert llm_manifests(cfg)[0]["kind"] == "Namespace"   # kubectl apply goes in order


def test_kind_mounts_models_and_binds_localhost_only(cfg):
    node = kind_config(cfg)["nodes"][0]
    assert node["extraMounts"][0]["hostPath"].endswith("data/models")
    assert all(m["listenAddress"] == "127.0.0.1" for m in node["extraPortMappings"])


def test_pod_name_reaches_the_container(cfg):
    env = _pod(cfg)["containers"][0]["env"]
    assert {"name": "POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}} in env
```

- `scrape_interval_flows`: server metrics and kube-state-metrics are scraped
  at the same rate, so replica counts and load line up in time.
- `namespace_is_applied_first`: otherwise the first apply fails on a fresh
  cluster.
- `kind_mounts_models_and_binds_localhost_only`: models come from the host
  folder, and the ports are not exposed to the network.
- `pod_name_reaches_the_container`: the `$(POD_NAME)` alias from
  `test_backend.py` only works if this variable exists.

### Lines 70–90: scale-down behaviour

```python
# ---------------------------------------------------------------- scale-down behaviour

def test_drain_adds_prestop_hook_and_grace_period():
    pod = _pod(load_config(sets=["request_action.params.drain.timeout_s=123"]))
    assert pod["terminationGracePeriodSeconds"] == 123
    script = pod["containers"][0]["lifecycle"]["preStop"]["exec"]["command"][-1]
    # Waits on the backend's running AND queued metrics.
    assert "llamacpp:requests_processing" in script and "llamacpp:requests_deferred" in script


def test_abort_has_no_hook():
    assert "lifecycle" not in _pod(load_config(sets=["request_action.policy=abort"]))["containers"][0]


def test_emulated_delay_adds_an_init_container_only_when_set(cfg):
    assert _pod(cfg)["initContainers"] == []
    init = _pod(load_config(sets=["cluster.emulated_startup_delay_s=45"]))["initContainers"]
    assert len(init) == 1 and init[0]["name"] == EMULATED_DELAY_CONTAINER
    assert init[0]["command"] == ["sh", "-c", "sleep 45"]
    # Same resources as the server: it emulates a replica that costs while loading.
    assert init[0]["resources"] == _pod(cfg)["containers"][0]["resources"]
```

- `drain_adds_prestop_hook_and_grace_period`: the drain timeout becomes the
  [grace period](00-index.md#concepts-explained-once-here-pages-link-back),
  and the hook waits on both running and queued requests. Waiting on running
  only would stop a pod with queued requests.
- `abort_has_no_hook`: abort is the Kubernetes default, so a leftover hook
  would make "abort" runs secretly drain.
- `emulated_delay`: the delay emulates a slow (GPU-like) startup on the
  laptop; it must hold the same resources, or startup would look free.

### Lines 93–120: the Grafana dashboard

```python
# ---------------------------------------------------------------- dashboard

def _exprs(cfg):
    return [t["expr"] for p in dashboard(cfg)["panels"] for t in p.get("targets", [])]


def test_dashboard_is_valid_json_and_scoped_to_the_namespace():
    cfg = load_config(sets=["cluster.namespace=foo"])
    json.loads(dashboard_configmap(cfg)["data"]["pas-llm-serving.json"])
    assert _exprs(cfg) and all('namespace="foo"' in e for e in _exprs(cfg))


def test_dashboard_uses_backend_metric_names_and_shared_replica_queries(cfg):
    exprs = " ".join(_exprs(cfg))
    for name in get_backend(cfg).metric_map.values():
        assert name in exprs
    for key in ("desired", "holding", "ready", "draining"):
        assert replica_queries(cfg)[key] in exprs


def test_dashboard_panels_never_overlap(cfg):
    cells = set()
    for p in dashboard(cfg)["panels"]:
        g = p["gridPos"]
        assert g["x"] + g["w"] <= 24
        mine = {(x, y) for x in range(g["x"], g["x"] + g["w"]) for y in range(g["y"], g["y"] + g["h"])}
        assert not mine & cells, p["title"]
        cells |= mine
```

- `valid_json_and_scoped`: every query filters by the configured namespace
  (else it would mix in other pods).
- `uses_backend_metric_names_and_shared_replica_queries`: every backend
  metric gets a panel, and replica counts come from the one shared
  `replica_queries`, so dashboard and scripts cannot disagree on cost.
- `panels_never_overlap`: marks every grid cell each panel covers; Grafana
  would otherwise silently rearrange the layout.

### Lines 123–140: cluster drift, with a fake `docker inspect`

```python
# ---------------------------------------------------------------- cluster drift

def test_cluster_drift_detects_an_unmapped_port(cfg, monkeypatch):
    from pas.deploy import cluster

    node = kind_config(cfg)["nodes"][0]
    inspect = [{
        "HostConfig": {"PortBindings": {
            f"{m['containerPort']}/tcp": [{"HostIp": m["listenAddress"], "HostPort": str(m["hostPort"])}]
            for m in node["extraPortMappings"]}},
        "Mounts": [{"Source": m["hostPath"], "Destination": m["containerPath"]} for m in node["extraMounts"]],
        "Config": {"Image": "kindest/node:v1.37.0"},
    }]
    fake = subprocess.CompletedProcess([], 0, stdout=json.dumps(inspect), stderr="")
    monkeypatch.setattr(cluster, "run", lambda *a, **k: fake)
    assert cluster.cluster_drift(cfg) == []
    drift = cluster.cluster_drift(load_config(sets=["cluster.grafana_host_port=3001"]))
    assert len(drift) == 1 and "3001" in drift[0]
```

The fake `docker inspect` output is built from the config itself, so it
describes a matching cluster: no false alarm. Then one port changes and
exactly that port is reported. Only `run` is faked, so the real parsing code
runs. The image is not compared here: `cluster.node_image` is `null` in
`base.yaml` (kind's default), which skips that check.

## `tests/test_ops.py`

**What it's for.** It tests `pas.deploy.ops`, the runtime operations every
experiment uses to get replicas ready and to clean up, with kubectl and
Prometheus replaced by fakes. These functions decide whether a measurement
starts on a clean, fully observed cluster.

### Lines 1–17: waiting for idle replicas

```python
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
```

- The clock is faked with a counter (each call returns the next number), so
  the test runs instantly and deterministically.
- First half: after "no data", idle is accepted once it has lasted a scrape
  interval. Second half: with no data ever, it times out instead of returning
  "idle". Catches `None` treated as 0, which would start a measurement while
  unscraped replicas are still busy.

### Lines 20–60: readiness, setup order, cleanup

```python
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
```

- `a_terminating_pod_is_not_ready`: a draining pod can still report Ready.
  Counting it would make "3 ready replicas" include one on its way out, which
  matters for every scale-down experiment.
- `prepare_replicas_runs_the_steps_in_order`: each fake records its call
  (`append(...) or True` records and then returns a value). Checks the order
  apply, scale, scraped, idle, and that a busy cluster raises instead of
  measuring anyway.
- `a_failing_restore_never_hides...`: if the measurement failed and the cleanup fails too, the
  measurement's error is raised and the cleanup's becomes a warning; if only the cleanup fails, it is raised.
- `measurement_session_restores`: the restore runs in `finally` even after a
  crash. `reconfigure` is stubbed because pytest replaces `sys.stdout` with
  an object that may not have it.

## `tests/test_autoscalers.py`

**What it's for.** It tests the Stage 5 pieces without a cluster: the KEDA and HPA objects
(`deploy/autoscalers.py`), removing autoscalers (`ops`), and the reaction profiler's reading and analysis
of the cluster's state (`profiling/reaction.py`). The analysis tests run on hand-written timelines, so
every expected delay can be checked by eye.

### Lines 1–17: imports and a config helper

```python
"""Kubernetes autoscalers (pas.deploy.autoscalers, ops) and the reaction profiler's analysis, without a cluster."""

import subprocess

import pytest

from pas.config import load_config
from pas.deploy import ops
from pas.deploy.autoscalers import autoscaler_manifest, hpa_name
from pas.deploy.manifests import APP, llm_manifests
from pas.deploy.monitoring import PROMETHEUS_IN_CLUSTER, requests_in_system_query
from pas.profiling import reaction
from pas.util import PasError


def _cfg(policy, *sets):
    return load_config(sets=[f"autoscaler.policy={policy}", *sets])
```
`_cfg` loads the base config with a chosen autoscaler policy and extra overrides.

### Lines 20–47: the generated objects

```python
def test_keda_scales_the_deployment_on_requests_in_the_system():
    cfg = _cfg("keda", "autoscaler.params.keda.target_per_replica=2.5", "cluster.max_replicas=3")
    so = autoscaler_manifest(cfg)
    deployment = next(o for o in llm_manifests(cfg) if o["kind"] == "Deployment")
    assert so["kind"] == "ScaledObject" and so["spec"]["scaleTargetRef"]["name"] == deployment["metadata"]["name"]
    assert (so["spec"]["minReplicaCount"], so["spec"]["maxReplicaCount"]) == (1, 3)
    trigger = so["spec"]["triggers"][0]
    assert trigger["metricType"] == "AverageValue"
    assert trigger["metadata"] == {"serverAddress": PROMETHEUS_IN_CLUSTER, "query": requests_in_system_query(cfg),
                                   "threshold": "2.5"}   # strings: KEDA rejects numbers here
    assert hpa_name(cfg) == f"keda-hpa-{APP}"


def test_hpa_cpu_targets_utilization_and_both_carry_the_configured_windows():
    cfg = _cfg("hpa_cpu", "autoscaler.params.hpa_cpu.scale_down_window_s=60")
    hpa = autoscaler_manifest(cfg)
    assert hpa["spec"]["metrics"][0]["resource"]["target"] == {"type": "Utilization", "averageUtilization": 70}
    assert hpa["spec"]["behavior"]["scaleDown"]["stabilizationWindowSeconds"] == 60
    assert hpa["spec"]["behavior"]["scaleUp"]["stabilizationWindowSeconds"] == 0
    assert hpa_name(cfg) == APP
    keda = autoscaler_manifest(_cfg("keda"))
    assert keda["spec"]["advanced"]["horizontalPodAutoscalerConfig"]["behavior"]["scaleDown"][
        "stabilizationWindowSeconds"] == 300


def test_static_has_no_autoscaler_object(cfg):
    with pytest.raises(ValueError):
        autoscaler_manifest(cfg)
```
- The ScaledObject must point at the Deployment that `llm_manifests` actually creates. A wrong name
  would give an autoscaler that silently scales nothing.
- The trigger must use the shared in-system query and Prometheus's in-cluster address, and the
  threshold must be a string: KEDA rejects numbers in trigger metadata.
- Both policies must carry the configured stabilization windows, so a `--set` override really reaches
  the cluster. `static` has no Kubernetes object at all.

### Lines 50–70: removing autoscalers

```python
def test_remove_autoscalers_skips_scaledobjects_without_keda(cfg, monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1 if "crd" in cmd else 0, "", "")

    monkeypatch.setattr(ops, "run", fake_run)
    ops.remove_autoscalers(cfg)
    assert all("--context" in c for c in calls)
    assert [c for c in calls if "delete" in c] == [ops.kubectl(cfg, "-n", "llm", "delete", "hpa", "--all",
                                                               "--ignore-not-found")]


def test_restore_removes_autoscalers_before_touching_the_replicas(monkeypatch):
    calls = []
    monkeypatch.setattr(ops, "remove_autoscalers", lambda cfg: calls.append("remove"))
    monkeypatch.setattr(ops, "apply_model_server", lambda cfg: calls.append("apply"))
    monkeypatch.setattr(ops, "scale", lambda cfg, n: calls.append(f"scale {n}"))
    ops.restore_base_config()
    assert calls == ["remove", "apply", "scale 1"]
```
- On a cluster without KEDA (`kubectl get crd` fails), only HPAs are deleted, and every command is
  pinned to our context.
- `restore_base_config` must remove autoscalers *before* touching the replicas. Otherwise a leftover HPA
  could undo the restore a few seconds later.

### Lines 73–94: reading the cluster

```python
# ---------------------------------------------------------------- reaction profiler: reading the cluster

def test_quantities_and_hpa_metrics_are_parsed():
    assert reaction.quantity("2667m") == pytest.approx(2.667) and reaction.quantity("3") == 3.0
    external = {"currentMetrics": [{"type": "External", "external": {"current": {"averageValue": "1500m"}}}]}
    resource = {"currentMetrics": [{"type": "Resource", "resource": {"current": {"averageUtilization": 96}}}]}
    assert reaction.hpa_metric(external) == 1.5 and reaction.hpa_metric(resource) == 96.0
    assert reaction.hpa_metric({}) is None   # not read yet


def test_snapshot_keeps_our_objects_only():
    pod = {"kind": "Pod", "metadata": {"name": "a", "labels": {"app": APP}},
           "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
    draining = {**pod, "metadata": {**pod["metadata"], "name": "b", "deletionTimestamp": "t"}}
    items = [{"kind": "HorizontalPodAutoscaler", "metadata": {"name": "other"}, "status": {"desiredReplicas": 9}},
             {"kind": "HorizontalPodAutoscaler", "metadata": {"name": APP},
              "status": {"desiredReplicas": 3, "currentReplicas": 1}},
             {"kind": "Deployment", "metadata": {"name": APP}, "spec": {"replicas": 3}},
             pod, draining, {**pod, "metadata": {"name": "c", "labels": {"app": "x"}}}]
    s = reaction.snapshot(items, APP)
    assert (s["hpa_desired"], s["hpa_current"], s["spec_replicas"]) == (3, 1, 3)
    assert s["pods"] == {"a": {"ready": True, "deleting": False}, "b": {"ready": False, "deleting": True}}
```
Quantities (`1500m` = 1.5), both kinds of HPA metric, and a snapshot that ignores other HPAs and pods
with other labels. A deleting pod is never counted as ready, even if its probe still passes.

### Lines 97–116: a hand-written timeline

```python
# ---------------------------------------------------------------- reaction profiler: analysis

def _snap(t, desired, pods):
    """pods: {name: "r" (ready) | "s" (starting) | "d" (deleting)}"""
    return {"mono": t, "hpa_desired": desired,
            "pods": {n: {"ready": c == "r", "deleting": c == "d"} for n, c in pods.items()}}


TIMELINE = [
    _snap(0, 1, {"a": "r"}),
    _snap(20, 3, {"a": "r"}),                        # HPA decides
    _snap(21, 3, {"a": "r", "b": "s", "c": "s"}),    # pods exist
    _snap(24, 3, {"a": "r", "b": "r", "c": "s"}),    # first one serves
    _snap(25, 3, {"a": "r", "b": "r", "c": "r"}),    # all serve
    _snap(130, 3, {"a": "r", "b": "r", "c": "r"}),   # load ended at 120
    _snap(435, 1, {"a": "r", "b": "r", "c": "r"}),   # HPA wants fewer
    _snap(436, 1, {"a": "r", "b": "d", "c": "d"}),
    _snap(441, 1, {"a": "r", "c": "d"}),
    _snap(445, 1, {"a": "r"}),                       # back at min
]
```
`_snap` builds a snapshot from a compact description. `TIMELINE` is a typical run: the HPA decides at
20 s, the pods exist at 21 s and serve by 24–25 s, the load ends at 120 s, the 300 s window keeps the
replicas until 435 s, then the pods drain and are gone by 445 s.

### Lines 119–155: the analysis

```python
def test_milestones_and_delays_follow_the_timeline():
    m = reaction.milestones(TIMELINE, load_start=0, load_end=120, min_replicas=1)
    assert m == {"peak_desired": 3, "decision_up": 20, "pod_created": 21, "pod_ready": 24, "all_ready": 25,
                 "last_up": 20, "decision_down": 435, "deletion": 436, "back_to_min": 445}
    d = reaction.delays(m, 0, 120, signal=5)
    assert (d["up_signal_s"], d["up_sync_s"], d["up_decision_s"]) == (5, 15, 20)
    assert (d["up_startup_s"], d["up_reaction_s"], d["up_full_s"]) == (3, 24, 25)
    assert (d["down_decision_s"], d["down_actuation_s"], d["down_total_s"]) == (315, 1, 325)
    assert reaction.drain_times(TIMELINE) == {"b": 5, "c": 9}
    assert d["up_last_after_end_s"] == -100   # the last scale-up came before the load ended


def test_a_scale_up_after_the_load_ended_is_not_mistaken_for_a_scale_down():
    # CPU reaches the HPA late: it wanted 2 when the load ended (at 50) and 3 only afterwards.
    late = [_snap(0, 1, {"a": "r"}), _snap(30, 2, {"a": "r"}), _snap(60, 3, {"a": "r"}), _snap(400, 1, {"a": "r"})]
    m = reaction.milestones(late, load_start=0, load_end=50, min_replicas=1)
    assert (m["last_up"], m["decision_down"]) == (60, 400)
    assert reaction.delays(m, 0, 50)["up_last_after_end_s"] == 10


def test_a_run_that_never_scaled_has_no_scale_milestones():
    flat = [_snap(t, 1, {"a": "r"}) for t in (0, 10, 200)]
    m = reaction.milestones(flat, 0, 120, 1)
    assert m["decision_up"] is m["pod_ready"] is m["decision_down"] is m["back_to_min"] is None
    assert reaction.delays(m, 0, 120)["up_decision_s"] is None   # missing, not 0
    assert reaction.at_min(flat[-1], 1) and not reaction.at_min(TIMELINE[7], 1)


def test_first_above_ignores_points_before_the_load():
    points = [(0, 9.0), (10, 2.0), (11, 4.0), (12, 8.0)]
    assert reaction.first_above(points, after=5, threshold=3.3) == 11
    assert reaction.first_above(points, after=5, threshold=10) is None


def test_reaction_profile_rejects_policies_that_are_not_kubernetes_autoscalers():
    with pytest.raises(PasError, match="static"):
        reaction.profile_reaction(load_config(sets=["profiling.reaction.policies=[keda, static]"]))
```
- On `TIMELINE`, every milestone and delay is checked against the numbers above (for example the
  scale-down decision 315 s after the load ended: the 300 s window plus waiting for an HPA sync).
- **The late scale-up test** reproduces what the pilot run found with the CPU HPA. It wanted 2 replicas
  when the load ended and 3 only afterwards. The scale-down decision must be the later drop to 1, not
  the first snapshot after the load, and the late increase must show up as `up_last_after_end_s` = 10.
- A run that never scaled has `None` milestones, not zeros, so it can't pull a median towards 0.
- The profiler refuses `static` before touching the cluster.

## `tests/test_util_and_cli.py`

**What it's for.** It tests the small shared helpers (`pas.util`,
`pas.stats`) that every measurement relies on, and how the CLI (`pas.cli`)
reports errors.

### Lines 1–37: polling and clocks

```python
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
```

- The three `wait_until` tests: it retries until true, returns `False` on
  timeout (callers decide what that means), and retries only the listed
  exceptions. Catches a poll that swallows real bugs (the `1 / 0`) and spins
  until the timeout.
- `stamp_offset`: `offset` (wall minus
  [monotonic](00-index.md#concepts-explained-once-here-pages-link-back))
  stays constant unless the wall clock jumps, which is how WSL clock re-syncs
  are detected.

### Lines 40–59: statistics

```python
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
```

- `percentile`: the same linear interpolation as numpy's default, so our
  [p95](00-index.md#concepts-explained-once-here-pages-link-back) matches
  other tools. Catches an off-by-one "nearest rank" version.
- `summarize`: failed requests (`None` latency) are skipped, not counted as 0,
  and an empty list does not crash. `std == 1.0` means the sample standard
  deviation (divide by n − 1).
- `flat`: table columns always exist; no data becomes NaN (the only value not
  equal to itself), not 0, which would look like a perfect latency.

### Lines 62–64: number formatting

```python
def test_fmt_summary_never_uses_scientific_notation():
    out = fmt_summary(summarize([2.5, 2.6, 2.7]), scale=1000, unit="ms")
    assert "e+" not in out and "2600ms" in out
```

Printed latencies stay readable (`2600ms`, not `2.6e+03ms`).

### Lines 67–98: CLI errors and local serve

```python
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
```

- `capsys` captures what the code prints, so the test can read stderr.
- `user_errors`: a `PasError` becomes one `error:` line and exit code 1.
- `failed_commands`: a failed `kubectl` shows the command and its stderr,
  which is what you need to fix it, not a Python traceback.
- `local_serve_substitutes_the_pod_name`: `$(POD_NAME)` is expanded by
  Kubernetes only. Under plain `docker run` it must be replaced (here by the
  container name), or the server would report a literal `$(POD_NAME)`.

## `tests/test_drain_script.py`

**What it's for.** It runs the real preStop drain script (generated by
`backend.drain_script`) under `sh`, with a fake `curl` that replays a
scripted series of `/metrics` responses. The docstring explains why: a drain
that ends early turns a "drain" run into an abort without anyone noticing. A
fake curl is used, not a mock of our code, so the real shell and `awk` logic
is what gets tested.

### Lines 1–27: imports and the fake curl

```python
"""Run the generated preStop drain script under `sh` against scripted /metrics responses.

The drain hook decides when a replica may be stopped. If it says "idle" too
early, in-flight requests are aborted while the run is labelled "drain",
which silently corrupts scale-down measurements. So its behavior is tested by
executing it, with a fake `curl` on PATH that replays a sequence of responses.
"""

import os
import stat
import subprocess
import textwrap

import pytest

from pas.backends import get_backend
from pas.config import load_config

RUN, WAIT = "llamacpp:requests_processing", "llamacpp:requests_deferred"

FAKE_CURL = textwrap.dedent("""\
    #!/bin/sh
    # Each call serves the next step file; the last step repeats forever.
    n=$(cat "$FAKE/polls"); n=$((n + 1)); echo "$n" > "$FAKE/polls"
    f="$FAKE/step$n"; [ -f "$f" ] || f=$(ls "$FAKE"/step* | sort -V | tail -1)
    rc=$(head -1 "$f"); tail -n +2 "$f"; exit "$rc"
    """)
```

- The fake curl counts its calls in `$FAKE/polls` and answers call n with
  file `step<n>`: first line the exit code, the rest the body.
- `sort -V` (version sort) puts `step10` after `step9`; plain `sort` would not.
- curl's exit code matters as much as the body: 7 means "connection refused",
  22 an HTTP error, 28 a timeout.

### Lines 30–54: building responses and running the script

```python
def metrics(running, waiting, labels=""):
    lines = []
    if running is not None:
        lines.append(f"{RUN}{labels} {running}")
    if waiting is not None:
        lines.append(f"{WAIT}{labels} {waiting}")
    return "# TYPE x gauge\n" + "\n".join(lines) + "\n"


def run_drain(tmp_path, steps, timeout=3.0):
    """steps: list of (curl_exit_code, body). Returns (exit_code or None if still running, polls)."""
    for i, (rc, body) in enumerate(steps, 1):
        (tmp_path / f"step{i}").write_text(f"{rc}\n{body}")
    (tmp_path / "polls").write_text("0")
    curl = tmp_path / "bin" / "curl"
    curl.parent.mkdir()
    curl.write_text(FAKE_CURL)
    curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
    script = get_backend(load_config()).drain_script(settle_s=0, poll_s=0.01)
    env = {**os.environ, "PATH": f"{curl.parent}:{os.environ['PATH']}", "FAKE": str(tmp_path)}
    try:
        rc = subprocess.run(["sh", "-c", script], env=env, timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        rc = None
    return rc, int((tmp_path / "polls").read_text())
```

- `metrics(None, ...)` leaves a metric out, to test a renamed metric.
- The fake curl must be executable, or `sh` skips it on `PATH` and runs the
  real curl, which gets "connection refused" and ends every test at once.
- `settle_s=0` and `poll_s=0.01` make each test take milliseconds.
- A timeout is a valid outcome (`None` = "still waiting"), not an error.
- The result pairs the exit code with the number of polls, so a test can
  check *when* the script decided, not only that it ended.

### Lines 57–101: scenarios

```python
def test_waits_until_idle(tmp_path):
    rc, polls = run_drain(tmp_path, [(0, metrics(2, 1)), (0, metrics(1, 0)), (0, metrics(0, 0))])
    assert (rc, polls) == (0, 3)


def test_queued_requests_keep_it_busy(tmp_path):
    rc, polls = run_drain(tmp_path, [(0, metrics(0, 1)), (0, metrics(0, 0))])
    assert (rc, polls) == (0, 2)


def test_transient_failure_does_not_end_drain(tmp_path):
    # HTTP error (22) and timeout (28) mid-drain must be retried, not treated as "gone".
    rc, polls = run_drain(tmp_path, [(0, metrics(2, 0)), (22, ""), (28, ""), (0, metrics(1, 0)), (0, metrics(0, 0))])
    assert (rc, polls) == (0, 5)


def test_connection_refused_means_server_gone(tmp_path):
    rc, polls = run_drain(tmp_path, [(0, metrics(2, 0)), (7, "")])
    assert (rc, polls) == (0, 2)


def test_labelled_series_are_summed(tmp_path):
    body_busy = f'{RUN}{{slot="0"}} 1\n{RUN}{{slot="1"}} 1\n{WAIT}{{model_name="a b"}} 0\n'
    rc, polls = run_drain(tmp_path, [(0, body_busy), (0, metrics(0, 0, labels='{model_name="a b"}'))])
    assert (rc, polls) == (0, 2)


@pytest.mark.parametrize("busy,idle", [("1.0", "0.0"), ("1e+00", "0e+00")])
def test_float_formats(tmp_path, busy, idle):
    rc, polls = run_drain(tmp_path, [(0, metrics(busy, idle)), (0, metrics(idle, idle))])
    assert (rc, polls) == (0, 2)


def test_missing_metric_counts_as_busy(tmp_path):
    # A renamed metric must never look idle: the script keeps waiting (the
    # Kubernetes grace period is what eventually stops it, visibly).
    rc, polls = run_drain(tmp_path, [(0, metrics(None, 0))], timeout=1.0)
    assert rc is None and polls > 5


def test_similar_metric_name_is_not_confused(tmp_path):
    # "..._processing_total" must not be read as "..._processing".
    body = f"{RUN}_total 0\n{RUN} 3\n{WAIT} 0\n"
    rc, polls = run_drain(tmp_path, [(0, body), (0, metrics(0, 0))])
    assert (rc, polls) == (0, 2)
```

Each test is one rule of the drain hook; the poll count proves the exit came
at the right step, not earlier.

- `waits_until_idle`, `queued_requests_keep_it_busy`: both running and queued
  must reach 0. Catches a hook that looks at running requests only.
- `transient_failure`: an HTTP error or timeout under load is retried.
  Treating it as "gone" would abort requests mid-drain.
- `connection_refused`: the one failure that means the server has exited;
  then waiting longer only wastes held replica time.
- `labelled_series_are_summed`: two busy slots count as busy (vLLM labels
  every series); a label value with a space must not break the parsing.
- `float_formats`: `1.0` and `1e+00` must be read as numbers, not compared
  as text.
- `missing_metric_counts_as_busy`: a renamed metric must never read as idle;
  the grace period then ends the drain, and Kubernetes records it.
- `similar_metric_name`: an exact name match, not a prefix match.

## `tests/test_docs_walkthrough.py`

**What it's for.** It enforces the rule this walkthrough lives by: every
non-blank line of every source file appears, in order, in exactly one
`## path` section. Without it, the docs would go stale silently after the
first code change. `scripts/docs_sync.py` (page 8) is its helper for fixing
failures.

### Lines 1–29: which files must be documented

```python
"""The walkthrough in docs/walkthrough/ must cover every line of code, in order.

Each source file has a section in some docs/walkthrough/*.md, headed exactly
`## path/to/file` (path in backticks). Inside that section, the code blocks,
read top to bottom and ignoring blank lines, must reproduce the file's
non-blank lines exactly. So no line can be skipped, reordered or paraphrased.

When you change code, this test fails until the walkthrough is updated, which
keeps the documentation from silently going stale.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs" / "walkthrough"

# Every file that holds code or configuration we wrote.
DOCUMENTED = sorted(
    [p for p in (ROOT / "src").rglob("*.py") if p.stat().st_size > 0]
    + list((ROOT / "scripts").rglob("*.py"))
    + list((ROOT / "tests").glob("*.py"))
    + [ROOT / "configs" / "base.yaml", ROOT / "pyproject.toml"]
)

_SECTION = re.compile(r"^## `([^`]+)`\s*$", re.MULTILINE)
_CODE = re.compile(r"^```[^\n]*\n(.*?)^```\s*$", re.MULTILINE | re.DOTALL)
```

- The file list is found by globbing, so a new file is covered automatically
  and fails until someone documents it. Empty files (`__init__.py`) are
  skipped.
- `_CODE` matches a fenced block. This is why prose examples on these pages
  are indented, not fenced: a fenced example would count as code.

### Lines 32–46: reading the sections

```python
def _sections() -> dict[str, str]:
    """{relative path: markdown text of its section} across all walkthrough files."""
    out: dict[str, str] = {}
    for md in sorted(DOCS.glob("*.md")):
        text = md.read_text()
        heads = list(_SECTION.finditer(text))
        for i, h in enumerate(heads):
            end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
            assert h.group(1) not in out, f"{h.group(1)} documented twice"
            out[h.group(1)] = text[h.end():end]
    return out


def _nonblank(lines) -> list[str]:
    return [line.rstrip() for line in lines if line.strip()]
```

A file documented on two pages fails, so there is always one place to update.

### Lines 49–60: every line, in order

```python
@pytest.mark.parametrize("path", DOCUMENTED, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_line_is_walked_through(path):
    rel = str(path.relative_to(ROOT))
    sections = _sections()
    assert rel in sections, f"no section '## `{rel}`' in docs/walkthrough/*.md"
    documented = _nonblank(line for block in _CODE.findall(sections[rel]) for line in block.splitlines())
    source = _nonblank(path.read_text().splitlines())
    # strict=False: stop at the shorter list; a length mismatch is reported just below.
    for i, (want, got) in enumerate(zip(source, documented, strict=False)):
        assert want == got, f"{rel}: walkthrough differs at non-blank line {i + 1}:\n  code: {want!r}\n  docs: {got!r}"
    assert len(documented) == len(source), (
        f"{rel}: code has {len(source)} non-blank lines, walkthrough shows {len(documented)}")
```

- One test case per file; `ids=` names each case by its path, so
  `pytest -k load_spread` checks one file.
- The failure message shows the first differing line from both sides, which
  is usually enough to find the stale chunk.

### Lines 63–79: heading numbers are right

```python
# "### Lines A–B: title" or "### Line A: title", then the chunk body up to the next ### heading.
_CHUNK = re.compile(r"^### Lines? (\d+)(?:[–-](\d+))?\b.*?\n(.*?)(?=^### |\Z)", re.MULTILINE | re.DOTALL)


@pytest.mark.parametrize("path", DOCUMENTED, ids=lambda p: str(p.relative_to(ROOT)))
def test_line_numbers_in_headings_are_right(path):
    """Each '### Lines A–B' (or '### Line A') heading must label exactly the code shown under it,
    so the numbers can be used to find the lines in an editor."""
    rel = str(path.relative_to(ROOT))
    source = path.read_text().splitlines()
    sections = _sections()
    assert rel in sections, f"no section '## `{rel}`' in docs/walkthrough/*.md"
    for m in _CHUNK.finditer(sections[rel]):
        a = int(m.group(1))
        b = int(m.group(2) or a)
        shown = _nonblank(line for block in _CODE.findall(m.group(3)) for line in block.splitlines())
        assert shown == _nonblank(source[a - 1:b]), f"{rel}: heading 'Lines {a}–{b}' doesn't match its code block"
```

- The `(?=^### |\Z)` lookahead ends a chunk at the next `###` heading
  without consuming it, so the next chunk still matches.
- Without this test, line numbers would drift after every edit above them;
  `docs_sync.py` fixes exactly what this test checks.
- It asserts that the section exists first, so a missing section gives the same
  readable message as the coverage test.
