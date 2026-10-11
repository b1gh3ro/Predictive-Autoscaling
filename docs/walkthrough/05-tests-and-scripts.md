# Tests and reproduction scripts

This page covers the five test files in `tests/` and the two Stage 2 reproduction scripts in `scripts/stage2/`. Read them in this order: `tests/test_stage1.py` (config, metric parsing, stream parsing), `tests/test_stage2_manifests.py` (the generated Kubernetes objects), `tests/test_drain_script.py` (the preStop drain hook, run for real under `sh`), `tests/test_util_and_backend.py` (small helpers), `tests/test_docs_walkthrough.py` (the test that keeps this walkthrough honest), then `scripts/stage2/load_spread.py` and `scripts/stage2/scaledown_inflight.py`, which re-run the Stage 2 experiments recorded in NOTES.md against the live cluster.

A few ideas come up in every test file, so here they are once:

- **Unit test.** A small function that calls one piece of our code with known inputs and checks the output. If the check fails, the test fails, and pytest tells you which line. None of these tests start Docker, kind or llama-server. They exercise the *pure* parts of the code: functions that turn a config into a dict, parse text, or build a shell script. That is why the whole suite runs in about 2 seconds and can run while the cluster is busy. The real server is exercised by `pas smoke` and the Stage 2 scripts instead.
- **pytest discovery.** `uv run pytest -q` looks in `tests/` (set by `testpaths` in `pyproject.toml`), imports every file named `test_*.py`, and runs every function whose name starts with `test_`. You never call the tests yourself. Helper functions such as `_objs` or `metrics` don't start with `test_`, so pytest leaves them alone.
- **`assert`.** `assert condition` does nothing if the condition is true and raises `AssertionError` if it is false. pytest rewrites assert statements so that a failure shows the values on both sides, for example `assert 4 == 8`.
- **Fixtures.** A test that takes a parameter called `tmp_path` or `monkeypatch` isn't called with arguments by you: pytest sees the parameter name and passes in the matching built-in "fixture" (a ready-made helper). Both are explained where they first appear.

## `tests/test_stage1.py`

**What this file is for.** It pins down the Stage 1 plumbing that every later measurement depends on: loading and validating the layered config (`configs/base.yaml` plus override files plus `--set`), parsing Prometheus text from a server's `/metrics` page, mapping llama.cpp metric names to canonical ones, and parsing the server-sent-event (SSE) stream that carries generated tokens. If any of these silently broke, experiments would still run, but with wrong parameters or wrong numbers.

**Where it fits.** It tests `src/pas/config.py` (`load_config`, `deep_merge`, `parse_set`), `src/pas/metrics.py` (`parse_prometheus_text`), `src/pas/backends/__init__.py` (`get_backend`) and `src/pas/backends/base.py` / `src/pas/backends/llamacpp.py` (`canonical_metrics`, `container_spec`, `parse_sse_line`). Run it alone with `uv run pytest -q tests/test_stage1.py`, or one test with `uv run pytest -q tests/test_stage1.py::test_sse_parsing`.

### Lines 1–14: Docstring and imports

```python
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
```

- The docstring says what is tested and, importantly, that nothing here needs Docker or a model. These tests check our own logic, not the server.
- `import pydantic`: needed only to name `pydantic.ValidationError`, the exception the config raises on a bad key.
- `import pytest`: needed for `pytest.raises`. Plain `assert` needs no import.
- `get_backend` turns a config into a backend object (`LlamaCppBackend` for `backend.kind: llamacpp`).
- `Metric` is the enum of canonical, backend-independent metric names (`Metric.WAITING` and so on).
- `deep_merge`, `load_config`, `parse_set` are the three pieces of the config system under test.
- `parse_prometheus_text` is the small parser for a `/metrics` page.
- `PasError` is the exception for user mistakes (`pas/util.py`); one test below expects it.

### Lines 17–20: The base config loads

```python
def test_base_config_loads():
    cfg = load_config()
    assert cfg.backend.kind == "llamacpp"
    assert cfg.request_action.policy == "drain"
```

- `load_config()` with no arguments reads only `configs/base.yaml` and validates it against the pydantic schema in `config.py`.
- The two asserts spot-check values that other code relies on: the backend is llama.cpp, and the default request action is `drain` (the Stage 2 decision that scale-down waits for in-flight requests).
- Bug caught: a broken `base.yaml` (bad YAML, a key the schema doesn't know, a missing required key) or someone flipping the default policy back to `abort` without noticing. Because the schema has no default values (they live only in `base.yaml`), any missing key in the YAML fails here.

### Lines 23–28: --set overrides keep YAML types

```python
def test_set_override_parses_yaml_types():
    cfg = load_config(sets=["backend.params.threads=8", "slo.ttft_ms=500", "experiment.name=x"])
    assert cfg.backend.params["threads"] == 8          # int, not "8"
    assert cfg.backend.params["parallel"] == 4         # sibling keys survive the merge
    assert cfg.slo.ttft_ms == 500
    assert cfg.experiment.name == "x"
```

- `sets=[...]` imitates `--set` on the command line. Each string is turned into a nested dict by `parse_set` and deep-merged on top of `base.yaml`.
- `params["threads"] == 8`: the value is parsed as YAML, so `"8"` becomes the integer `8`. The comment only states the expected type. Why check it here: pydantic would quietly convert `"8"` for typed fields, but `backend.params` is a free-form dict in the main schema, so `cfg.backend.params` keeps whatever `parse_set` produced. This assert therefore checks `parse_set`'s YAML typing directly.
- `params["parallel"] == 4`: the override touched only `backend.params.threads`. A naive merge (`dict.update`) would replace the whole `backend` dict with `{"params": {"threads": 8}}` and lose `parallel`. This line catches that.
- `slo.ttft_ms == 500` and `experiment.name == "x"`: overrides work for several sections at once, and plain words stay strings.

### Lines 31–36: An override file merges on top

```python
def test_override_file_merges(tmp_path):
    f = tmp_path / "o.yaml"
    f.write_text("cluster:\n  max_replicas: 9\n")
    cfg = load_config(files=[f])
    assert cfg.cluster.max_replicas == 9
    assert cfg.cluster.min_replicas == 1
```

- `tmp_path` is a pytest fixture: a fresh, empty temporary directory (a `pathlib.Path`) unique to this test. You can write files into it without touching the repo, and pytest cleans old ones up. It keeps tests independent of each other and of your working tree.
- `tmp_path / "o.yaml"` builds a path; `write_text` writes a two-line YAML override that sets `cluster.max_replicas` to 9.
- `load_config(files=[f])` loads base, then this file on top.
- `max_replicas == 9` proves the file was applied; `min_replicas == 1` proves the rest of `cluster` from `base.yaml` survived (deep merge, not replace).

### Lines 39–42: A typo is an error

```python
def test_typo_is_an_error():
    # A misspelled key must fail loudly instead of being ignored.
    with pytest.raises(pydantic.ValidationError):
        load_config(sets=["slo.ttft_m=100"])
```

- `pytest.raises(X)` is a context manager: the test passes only if the code inside the `with` block raises `X` (or a subclass). If nothing is raised, the test fails with "DID NOT RAISE".
- `slo.ttft_m` (missing the `s`) is not a field of `SloCfg`. Because every schema class inherits `extra="forbid"`, pydantic raises `ValidationError` instead of silently ignoring it.
- Bug caught: someone removing `extra="forbid"`. Then a typo would run a whole experiment with the default SLO while you believe it used 100 ms. That is the "silently ignored setting" the config docstring warns about.

### Lines 45–48: deep_merge doesn't change its inputs

```python
def test_deep_merge_does_not_mutate_inputs():
    a = {"x": {"y": 1}}
    deep_merge(a, {"x": {"z": 2}})
    assert a == {"x": {"y": 1}}
```

- `a` is a nested dict. After merging `{"x": {"z": 2}}` into it, the result would be `{"x": {"y": 1, "z": 2}}`, but `a` itself must still equal the original.
- Why it matters: `deep_merge` uses `copy.deepcopy`. Without the copy, the inner dict `a["x"]` would be modified in place, and since nested dicts are shared by reference, one config load could leak overrides into another (for example into a cached copy of the base config).
- The return value is ignored on purpose: this test is only about side effects.

### Lines 51–53: --set needs an equals sign

```python
def test_parse_set_requires_equals():
    with pytest.raises(PasError):   # a user error: clean message, no traceback
        parse_set("a.b")
```

- `parse_set("a.b")` has no `=`, so there is no value. `parse_set` raises `PasError` with a helpful message instead of guessing (for example treating it as `a.b=None`). `PasError` rather than a plain `ValueError` because it is the user's typo: `pas` then prints a one-line `error: ...` instead of a traceback (see `test_cli_reports_user_errors_without_traceback`).

### Lines 56–67: Prometheus text parsing

```python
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
```

- `text` is a fake `/metrics` page built from adjacent string literals (Python joins them into one string). It mixes the cases the parser must handle:
  - `# HELP` and `# TYPE` comment lines, which must be skipped.
  - An unlabelled sample (`llamacpp:requests_deferred 3`), llama.cpp style.
  - Two labelled samples of the same metric (`{model_name="a"}` and `{model_name="b"}`), vLLM style. Single quotes are used for these Python strings because the text contains double quotes.
  - A malformed line with no value, which must be ignored, not crash the parser. (The parser's regex requires whitespace and a value after the name, so this line doesn't match and is skipped.)
- `s["llamacpp:requests_deferred"] == 3`: the simple case works.
- `s["vllm:num_requests_waiting"] == 3`: the labelled series are summed (2 + 1). Bug caught: a parser that keeps only the last sample (would give 1) or chokes on `{...}`.

### Lines 70–76: Canonical metrics and the container spec

```python
def test_llamacpp_canonical_metrics_and_spec():
    b = get_backend(load_config())
    canon = b.canonical_metrics({"llamacpp:requests_deferred": 5, "llamacpp:requests_processing": 2})
    assert canon[Metric.WAITING] == 5 and canon[Metric.RUNNING] == 2
    assert Metric.KV_USAGE not in canon   # not exposed: absent, not zero
    args = b.container_spec().args
    assert "--metrics" in args and "--no-cache-prompt" in args
```

- `canonical_metrics` translates server-specific names into canonical `Metric` keys using the backend's `metric_map`.
- Line 73 checks both translations: `requests_deferred` is the queue (`WAITING`), `requests_processing` is the batch (`RUNNING`). Swapping them in `metric_map` would make an autoscaler react to the wrong signal.
- `Metric.KV_USAGE not in canon`: llama.cpp b11382 has no KV-usage gauge (NOTES.md, Stage 1). The rule is "absent, not zero". A 0 would tell a controller "the KV cache is empty", which is a lie; a missing key forces the consumer to handle "unknown".
- `container_spec().args` is the llama-server command line. `--metrics` must be present or `/metrics` doesn't exist and Prometheus records nothing. `--no-cache-prompt` must be present because `base.yaml` sets `cache_prompt: false`; without it synthetic prompts would get artificial prefix-cache hits.

### Lines 79–91: Parsing the token stream (SSE)

```python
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
```

- SSE (server-sent events) is how a streaming completion arrives: one line per event, each starting with `data: ` followed by JSON. `parse_sse_line` turns one line into a `StreamChunk`.
- Lines 81–82: a normal token chunk. `is_token` must be true and `text` must be `"Hi"`.
- Lines 83–84: a chunk with empty text but no `finish_reason` is still a token. A token can be part of a multi-byte UTF-8 character (for example half an emoji), so its text is `""`. If such chunks were not counted, TTFT could be measured from the wrong chunk.
- Lines 85–87: the closing chunk. It has `finish_reason: "length"` (stopped because `max_tokens` was reached) and a `usage` block with token counts. It is *not* a token, and `completion_tokens` must be read from it (20). TPOT is computed from this count, not from counting chunks.
- Lines 88–89: vLLM may put the last token and `finish_reason` in the same chunk. Non-empty text plus a finish reason must still count as a token, or the last token would be lost.
- Line 90: `data: [DONE]` is the end-of-stream marker; it must set `done`.
- Line 91: SSE lines starting with `:` are comments (servers send them as keep-alives). They must return `None` so the client skips them.

### Design notes

- Every test calls `load_config()` with the real `base.yaml`, not a hand-written fake config. So these tests also break if `base.yaml` and the schema disagree, which is what you want.
- The tests check behavior at the edges (typos, labels, empty text, keep-alives) because those are where silent errors hide. The happy path is also covered every time you run `pas smoke`.
- One honest limitation: the SSE test uses hand-written lines. If a future llama.cpp build changes its stream format, these tests still pass; only `pas smoke` against the real server would notice.

## `tests/test_stage2_manifests.py`

**What this file is for.** In Stage 2 all Kubernetes YAML is generated by Python from the config. This file checks the generated objects without applying them to a cluster. Its main target is the classic silent Kubernetes failure: labels that don't match. A Service whose selector matches no pod gives "connection refused" with no error anywhere, and a PodMonitor that matches nothing just records no data. It also checks resources, scrape intervals, the drain hook, the Grafana dashboard and the "cluster drift" check.

**Where it fits.** It tests `src/pas/deploy/manifests.py` (`llm_manifests`, `kind_config`), `src/pas/deploy/monitoring.py` (`helm_values`, `dashboard`, `dashboard_configmap`) and `src/pas/deploy/cluster.py` (`cluster_drift`), using the backend from `src/pas/backends/`. Run with `uv run pytest -q tests/test_stage2_manifests.py`. To see what the tested objects look like, `uv run pas cluster render` prints the generated YAML (it only prints, it changes nothing).

### Lines 1–15: Docstring and imports

```python
"""Stage 2 tests: generated Kubernetes objects.

A common silent Kubernetes failure is a label mismatch. A Service whose
selector matches no pods gives "connection refused" with no error anywhere,
and a PodMonitor that matches no pods simply records no data. These tests
guard against that, and check that the cluster container matches the local
docker one.
"""

import json

from pas.backends import get_backend
from pas.config import load_config
from pas.deploy.manifests import kind_config, llm_manifests
from pas.deploy.monitoring import dashboard, dashboard_configmap, helm_values
```

- The docstring explains the label-mismatch problem: Kubernetes connects objects by label selectors, not by names, and a mismatch is not an error, just silence. It also mentions the check that the cluster container equals the local docker one.
- `json` is used to check that the dashboard is valid JSON and to build a fake `docker inspect` output.
- `kind_config` builds the kind cluster definition; `llm_manifests` builds the list `[Namespace, Deployment, Service, PodMonitor]`.
- `dashboard`, `dashboard_configmap`, `helm_values` come from the monitoring module (Grafana dashboard and Helm chart values).

### Lines 18–19: Helper: objects by kind

```python
def _objs(cfg):
    return {o["kind"]: o for o in llm_manifests(cfg)}
```

- `llm_manifests(cfg)` returns a list of dicts. This dict comprehension turns it into `{"Namespace": ..., "Deployment": ..., ...}` keyed by each object's `kind`, so tests can write `o["Service"]`. That works because each kind appears once.
- The leading underscore marks it as a helper; pytest only runs names that start with `test_`.

### Lines 22–28: Every selector matches the pod labels

```python
def test_selectors_match_pod_labels():
    o = _objs(load_config())
    pod_labels = o["Deployment"]["spec"]["template"]["metadata"]["labels"]
    for sel in (o["Deployment"]["spec"]["selector"]["matchLabels"],
                o["Service"]["spec"]["selector"],
                o["PodMonitor"]["spec"]["selector"]["matchLabels"]):
        assert sel.items() <= pod_labels.items()
```

- `pod_labels` are the labels each pod gets from the Deployment's pod template (`app`, `backend`, `model`).
- The loop goes over the three selectors that must find those pods: the Deployment's own `matchLabels` (which pods it manages), the Service's `selector` (which pods get traffic), and the PodMonitor's `matchLabels` (which pods Prometheus scrapes).
- `sel.items() <= pod_labels.items()`: `dict.items()` returns a set-like view of `(key, value)` pairs, and `<=` on sets means "is a subset of". So this says "every label the selector requires is present on the pod, with the same value". A selector may require fewer labels than the pod has (here it requires only `app`), which is exactly how Kubernetes matching works.
- Bug caught: renaming the `app` label in one place but not the others, or a value mismatch like `llm-server` vs `llm_server`.

### Lines 31–36: The cluster container is the backend's container

```python
def test_container_matches_backend_spec():
    cfg = load_config()
    spec = get_backend(cfg).container_spec()
    c = _objs(cfg)["Deployment"]["spec"]["template"]["spec"]["containers"][0]
    assert c["image"] == spec.image and c["args"] == spec.args
    assert c["readinessProbe"]["httpGet"]["path"] == spec.health_path
```

- `spec` is the backend's `ContainerSpec`, the same object `pas serve` uses for `docker run`.
- `c` is the first (only) container in the Deployment's pod template.
- Image and arguments must be identical, and the readiness probe must hit the backend's health path (`/health`).
- Bug caught: someone hardcoding flags in the manifest. Then laptop-docker measurements (Stage 1) and cluster measurements (Stage 2+) would quietly run different servers. The readiness check matters because a wrong path would leave pods never ready, or (worse, with a path that always returns 200) ready before the model is loaded.

### Lines 39–44: Guaranteed QoS and config-driven resources

```python
def test_guaranteed_qos_and_config_driven_resources():
    cfg = load_config(sets=["hardware.cpus_per_replica=2", "cluster.initial_replicas=3"])
    dep = _objs(cfg)["Deployment"]
    res = dep["spec"]["template"]["spec"]["containers"][0]["resources"]
    assert res["requests"] == res["limits"] == {"cpu": "2", "memory": "1Gi"}
    assert dep["spec"]["replicas"] == 3
```

- Overrides set 2 CPUs per replica and 3 initial replicas.
- `res["requests"] == res["limits"] == {...}` is a chained comparison: both must equal the dict. Requests equal to limits gives the pod Kubernetes' "Guaranteed" quality-of-service class, so the scheduler reserves exactly that CPU, making CPUs a hard capacity limit like GPUs on a real node.
- `"cpu": "2"`: the float `2.0` from the config is formatted with `:g`, giving `"2"` rather than `"2.0"`. `"memory": "1Gi"` comes from `base.yaml`.
- `replicas == 3` proves `cluster.initial_replicas` flows into the Deployment.
- Bug caught: hardcoded resources, or requests != limits (which would silently drop the pod to the "Burstable" class and let it use spare CPU, making capacity measurements meaningless).

### Lines 47–50: The scrape interval reaches both scrapers

```python
def test_scrape_interval_flows_to_podmonitor_and_ksm():
    cfg = load_config(sets=["cluster.scrape_interval_s=2"])
    assert _objs(cfg)["PodMonitor"]["spec"]["podMetricsEndpoints"][0]["interval"] == "2s"
    assert helm_values(cfg)["kube-state-metrics"]["prometheus"]["monitor"]["interval"] == "2s"
```

- With `scrape_interval_s=2`, the PodMonitor (model-server metrics) and kube-state-metrics (Kubernetes state such as replica counts) must both be scraped every `"2s"`.
- Why it matters: if the two used different intervals, comparing "tokens per second" with "replicas" in time would mix data of different freshness. And since Prometheus's freshness bounds what any autoscaler sees, the interval has to be exactly what the config says.

### Lines 53–55: The namespace comes first

```python
def test_namespace_applies_first():
    # kubectl apply processes objects in order; the namespace must exist first.
    assert llm_manifests(load_config())[0]["kind"] == "Namespace"
```

- `kubectl apply` creates objects in list order. Creating a Deployment in the `llm` namespace before the namespace exists fails. The comment says this; the assert checks that element 0 is the `Namespace`.

### Lines 58–61: kind mounts the models and binds to localhost

```python
def test_kind_mounts_models_and_binds_localhost_only():
    node = kind_config(load_config())["nodes"][0]
    assert node["extraMounts"][0]["hostPath"].endswith("data/models")
    assert all(m["listenAddress"] == "127.0.0.1" for m in node["extraPortMappings"])
```

- `node` is the single kind node definition.
- The first extra mount's host path must end with `data/models`: the model weights on the laptop are visible inside the node, so pods load them without downloading.
- `all(...)` is true only if every port mapping listens on `127.0.0.1`. That keeps the LLM server, Prometheus and Grafana reachable only from this laptop, not from other machines on the same Wi-Fi. Bug caught: a mapping that drops `listenAddress` (kind's default is to listen on all interfaces).

### Lines 64–68: The dashboard is valid JSON and namespace-scoped

```python
def test_dashboard_is_valid_json_and_scoped_to_namespace():
    cfg = load_config(sets=["cluster.namespace=foo"])
    json.loads(dashboard_configmap(cfg)["data"]["pas-llm-serving.json"])
    exprs = [t["expr"] for p in dashboard(cfg)["panels"] for t in p.get("targets", [])]
    assert exprs and all('namespace="foo"' in e for e in exprs)
```

- The namespace is overridden to `foo` so the test can see it flow through.
- `json.loads(...)` on the ConfigMap's dashboard text: if the JSON is invalid, it raises and the test fails. This is a JSON round-trip check: we generated the text with `json.dumps`, and reading it back proves Grafana will be able to read it too.
- `exprs` collects every PromQL expression from every panel. `p.get("targets", [])` handles panels without queries (row headers).
- `exprs and all(...)`: every query must filter on `namespace="foo"`. The `exprs and` part matters: `all([])` is `True` ("vacuous truth"), so without it, a dashboard with no queries at all would pass.
- Bug caught: a panel that forgets the namespace filter and mixes in metrics from other namespaces (for example Prometheus's own pods).

### Lines 71–72: Helper: the pod spec

```python
def _container(cfg):
    return _objs(cfg)["Deployment"]["spec"]["template"]["spec"]
```

- Returns the pod template's `spec` (containers, grace period, volumes). Despite its name it returns the whole pod spec, not one container; the tests below use `pod["containers"][0]` to reach the container.

### Lines 75–80: Drain adds a preStop hook and grace period

```python
def test_drain_adds_prestop_hook_and_grace_period():
    pod = _container(load_config(sets=["request_action.params.drain_timeout_s=123"]))
    assert pod["terminationGracePeriodSeconds"] == 123
    script = pod["containers"][0]["lifecycle"]["preStop"]["exec"]["command"][-1]
    # Waits on the backend's running AND queued metrics.
    assert "llamacpp:requests_processing" in script and "llamacpp:requests_deferred" in script
```

- With `drain_timeout_s=123`, the pod's `terminationGracePeriodSeconds` must be 123: Kubernetes waits that long (hook plus shutdown) before SIGKILL.
- `script` digs out the preStop hook's command, which is `["sh", "-c", script]`; `[-1]` takes the script text.
- The script must mention both the running and the queued metric names. Bug caught: a drain that only waits for running requests would stop a pod while requests still sit in its queue. (Whether the script actually *behaves* correctly is tested by running it in `tests/test_drain_script.py`.)

### Lines 83–85: Abort has no hook

```python
def test_abort_has_no_hook():
    pod = _container(load_config(sets=["request_action.policy=abort"]))
    assert "lifecycle" not in pod["containers"][0]
```

- With `request_action.policy=abort`, the container must have no `lifecycle` key at all. That reproduces Kubernetes' default (SIGTERM immediately, SIGKILL after 30 s), which is the baseline the drain is compared against in NOTES.md.

### Lines 88–91: Unimplemented actions fail loudly

```python
def test_unimplemented_action_fails_loudly():
    import pytest
    with pytest.raises(NotImplementedError):
        llm_manifests(load_config(sets=["request_action.policy=migrate"]))
```

- `pytest` is imported inside the function. This works the same as a top-level import; it is just a small inconsistency in style (the file has no top-level `import pytest`).
- `migrate` is planned for later months but not implemented. Asking for it must raise `NotImplementedError` instead of quietly falling back to `abort` or `drain`, which would label a run with a policy it didn't use.

### Lines 94–112: Cluster drift detection, with a faked docker

```python
def test_cluster_drift_detects_unmapped_port(monkeypatch):
    import subprocess

    from pas.deploy import cluster

    cfg = load_config()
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

- `monkeypatch` is a pytest fixture that temporarily replaces an attribute (a function, a variable, an environment variable) and automatically restores it after the test. Here it lets us test `cluster_drift` without Docker.
- `subprocess` and `cluster` are imported inside the test because only this test needs them.
- `node` is what the config wants. `inspect` is a hand-built imitation of `docker inspect` output for a node that matches the config exactly: `PortBindings` keyed like `"30080/tcp"`, each with `HostIp`/`HostPort` (Docker reports ports as strings, hence `str(...)`); `Mounts` with `Source`/`Destination`; and an image name. The node image isn't checked here because `base.yaml` has `node_image: null`.
- `subprocess.CompletedProcess([], 0, stdout=..., stderr="")` builds the object `subprocess.run` would return: exit code 0 and the JSON text on stdout.
- `monkeypatch.setattr(cluster, "run", lambda *a, **k: fake)`: replace the name `run` *inside the `cluster` module* with a function that accepts any arguments and returns `fake`. This detail matters: `cluster.py` did `from pas.util import run`, which copies the name into `cluster`'s namespace. Patching `pas.util.run` would not affect it; you patch the name where it is looked up.
- `cluster_drift(cfg) == []`: a matching cluster reports no problems (no false alarms).
- Then a config with `grafana_host_port=3001` is compared against the same fake cluster (still bound to 3000). Exactly one problem must be reported, and it must mention 3001.
- Bug caught: `cluster up` silently keeping old port mappings (kind can't change them on an existing cluster) and printing a URL that doesn't work. This was finding 6 of the Stage 2 code review in NOTES.md.

### Lines 115–120: The dashboard uses the backend's metric names

```python
def test_dashboard_uses_backend_metric_names():
    # The dashboard must not hardcode server-specific names: it reads metric_map.
    cfg = load_config()
    exprs = " ".join(t["expr"] for p in dashboard(cfg)["panels"] for t in p.get("targets", []))
    for name in get_backend(cfg).metric_map.values():
        assert name in exprs
```

- `exprs` here is one long string of all queries joined by spaces.
- For every server-specific name in the backend's `metric_map` (the four llama.cpp metrics), the name must appear somewhere in the dashboard.
- Bug caught: a dashboard with hardcoded `llamacpp:...` names in some panels and missing others. With the names coming from `metric_map`, a vLLM backend in Phase 2 gets a working dashboard without edits.

### Design notes

- These tests check *generated data*, not a running cluster. They are fast and safe, but they can't prove Kubernetes accepts the objects; `pas cluster up` does that. The two kinds of checking complement each other.
- Each test changes one config value with `sets=[...]` and checks that it reaches the right place. That pattern ("config flows through") catches hardcoded values, which are the main way a generated manifest drifts from the config.
- `monkeypatch` on `cluster.run` is the one place the tests fake something external. It fakes `docker inspect`'s *output*, not our logic, so `cluster_drift`'s real parsing code still runs.

## `tests/test_drain_script.py`

**What this file is for.** The drain preStop hook is a shell script that decides when a pod may be stopped. If it says "idle" too early, in-flight requests are cut off while the run is labelled "drain", which corrupts the scale-down measurements without any error. The Stage 2 code review (NOTES.md, findings 1 and 2) found exactly such bugs: any curl failure was treated as "server gone", and a missing or labelled metric read as 0 = idle. This file runs the real generated script under `sh` against a fake `curl` that replays scripted `/metrics` responses, so every fail-safe rule is checked by execution, not by reading.

**Where it fits.** It tests `ModelServerBackend.drain_script` in `src/pas/backends/base.py`, with the metric names from `src/pas/backends/llamacpp.py`. The script goes into the Deployment via `src/pas/deploy/manifests.py`. Run with `uv run pytest -q tests/test_drain_script.py`. It needs `sh`, `awk`, `sort`, `head`, `tail` and `ls`, which every Linux machine has. To see the script being tested: `uv run python -c "from pas.backends import get_backend; from pas.config import load_config; print(get_backend(load_config()).drain_script(settle_s=0, poll_s=0.01))"`.

How the script works, in short: it loops forever; each round it runs `curl -sf -m 5 localhost:8080/metrics` and stores the exit code in `rc`. Exit code 7 (connection refused) means the server is gone, so the script exits. Exit code 0 means it got a page: it sums the running and queued metrics with `awk`, and exits only if both exist and both are 0. Anything else (HTTP error, timeout) is retried after `poll_s` seconds.

### Lines 1–7: Docstring

```python
"""Run the generated preStop drain script under `sh` against scripted /metrics responses.

The drain hook decides when a replica may be stopped. If it says "idle" too
early, in-flight requests are aborted while the run is labelled "drain",
which silently corrupts scale-down measurements. So its behavior is tested by
executing it, with a fake `curl` on PATH that replays a sequence of responses.
"""
```

- Explains why this hook deserves real execution tests: an early "idle" silently turns a drain into an abort. It also describes the technique: a fake `curl` on `PATH` replaying a sequence of responses.

### Lines 9–17: Imports

```python
import os
import stat
import subprocess
import textwrap

import pytest

from pas.backends import get_backend
from pas.config import load_config
```

- `os`: to copy the current environment variables (`os.environ`) and extend them.
- `stat`: constants for file permission bits (`stat.S_IEXEC`, "executable by owner").
- `subprocess`: to run `sh` as a child process, with a timeout.
- `textwrap`: `dedent` strips the common indentation from the fake curl script so it can be indented nicely in the Python source.
- `pytest`: for `@pytest.mark.parametrize`.
- `get_backend`, `load_config`: to build the real drain script exactly as the cluster gets it.

### Line 19: The two metric names

```python
RUN, WAIT = "llamacpp:requests_processing", "llamacpp:requests_deferred"
```

- Tuple unpacking assigns two constants at once: `RUN` is llama.cpp's running-requests gauge, `WAIT` its queue gauge. These are the values of `metric_map[Metric.RUNNING]` and `metric_map[Metric.WAITING]` for llama.cpp.

### Lines 21–27: The fake curl

```python
FAKE_CURL = textwrap.dedent("""\
    #!/bin/sh
    # Each call serves the next step file; the last step repeats forever.
    n=$(cat "$FAKE/polls"); n=$((n + 1)); echo "$n" > "$FAKE/polls"
    f="$FAKE/step$n"; [ -f "$f" ] || f=$(ls "$FAKE"/step* | sort -V | tail -1)
    rc=$(head -1 "$f"); tail -n +2 "$f"; exit "$rc"
    """)
```

- This is a tiny shell program that pretends to be `curl`. The test writes it to a file named `curl` and puts its folder first on `PATH`.
- `"""\`: the backslash right after the opening quotes stops the string from starting with a newline. That matters because a shebang only works on the very first line of the file.
- `#!/bin/sh` is the shebang: when a file is executed, the kernel reads this first line to know which interpreter to run it with.
- Line 24: `$FAKE` is an environment variable (set by the test) pointing to the test's temp directory. The script reads the call counter from `$FAKE/polls`, adds 1 with shell arithmetic `$((n + 1))`, and writes it back. So each call to `curl` knows it is call number `n`, and the test can read afterwards how many times the drain script polled.
- Line 25: the response for call `n` is the file `step<n>`. `[ -f "$f" ] || ...` means "if that file doesn't exist, then...": use the last step file. `ls ... | sort -V | tail -1` picks the highest-numbered one. `sort -V` is "version sort", which compares the numbers inside names numerically, so `step10` comes after `step9`. Plain `sort` is alphabetical and would put `step10` before `step2`. Result: the last step repeats forever, as the comment says.
- Line 26: each step file has the exit code on line 1 and the response body after it. `head -1` reads the code into `rc`; `tail -n +2` prints from line 2 to the end (the body) on stdout, which the drain script captures as `m`; `exit "$rc"` returns that code, which the drain script reads as `$?`.
- The fake ignores its arguments (`-sf -m 5 localhost:8080/metrics`). It only has to produce the right output and exit code.

### Lines 30–36: Building a fake /metrics page

```python
def metrics(running, waiting, labels=""):
    lines = []
    if running is not None:
        lines.append(f"{RUN}{labels} {running}")
    if waiting is not None:
        lines.append(f"{WAIT}{labels} {waiting}")
    return "# TYPE x gauge\n" + "\n".join(lines) + "\n"
```

- `metrics(running, waiting, labels="")` returns the text a server's `/metrics` page would contain.
- Passing `None` for one of them leaves that line out entirely, to simulate a missing (for example renamed) metric.
- `labels` is appended right after the name, for example `{model_name="a b"}`, to simulate vLLM-style labelled series.
- The returned text starts with a `# TYPE` comment line (which the script must skip) and ends with a newline, like a real page.

### Lines 39–54: Running the drain script against a scenario

```python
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

- The docstring defines the contract: `steps` is a list of `(curl exit code, body)`; the function returns the script's exit code (or `None` if it was still running at the timeout) and how many times it polled.
- Lines 41–42: `enumerate(steps, 1)` numbers the steps from 1. Each is written to `step1`, `step2`, ... as "exit code, newline, body".
- Line 43: the poll counter starts at 0.
- Lines 44–46: create `tmp_path/bin/curl` and write the fake script into it. `curl.parent.mkdir()` creates the `bin` folder first.
- Line 47: make it executable. `curl.stat().st_mode` is the current permission bits; `| stat.S_IEXEC` adds "owner may execute" without removing the others. Without this, `sh` would skip the non-executable file while searching `PATH` and run the real `/usr/bin/curl` instead (checked with dash, the laptop's `sh`). That gets "connection refused" (exit 7) on `localhost:8080`, so the drain script would exit at once and the tests would be checking the real network, not the scripted responses.
- Line 48: build the real drain script, but with `settle_s=0` (skip the initial 3 s pause that waits for kube-proxy) and `poll_s=0.01` (poll every 10 ms instead of every second), so tests take milliseconds.
- Line 49: the child's environment. `{**os.environ, ...}` copies all current variables and overrides two. `PATH` gets our `bin` folder *in front*: when a program name like `curl` is run, the shell searches the `PATH` folders left to right and runs the first match, so our fake shadows the real `/usr/bin/curl`. `FAKE` tells the fake where its step files are.
- Lines 50–53: run `sh -c script` (the same way Kubernetes runs the hook). `timeout=timeout` makes `subprocess.run` kill the child and raise `TimeoutExpired` if it runs too long; we catch that and record `None`, meaning "still waiting". A drain script that hangs is a legitimate outcome in one test, so a timeout isn't an error here.
- Line 54: read the final poll count from the file.

### Lines 57–59: Scenario: waits until idle

```python
def test_waits_until_idle(tmp_path):
    rc, polls = run_drain(tmp_path, [(0, metrics(2, 1)), (0, metrics(1, 0)), (0, metrics(0, 0))])
    assert (rc, polls) == (0, 3)
```

- Simulates a pod finishing its work: poll 1 sees 2 running and 1 queued, poll 2 sees 1 running, poll 3 sees 0 and 0.
- `(rc, polls) == (0, 3)`: compares two tuples at once. The script must exit successfully, and on exactly the third poll, not earlier.
- Bug caught: a script that exits as soon as the numbers go down, or on the first successful response.

### Lines 62–64: Scenario: queued requests keep it busy

```python
def test_queued_requests_keep_it_busy(tmp_path):
    rc, polls = run_drain(tmp_path, [(0, metrics(0, 1)), (0, metrics(0, 0))])
    assert (rc, polls) == (0, 2)
```

- Nothing is running, but one request is queued (it will start as soon as a slot frees up, which here means "now"). The pod is not idle. Only the second poll (0, 0) may end the drain.
- Bug caught: a drain that checks only the running gauge. It would stop the pod with a request still in its queue.

### Lines 67–70: Scenario: transient failures are retried

```python
def test_transient_failure_does_not_end_drain(tmp_path):
    # HTTP error (22) and timeout (28) mid-drain must be retried, not treated as "gone".
    rc, polls = run_drain(tmp_path, [(0, metrics(2, 0)), (22, ""), (28, ""), (0, metrics(1, 0)), (0, metrics(0, 0))])
    assert (rc, polls) == (0, 5)
```

- The sequence: busy, then curl exit 22 (curl's code for an HTTP error status, reported because of `-f`), then exit 28 (curl's timeout, from `-m 5`), then busy, then idle.
- The script must survive both failures and exit only on poll 5.
- Bug caught: Stage 2 review finding 1. The old script treated *any* curl failure as "server gone" and exited, so a slow `/metrics` response under load would end the drain early and abort the requests.

### Lines 73–75: Scenario: connection refused means the server is gone

```python
def test_connection_refused_means_server_gone(tmp_path):
    rc, polls = run_drain(tmp_path, [(0, metrics(2, 0)), (7, "")])
    assert (rc, polls) == (0, 2)
```

- Busy, then curl exit 7 (connection refused: nothing is listening on the port). That means llama-server has already exited, so there is nothing left to wait for. The script must exit 0 on poll 2 instead of polling forever.

### Lines 78–81: Scenario: labelled series are summed

```python
def test_labelled_series_are_summed(tmp_path):
    body_busy = f'{RUN}{{slot="0"}} 1\n{RUN}{{slot="1"}} 1\n{WAIT}{{model_name="a b"}} 0\n'
    rc, polls = run_drain(tmp_path, [(0, body_busy), (0, metrics(0, 0, labels='{model_name="a b"}'))])
    assert (rc, polls) == (0, 2)
```

- `body_busy` is written by hand: two running series with different `slot` labels (1 each, so 2 in total) and a queue series whose label value contains a space (`"a b"`). In an f-string, `{{` and `}}` produce literal braces.
- Then an idle page where every line carries the label `{model_name="a b"}`.
- Expected: busy on poll 1, idle on poll 2.
- Bugs caught (Stage 2 review finding 2): reading only one labelled sample, failing to recognize `name{...}` as `name`, or splitting on spaces and reading `b"}` as the value. The space inside the label value is the nasty case: the awk code removes the whole `{...}` block before splitting.

### Lines 84–87: Scenario: float formats (parametrized)

```python
@pytest.mark.parametrize("busy,idle", [("1.0", "0.0"), ("1e+00", "0e+00")])
def test_float_formats(tmp_path, busy, idle):
    rc, polls = run_drain(tmp_path, [(0, metrics(busy, idle)), (0, metrics(idle, idle))])
    assert (rc, polls) == (0, 2)
```

- `@pytest.mark.parametrize("busy,idle", [...])` runs this one test function once per tuple, passing the values as the `busy` and `idle` arguments. pytest names the cases from the values: `test_float_formats[1.0-0.0]` and `test_float_formats[1e+00-0e+00]` (you can set custom names with `ids=`, as `tests/test_docs_walkthrough.py` does).
- Some servers print gauges as `1.0` or in scientific notation `1e+00`. The shell's `[ "$r" -eq 0 ]` only understands integers, so the awk code converts the sum with `int(...)` first.
- Bug caught: a script that passed `0.0` straight to `-eq`. The comparison would error, the pod would never look idle, and every drain would end in the grace-period kill.

### Lines 90–94: Scenario: a missing metric counts as busy

```python
def test_missing_metric_counts_as_busy(tmp_path):
    # A renamed metric must never look idle: the script keeps waiting (the
    # Kubernetes grace period is what eventually stops it, visibly).
    rc, polls = run_drain(tmp_path, [(0, metrics(None, 0))], timeout=1.0)
    assert rc is None and polls > 5
```

- The page has the queue metric (0) but no running metric at all, forever (the single step repeats).
- The correct behavior is to keep waiting. In a real pod, the Kubernetes grace period then kills it, which shows up in events, so the problem is visible. Reading "missing" as 0 would mean "idle" and a silent abort.
- `timeout=1.0` gives it one second; `rc is None` proves it was still running when killed; `polls > 5` proves it was actively polling, not stuck on something else.
- Bug caught: Stage 2 review finding 2 ("drain failed open"). If a new llama.cpp build renamed its metric, the old script would have declared every pod idle immediately.

### Lines 97–101: Scenario: a similar metric name is not confused

```python
def test_similar_metric_name_is_not_confused(tmp_path):
    # "..._processing_total" must not be read as "..._processing".
    body = f"{RUN}_total 0\n{RUN} 3\n{WAIT} 0\n"
    rc, polls = run_drain(tmp_path, [(0, body), (0, metrics(0, 0))])
    assert (rc, polls) == (0, 2)
```

- The page contains `llamacpp:requests_processing_total 0` *before* the real `llamacpp:requests_processing 3`.
- A sloppy match (`grep` for the name as a prefix, or "first line that starts with the name") would read the `_total` line's 0 and call the pod idle on poll 1. The awk code compares the full name exactly, so poll 1 is busy (3 running) and poll 2 is idle.

### Design notes

- Why not just read the script and trust it? Shell quoting, `awk` regexes and exit codes are easy to get subtly wrong, and the bugs found in review were all of the "looks fine, behaves wrong" kind. Executing the real generated script is the only convincing check.
- Faking `curl` via `PATH` means the script under test is byte-for-byte what Kubernetes runs; only the outside world (the HTTP call) is replaced. This is the same principle as the `monkeypatch` in `tests/test_stage2_manifests.py`: fake the boundary, run the real logic.
- Every assertion checks the poll count too, not just the exit code. An exit code 0 alone can't tell a correct drain from one that quit on the first poll.
- Limitation: the tests run with the laptop's `awk` (gawk). The container image uses mawk; NOTES.md records that this was checked by hand inside the image, but no automated test covers it.

## `tests/test_util_and_backend.py`

**What this file is for.** It tests the shared helpers in `src/pas/util.py` (the `wait_until` polling loop and the `PasError` user-error type) and the validation of backend-specific parameters. `wait_until` is used everywhere something must become true eventually (a server becoming healthy, pods being scraped), so its retry and timeout rules must be exact.

**Where it fits.** It covers `src/pas/util.py` (`wait_until`, `PasError`), `src/pas/config.py` (`load_config`, `ModelCfg.require_local_path`), `src/pas/backends/__init__.py` (`get_backend`) and `src/pas/backends/llamacpp.py` (`LlamaCppParams`, `max_concurrency`, `container_spec`). Run with `uv run pytest -q tests/test_util_and_backend.py`.

### Lines 1–8: Docstring and imports

```python
"""Shared helpers (pas.util) and backend parameter validation."""

import pydantic
import pytest

from pas.backends import get_backend
from pas.config import load_config
from pas.util import PasError, wait_until
```

- One-line docstring naming the two topics.
- `pydantic` for `pydantic.ValidationError`, `pytest` for `pytest.raises`.
- `PasError` is the "expected failure with a message for the user" exception (printed without a traceback by `pas`); `wait_until` is the polling helper.

### Lines 11–13: wait_until succeeds after retries

```python
def test_wait_until_succeeds_after_retries():
    calls = iter([False, False, True])
    assert wait_until(lambda: next(calls), timeout_s=5, interval_s=0)
```

- `iter([False, False, True])` makes an iterator; each `next(calls)` returns the next value. So the check function returns False, False, then True.
- `interval_s=0` means no sleeping between tries, so the test is instant.
- `wait_until` must return True. Bug caught: a loop that gives up after the first False, or ignores the result of later calls.

### Lines 16–17: wait_until times out

```python
def test_wait_until_times_out():
    assert not wait_until(lambda: False, timeout_s=0.05, interval_s=0.01)
```

- A check that is never true, with a 50 ms timeout and 10 ms interval. `wait_until` must return False (not raise, not loop forever). If it looped forever, the test would hang, which is also a visible failure.

### Lines 20–31: Only listed exceptions are retried

```python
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
```

- `state = {"n": 0}` is a mutable counter the inner function can change (a dict, so `flaky` can modify it without a `nonlocal` statement).
- `flaky` raises `ConnectionError` on calls 1 and 2 and returns True on call 3, like a server that isn't listening yet.
- Line 29: with `retry_on=(ConnectionError,)`, those errors count as "not yet", and `wait_until` returns True on the third call.
- Lines 30–31: `1 / 0` raises `ZeroDivisionError`, which is not in `retry_on`. It must propagate out of `wait_until` instead of being swallowed. The comment says it.
- Bug caught: a `wait_until` that catches *every* exception. Then a real bug (a typo in a URL, a `KeyError` in parsing) would look like "server not ready yet" and you would wait the full timeout with no clue why.

### Lines 34–36: A backend-param typo fails at load time

```python
def test_backend_params_typo_is_rejected_at_load():
    with pytest.raises(pydantic.ValidationError):
        load_config(sets=["backend.params.thread=8"])
```

- `backend.params` is a free-form dict in the main schema (each backend has its own knobs). `load_config` then validates it against the chosen backend's schema, `LlamaCppParams`, which forbids unknown keys.
- `thread` (missing the `s`) must raise `ValidationError` during `load_config`, not later when a pod starts with the default thread count.

### Lines 39–42: Backend params are typed and reach the command line

```python
def test_backend_params_are_typed():
    b = get_backend(load_config(sets=["backend.params.parallel=6"]))
    assert b.params.parallel == 6 and b.max_concurrency == 6
    assert "-np" in (args := b.container_spec().args) and args[args.index("-np") + 1] == "6"
```

- With `parallel=6`, `b.params.parallel` is the integer 6 (a typed attribute, not a dict lookup), and `max_concurrency` (the batch limit other code uses) is 6.
- Line 42 uses the walrus operator `:=`, which assigns and returns a value in one expression: `args` is set to the container arguments, then checked. `"-np" in args` checks the flag is present; `args[args.index("-np") + 1] == "6"` checks the element right after it is `"6"` (command-line arguments are strings).
- Bug caught: the setting validated but never passed to llama-server, so the server would run with its own default slot count.

### Lines 45–47: An unknown backend is a user error

```python
def test_unknown_backend_is_a_user_error():
    with pytest.raises(PasError):
        load_config(sets=["backend.kind=nope"])
```

- `backend.kind=nope` must raise `PasError` (from `get_backend`, which `load_config` calls). It's a mistake the user can fix, so it should be a clear message, not a traceback.

### Lines 50–53: A missing model file is a user error

```python
def test_missing_model_is_a_user_error():
    cfg = load_config(sets=["model.file=does-not-exist.gguf"])
    with pytest.raises(PasError):
        cfg.model.require_local_path()
```

- Loading a config that names a non-existent model file is allowed: `load_config` doesn't check the disk, because many commands (like `pas config`) don't need the weights.
- `require_local_path()` is what commands that *do* need the weights call. It must raise `PasError`, whose message tells the user to run `uv run pas fetch-model`.

### Lines 56–61: Replica bounds must be ordered

```python
@pytest.mark.parametrize("bounds", [(2, 1, 4), (1, 5, 4), (3, 3, 2)])
def test_replica_bounds_must_be_ordered(bounds):
    lo, initial, hi = bounds
    with pytest.raises(pydantic.ValidationError):
        load_config(sets=[f"cluster.min_replicas={lo}", f"cluster.initial_replicas={initial}",
                          f"cluster.max_replicas={hi}"])
```

- `@pytest.mark.parametrize("bounds", [...])` runs the test once per tuple, each shown as its own test case. The three tuples are (min, initial, max) combinations that break `min <= initial <= max`: min above initial, initial above max, and min above max.
- `lo, initial, hi = bounds` unpacks the tuple.
- `load_config(sets=[...])` applies the three values as `--set` overrides, and `pytest.raises(pydantic.ValidationError)` asserts the config is rejected. This guards `ClusterCfg._replica_bounds` in `config.py`. Without it, `initial_replicas: 9` with `max_replicas: 4` would deploy 9 replicas that an autoscaler could never have chosen.

### Lines 64–67: A typo in drain's settings is rejected

```python
def test_drain_param_typo_is_rejected():
    from pas.deploy.manifests import llm_manifests
    with pytest.raises(pydantic.ValidationError):
        llm_manifests(load_config(sets=["request_action.params.drain_timout_s=5"]))
```

- The import is inside the function so this file's top stays about util and backend; it is the module under test.
- `request_action.params.drain_timout_s=5` (missing "e") adds an unknown key next to the real `drain_timeout_s`. `llm_manifests` validates the params with `DrainParams` (`extra="forbid"`), so this must raise. Without that check, the typo would be ignored silently and you'd believe the timeout was 5 s.

### Lines 70–73: User errors print one line, not a traceback

```python
def test_cli_reports_user_errors_without_traceback(capsys):
    from pas.cli import main
    assert main(["config", "--set", "no-equals-sign"]) == 1
    assert "error: --set expects" in capsys.readouterr().err
```

- `capsys` is a pytest fixture that captures what the code prints to stdout/stderr, so the test can inspect it.
- `main([...])` runs the CLI in-process with an explicit argument list (instead of reading `sys.argv`), exactly like typing `pas config --set no-equals-sign`.
- It must return exit status 1, and standard error must contain the clean message from `parse_set` (`error: --set expects ...`). A traceback would mean `main()` let the `PasError` escape.

### Lines 76–87: A failed shell command prints one line, not a traceback

```python
def test_cli_reports_failed_commands_without_traceback(capsys, monkeypatch):
    import subprocess

    from pas import cli

    def boom(cfg, args):
        raise subprocess.CalledProcessError(3, ["kubectl", "get", "x"], stderr="not found")

    monkeypatch.setattr(cli, "cmd_config", boom)
    assert cli.main(["config"]) == 1
    err = capsys.readouterr().err
    assert "command failed (exit 3): kubectl get x" in err and "not found" in err
```

- `boom` stands in for a command function and raises `subprocess.CalledProcessError`, the exception `util.run` raises when a command exits non-zero. It is built with exit code 3, the command as a list, and captured error output `"not found"`.
- `monkeypatch.setattr(cli, "cmd_config", boom)` temporarily replaces the real `cmd_config` inside the `cli` module (pytest undoes it after the test). `main()` looks commands up when it builds its argument parser, so `pas config` now calls `boom`. That simulates a failing `kubectl` without needing a cluster.
- The assertions check the exit status (1) and that the message names the exit code, the command, and the command's own error text.

### Design notes

- `interval_s=0` and tiny timeouts keep these tests at milliseconds. A test suite you can run after every change is one you actually run.
- The split between `PasError` (user mistake, short message) and other exceptions (real bug, full traceback) is a usability choice. The tests protect it so that user mistakes never turn into scary tracebacks and real bugs never get hidden.

## `tests/test_docs_walkthrough.py`

**What this file is for.** It enforces that the walkthrough you are reading covers every line of code, in order. For each source file, it finds that file's section in `docs/walkthrough/*.md`, pulls out all the fenced code blocks, and compares their non-blank lines with the file's non-blank lines. If code changes and the walkthrough doesn't, this test fails. That keeps the documentation from silently going stale, which is what usually happens to docs.

**Where it fits.** It reads every non-empty `.py` file under `src/`, every `.py` under `scripts/`, every `.py` directly in `tests/`, plus `configs/base.yaml` and `pyproject.toml`, and the Markdown files in `docs/walkthrough/` (including this one). Run with `uv run pytest -q tests/test_docs_walkthrough.py`; add `-k load_spread` to check a single file's section.

### Lines 1–10: Docstring: the rule

```python
"""The walkthrough in docs/walkthrough/ must cover every line of code, in order.

Each source file has a section in some docs/walkthrough/*.md, headed exactly
`## path/to/file` (path in backticks). Inside that section, the code blocks,
read top to bottom and ignoring blank lines, must reproduce the file's
non-blank lines exactly. So no line can be skipped, reordered or paraphrased.

When you change code, this test fails until the walkthrough is updated, which
keeps the documentation from silently going stale.
"""
```

- States the rule: each file has a section headed by its path in backticks, and the code blocks in that section must reproduce the file's non-blank lines exactly, so nothing can be skipped, reordered or paraphrased.
- The last paragraph says why the test exists: a code change makes it fail until the docs are updated.

### Lines 12–15: Imports

```python
import re
from pathlib import Path

import pytest
```

- `re`: regular expressions, to find section headings and code blocks in Markdown.
- `Path`: file paths with `/` joining and convenient `read_text()`.
- `pytest`: for `@pytest.mark.parametrize`.

### Lines 17–26: Which files must be documented

```python
ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs" / "walkthrough"

# Every file that holds code or configuration we wrote.
DOCUMENTED = sorted(
    [p for p in (ROOT / "src").rglob("*.py") if p.stat().st_size > 0]
    + list((ROOT / "scripts").rglob("*.py"))
    + list((ROOT / "tests").glob("*.py"))
    + [ROOT / "configs" / "base.yaml", ROOT / "pyproject.toml"]
)
```

- `ROOT`: `__file__` is this test file's path; `.resolve()` makes it absolute; `.parents[1]` goes up two levels (`tests/` then the repo root).
- `DOCS` is the walkthrough folder.
- `DOCUMENTED` is one sorted list built from four parts:
  - `(ROOT / "src").rglob("*.py")`: `rglob` searches recursively through all subfolders. The filter `st_size > 0` skips empty files (the empty `__init__.py` files that only mark folders as packages; there is nothing to explain in them).
  - `(ROOT / "scripts").rglob("*.py")`: all scripts, recursively.
  - `(ROOT / "tests").glob("*.py")`: `glob` (not `rglob`) only looks directly in `tests/`.
  - the two config files.
- `sorted` gives a stable order, so test cases appear in the same order every run.

### Lines 28–29: The two regular expressions

```python
_SECTION = re.compile(r"^## `([^`]+)`\s*$", re.MULTILINE)
_CODE = re.compile(r"^```[^\n]*\n(.*?)^```\s*$", re.MULTILINE | re.DOTALL)
```

- `_SECTION` finds section headings. `^` and `$` normally mean the start and end of the whole string; with `re.MULTILINE` they mean the start and end of *each line*. The pattern reads: a line starting with two hashes and a space, then a backtick, then `([^`]+)` (one or more characters that are not backticks, captured as group 1: the path), then a closing backtick, then optional trailing whitespace `\s*` up to the end of the line. So the heading must contain nothing but the path.
- `_CODE` finds fenced code blocks. `^` then three backticks then `[^\n]*\n` matches the opening fence line, including an optional language tag like `python`. `(.*?)` captures the block's content. `re.DOTALL` makes `.` also match newlines, so the content can span many lines. The `?` makes it *non-greedy*: it stops at the *first* closing fence it can, instead of running to the last fence in the file and swallowing everything in between. The closing fence must be three backticks alone on a line (`^` ... `\s*$`). That's why a code line that merely *contains* three backticks somewhere in the middle (like line 29 itself) doesn't end the block.
- Both use `r"..."` raw strings so backslashes like `\s` and `\n` reach the regex engine unchanged.

### Lines 32–42: Splitting the docs into sections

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
```

- For each Markdown file (sorted), find all section headings with `finditer`, which yields match objects with positions.
- A section runs from the end of its heading (`h.end()`) to the start of the next heading (`heads[i + 1].start()`), or to the end of the file for the last one.
- `h.group(1)` is the path. The `assert ... not in out` catches the same file documented twice (for example by two writers in different Markdown files), which would make "which section counts?" ambiguous.
- Returns `{path: section text}` across all walkthrough files, so it doesn't matter which `.md` file a section lives in.

### Lines 45–46: Helper: non-blank lines

```python
def _nonblank(lines) -> list[str]:
    return [line.rstrip() for line in lines if line.strip()]
```

- Keeps only lines with some non-whitespace content (`line.strip()` is truthy), and removes trailing whitespace with `rstrip()`. Blank lines and trailing spaces are ignored on both sides, so the docs may split code into chunks at blank lines.

### Lines 49–60: The test itself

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

- `@pytest.mark.parametrize("path", DOCUMENTED, ids=...)` creates one test case per file. `ids=lambda p: ...` gives each case a readable name, the relative path, so the output says `test_every_line_is_walked_through[scripts/stage2/load_spread.py]` instead of `path0`, `path1`, ... That is also what makes `-k load_spread` work.
- `rel` is the path as written in the heading.
- `sections = _sections()` reparses all docs for each case; simple and fast enough for a few files.
- First assert: the section exists, with an error message showing the exact heading to add.
- `documented`: for every code block in the section (in order), split it into lines, flatten them into one sequence (the nested generator `for block in ... for line in ...`), keep the non-blank ones.
- `source`: the file's non-blank lines.
- The loop compares line by line and fails at the first difference, printing both versions with `!r` (repr, so invisible differences like tabs vs spaces show up).
- `zip(..., strict=False)` stops at the shorter list (the comment says so on purpose; `strict=True` would raise a less helpful error). A missing or extra line at the end would slip through the loop, and the final assert on the lengths catches that.

### Lines 63–77: The second test: heading line numbers are right

```python
# "### Lines A–B: title" or "### Line A: title", then the chunk body up to the next ### heading.
_CHUNK = re.compile(r"^### Lines? (\d+)(?:[–-](\d+))?\b.*?\n(.*?)(?=^### |\Z)", re.MULTILINE | re.DOTALL)


@pytest.mark.parametrize("path", DOCUMENTED, ids=lambda p: str(p.relative_to(ROOT)))
def test_line_numbers_in_headings_are_right(path):
    """Each '### Lines A–B' (or '### Line A') heading must label exactly the code shown under it,
    so the numbers can be used to find the lines in an editor."""
    rel = str(path.relative_to(ROOT))
    source = path.read_text().splitlines()
    for m in _CHUNK.finditer(_sections()[rel]):
        a = int(m.group(1))
        b = int(m.group(2) or a)
        shown = _nonblank(line for block in _CODE.findall(m.group(3)) for line in block.splitlines())
        assert shown == _nonblank(source[a - 1:b]), f"{rel}: heading 'Lines {a}–{b}' doesn't match its code block"
```

- `_CHUNK` is a regex for one chunk: a heading `### Lines A–B ...` or, for a single line, `### Line A ...` (`Lines?` = the `s` is optional; group 1 = A; group 2 = B, optional, written `(?:[–-](\d+))?` where `(?:...)` groups without capturing and the dash may be an en dash `–` or a plain `-`), then everything up to the next `### ` heading or the end of the section (`(?=^### |\Z)` is a *lookahead*: it checks what follows without consuming it). Group 3 is the chunk's body, including its code block.
- The test runs once per documented file, like the first one.
- `source = path.read_text().splitlines()` is the file as a list of lines, so `source[a - 1:b]` is lines A to B (Python lists start at 0, line numbers at 1, hence `a - 1`; the slice end `b` is exclusive, which makes line B the last one included).
- `b = int(m.group(2) or a)`: for a single-line heading there is no B, so `m.group(2)` is `None` and B = A.
- For every chunk, it compares the code shown under the heading (non-blank lines) with the file's lines A–B (non-blank). If someone adds a line near the top of a file and doesn't update the numbers below, this fails and names the heading. `scripts/docs_sync.py` fixes the numbers automatically.
- Why a second test: the first test only proves every line appears in order. The headings are what you use to jump to the code in an editor, so they must be right too.

### Design notes

- The test is strict on purpose: "every line, verbatim, in order" can be checked by a machine, while "the docs are still accurate" cannot. It doesn't check that the *explanations* are right, only that no code is left unexplained; keeping the prose correct is still the writer's job.
- Consequence for writing these pages: fenced code blocks may only contain source code, or they would count as extra lines.

## `scripts/stage2/load_spread.py`

**What this file is for.** It reproduces the Stage 2 load-balancing finding: send N requests at once through the Kubernetes Service and see how they are spread over the pods. Client-side it reports TTFT and TPOT; server-side it reads per-pod generated-token counters from Prometheus and converts them to "requests per pod". In NOTES.md, 12 requests over 3 pods split **3 / 3 / 6**: kube-proxy picks a pod at random per connection, so one pod got 6 requests for its 4 slots, 2 had to queue, and max TTFT was 4.6 s against a p50 of 0.5 s. Run against a single pod, the same script gives the TPOT-vs-concurrency table (N = 1, 2, 4: 16.6, 23.2, 33.5 ms).

**Where it fits.** It uses `src/pas/client.py` (`no_reuse_client`, an HTTP client that opens a new connection per request, and `stream_completion`, which times one streaming request), `src/pas/prom.py` (`Prometheus.query_by`, `namespace_selector`), `src/pas/backends/` (metric names) and `src/pas/config.py` (`load_config`, `server_url`). It needs the cluster from `uv run pas cluster up`. Run with `uv run python scripts/stage2/load_spread.py` (12 requests) or `uv run python scripts/stage2/load_spread.py 4`. It takes about half a minute, most of it waiting for Prometheus. It only sends requests; it doesn't change the cluster.

### Lines 1–9: Docstring

```python
"""Send N concurrent requests through the Service and show how they spread over pods.

Each request uses a fresh connection, so kube-proxy picks a pod per request.
Afterwards, per-pod generated-token counters are read from Prometheus.
Reproduces the Stage 2 findings in NOTES.md (uneven 3/3/6 spread; TPOT vs
concurrency when run against a single pod).

Usage (cluster up):  uv run python scripts/stage2/load_spread.py [N]
"""
```

- Explains the mechanism (a fresh connection per request lets kube-proxy choose a pod per request), the measurement (per-pod token counters from Prometheus), what it reproduces, and how to run it.

### Lines 11–20: Imports

```python
import asyncio
import statistics
import sys
import time

from pas.backends import get_backend
from pas.backends.base import Metric
from pas.client import no_reuse_client, stream_completion
from pas.config import load_config, server_url
from pas.prom import Prometheus, namespace_selector
```

- `asyncio`: Python's built-in framework for running many waiting tasks (like network requests) concurrently in one thread. While one request waits for the next token, the event loop runs the others.
- `statistics`: for `statistics.median`.
- `sys`: for `sys.argv` (command-line arguments) and `sys.exit`.
- `time`: for `time.perf_counter()`, a monotonic clock for measuring durations.
- `get_backend`, `Metric`: to look up the backend's name for the generated-tokens counter.
- `no_reuse_client`: builds one `httpx.AsyncClient` with keep-alive switched off, so every request it sends opens a new TCP connection (why that matters is explained under "Send all requests at once" below).
- `stream_completion`: sends one streaming completion through a given client and returns a `RequestResult` (ok, ttft_s, tpot_s, ...).
- `load_config`: the same `base.yaml` the cluster was built from, so ports and namespace match. `server_url(cfg, "cluster")` turns the config into the address of the Kubernetes Service, so the URL is built in one place for every script.
- `Prometheus`: a small wrapper around Prometheus's HTTP query API on `localhost:9090`. `namespace_selector(cfg)` returns the PromQL matcher `namespace="llm"`, also defined in one place.

### Lines 22–23: Settings

```python
N = int(sys.argv[1]) if len(sys.argv) > 1 else 12
TOKENS = 64
```

- `N`: number of concurrent requests. `sys.argv[0]` is the script name, so `sys.argv[1]` is the first argument if given; otherwise 12 (3 pods × 4 slots = exactly full capacity if perfectly balanced).
- `TOKENS = 64`: output length per request. Requests use `ignore_eos`, so each generates exactly 64 tokens. That's what lets token counts be converted back to request counts.

### Lines 26–32: Setup inside main

```python
async def main() -> None:
    cfg = load_config()
    backend = get_backend(cfg)
    prom = Prometheus(cfg)
    gen = backend.metric_map[Metric.GENERATION_TOKENS_TOTAL]
    per_pod = f"sum by (pod) ({gen}{{{namespace_selector(cfg)}}})"
    url = server_url(cfg, "cluster")
```

- `async def main()` defines a coroutine: a function that can pause at `await` points while other work runs.
- `gen` is the backend's name for the canonical generated-tokens counter, here `llamacpp:tokens_predicted_total`. Using `metric_map` keeps the script backend-independent.
- `per_pod` is a PromQL query. In the f-string, `{{` gives a literal `{`, `{namespace_selector(cfg)}` inserts `namespace="llm"`, and `}}` gives a literal `}`, so the result is `sum by (pod) (llamacpp:tokens_predicted_total{namespace="llm"})`: take that counter for every series in our namespace, and add them up per `pod` label. The result is one number per pod: the total tokens it has generated since it started.
- `url = server_url(cfg, "cluster")` is the Service as seen from the laptop: `http://localhost:8000` (kind forwards it to the NodePort, which forwards to a pod). The `"cluster"` target picks `cluster.llm_host_port`; `"local"` would pick the single `pas serve` container instead.

### Lines 34–39: Wait for Prometheus, then take the "before" snapshot

```python
    # Prometheus only knows the counters as of its last scrape (up to one
    # scrape interval old). Wait out any earlier activity first, or tokens
    # from a previous test would be counted as this test's.
    settle_s = cfg.cluster.scrape_interval_s * 2 + 2
    await asyncio.sleep(settle_s)
    before = prom.query_by(per_pod, "pod")
```

- The comment explains the Prometheus lag found after the DRY refactor (NOTES.md, "Prometheus lag"): Prometheus answers from its last scrape, so its data can be up to one scrape interval old. If a previous test had just finished, its last tokens might not be in Prometheus yet; they would show up *after* our "before" snapshot and be counted as ours. That happened once: the script reported +1056 tokens on a line where +256 was expected, counting 800 tokens from the previous test.
- `settle_s = 5 * 2 + 2 = 12` seconds with the default 5 s scrape interval. Why two intervals and not one: one interval guarantees a new scrape has *started*, and the extra interval plus 2 s gives margin for scrape timing jitter and the scrape itself completing. It is a safety margin, not a precise bound.
- `await asyncio.sleep(...)` pauses this coroutine without blocking the event loop (unlike `time.sleep`, which would freeze everything).
- `prom.query_by(per_pod, "pod")` runs the query and returns `{pod name: tokens so far}`.
- `t0` marks the start for the wall-clock total.

### Lines 40–44: Send all requests at once

```python
    t0 = time.perf_counter()
    async with no_reuse_client() as client:   # new connection per request: the Service picks a pod for each
        res = await asyncio.gather(*(stream_completion(client, url, backend, f"Request {i}: tell me a story.", TOKENS)
                                     for i in range(N)))
    wall = time.perf_counter() - t0
```

- `async with no_reuse_client() as client:` creates one HTTP client for the whole run and closes it (and any open sockets) when the indented block ends, even if an error happens. `async with` is the asynchronous form of `with`: opening and closing may involve network work, so they are awaited.
- The generator `(stream_completion(client, ...) for i in range(N))` creates N coroutine objects, one per request, each with a slightly different prompt (`Request 0: tell me a story.`, ...). Creating a coroutine doesn't run it yet.
- `asyncio.gather(*...)` starts them all concurrently and waits until every one has finished. It returns their results in the same order as the inputs, regardless of finishing order.
- Why a new connection per request: kube-proxy (which implements the Service) chooses a pod when a TCP connection is opened, not per HTTP request. If all requests shared one keep-alive connection, they would all land on the same pod and there would be no spread to measure. `no_reuse_client` sets `max_keepalive_connections=0`, so the client closes each connection after its response and every request opens its own, with its own random pod choice.
- Why one shared client instead of a new client per request (the earlier design): building an `httpx.AsyncClient` costs about 20 ms of CPU, and that work runs on the event loop, so while one request's client was being built, every other request in flight was paused. One client with keep-alive off gives the same "new connection per request" behaviour without that per-request stall.
- `wall` is the total time for all N.

### Lines 45–50: Client-side summary

```python
    ok = [r for r in res if r.ok]
    if not ok:
        sys.exit(f"all {N} requests failed: {res[0].error}")
    print(f"{len(ok)}/{N} ok in {wall:.1f}s; "
          f"TTFT p50={statistics.median(r.ttft_s for r in ok) * 1000:.0f}ms max={max(r.ttft_s for r in ok) * 1000:.0f}ms; "
          f"TPOT p50={statistics.median(r.tpot_s for r in ok) * 1000:.1f}ms")
```

- `ok` keeps only results where the request completed normally (the server sent a `finish_reason`).
- If none succeeded, `sys.exit(message)` prints the message (with the first error, for example a connection refused if the cluster is down) and exits with status 1.
- The print shows how many succeeded, total wall time, TTFT median (`statistics.median`, the middle value: half the requests were faster, half slower; it isn't pulled up by a few outliers the way an average is) and TTFT max, converted from seconds to ms, and TPOT median.
- How to read it: if TTFT max is much larger than TTFT p50, some requests waited in a queue (a pod got more requests than it has slots). In NOTES.md: p50 0.5 s, max 4.6 s. TPOT p50 was 64 ms with 3 busy pods, worse than the 16.6 ms of a single idle pod, because 3 pods × 4 threads compete for the laptop's P and E cores.

### Lines 52–56: Per-pod result from Prometheus

```python
    await asyncio.sleep(settle_s)   # let Prometheus scrape the final counters
    after = prom.query_by(per_pod, "pod")
    for pod in sorted(after):
        d = after[pod] - before.get(pod, 0)
        print(f"  {pod}: +{d:.0f} tokens = {d / TOKENS:.0f} requests")
```

- Sleep the settle time again so Prometheus has scraped the counters *after* all requests finished.
- `after` is the per-pod totals now.
- For each pod (sorted by name for a stable order), `d` is how many tokens it generated during the test. `before.get(pod, 0)` handles a pod that had no series in the "before" snapshot.
- `d / TOKENS` converts tokens to requests (each request is exactly 64 tokens). With the default 12 requests, the NOTES.md 3 / 3 / 6 split corresponds to lines like `+192 tokens = 3 requests`, `+192 tokens = 3 requests`, `+384 tokens = 6 requests`. A perfectly balanced spread would be 4 / 4 / 4. Random choice makes uneven splits common at this size; run it a few times and the split will vary.
- Honest caveat: a token count that is not a multiple of 64 (or tokens on a pod that should have received nothing) means something else generated tokens during the window, or the settle wait was too short. Look at the token count, not the requests figure: `:.0f` rounds the requests to a whole number, which hides a fractional result.

### Line 59: Run it

```python
asyncio.run(main())
```

- `asyncio.run(main())` creates an event loop, runs `main` until it finishes, then closes the loop. It is the standard entry point for an async program. There is no `if __name__ == "__main__":` guard because this file is only ever run as a script.

### Design notes

- Two independent views of the same experiment: client-side latency (what users feel) and server-side token counters (where the work went). Using both is what reveals that the bad max TTFT comes from *placement imbalance*, not a slow server, which is a Phase 4 waste category.
- Counting work via Prometheus counters, rather than asking each response which pod served it, uses the same data path the dashboards and autoscalers will use. The price is the scrape lag, handled by the settle waits.
- These are single runs. With random placement, one run shows that imbalance *happens*, not how often; a proper study repeats it.

## `scripts/stage2/scaledown_inflight.py`

**What this file is for.** It reproduces the key Stage 2 finding: what happens to requests that are in progress when the Deployment scales down. It starts 6 long requests (400 tokens each) spread over 3 pods, scales to 1 replica 4 seconds later, prints what Prometheus reports during the drain, and finally which requests completed and which broke. NOTES.md results: with `request_action: abort` (Kubernetes' default), **4/6 requests were cut off** after about 100 of 400 tokens, and the connections stayed open, frozen, until about t = 34 s (4 s + the 30 s grace period, then SIGKILL). With `drain` (the default in `base.yaml`), **6/6 completed**, and the 2 removed pods stayed Terminating about 13 s while they finished.

**Where it fits.** It uses `src/pas/deploy/cluster.py` (`scale`, `wait_rollout`, `wait_for_scrape_targets`, which call `kubectl` and Prometheus), `src/pas/client.py` (`no_reuse_client`, `stream_completion`), `src/pas/prom.py` (`query_scalar`, `namespace_selector`), the drain hook generated by `src/pas/backends/base.py`, and `src/pas/config.py`. Unlike `load_spread.py`, it *changes the cluster*: it scales the Deployment to 3 and then to 1. Run with `uv run python scripts/stage2/scaledown_inflight.py`. For the abort comparison, redeploy with `uv run pas cluster up --set request_action.policy=abort` and rerun (then redeploy without the `--set` to get drain back).

### Lines 1–11: Docstring

```python
"""What happens to in-flight requests when the Deployment scales down?

Starts 6 long requests spread over the pods, scales 3 -> 1 while they run,
prints what Prometheus reports during the drain (pods holding resources vs
Deployment status), then which requests completed or broke.
Reproduces the Stage 2 "scale-down aborts / drains" finding in NOTES.md.

Usage (cluster up):
  uv run python scripts/stage2/scaledown_inflight.py
Compare with abort:  uv run pas cluster up --set request_action.policy=abort   (then rerun)
"""
```

- Describes the experiment in one sentence each: start requests, scale 3 → 1 while they run, show Prometheus's view during the drain (pods holding resources vs. what the Deployment reports), then the per-request outcome.
- Usage includes how to switch to abort mode, since the request action is baked into the Deployment when the cluster is deployed, not chosen by this script.

### Lines 13–20: Imports

```python
import asyncio
import time

from pas.backends import get_backend
from pas.client import no_reuse_client, stream_completion
from pas.config import load_config, server_url
from pas.deploy.cluster import scale, wait_for_scrape_targets, wait_rollout
from pas.prom import Prometheus, namespace_selector
```

- `asyncio` for concurrent requests, `time` for the `t=` timestamps.
- `no_reuse_client`, `stream_completion`, `server_url`, `namespace_selector`: the same helpers as in `load_spread.py` (a client that opens a new connection per request, one timed streaming request, the Service URL, and the `namespace="llm"` matcher).
- `scale` runs `kubectl scale deployment/llm-server --replicas=N` (with the explicit `kind-pas` context). `wait_rollout` runs `kubectl rollout status`, which blocks until all desired replicas are ready. `wait_for_scrape_targets` polls until every ready pod is a healthy Prometheus target.

### Lines 22–24: Experiment parameters

```python
N, TOKENS = 6, 400
START, END = 3, 1        # replicas before / after the scale-down
SCALE_AT_S = 4           # seconds after the requests start
```

- 6 requests of 400 tokens each: at roughly 17–35 ms per token, each takes well over 4 s, so all are still running when the scale-down happens.
- `START, END = 3, 1`: two of the three pods get removed. With 6 requests spread randomly, the removed pods almost certainly hold some of them.
- `SCALE_AT_S = 4`: long enough for every request to have started streaming (TTFT is well under a second), short enough that most tokens are still to come.

### Lines 27–32: Setup

```python
async def main() -> None:
    cfg = load_config()
    backend = get_backend(cfg)
    prom = Prometheus(cfg)
    sel = namespace_selector(cfg)
    url = server_url(cfg, "cluster")
```

- Same setup as `load_spread.py`: config, backend, Prometheus client, Service URL (`server_url(cfg, "cluster")`, i.e. `http://localhost:8000`).
- `sel = namespace_selector(cfg)` is the PromQL label filter `namespace="llm"`, reused in the three queries below.

### Lines 34–37: Get to a known starting point

```python
    print(f"scaling to {START} replicas and waiting until all are ready and scraped")
    scale(cfg, START)
    wait_rollout(cfg)
    wait_for_scrape_targets(cfg)
```

- Scale to 3 replicas and wait until they are all ready (`wait_rollout`) and all scraped by Prometheus (`wait_for_scrape_targets`). Otherwise requests might all go to the one pod that was already there, or Prometheus might not see the new pods.
- Honest caveat: `wait_for_scrape_targets` returns False after its 300 s timeout instead of raising, and the script ignores the return value. In practice new pods under an existing PodMonitor are scraped within seconds (NOTES.md), but if it ever timed out, the Prometheus columns below could be incomplete.

### Lines 39–43: Start the requests, then wait 4 s

```python
    t0 = time.perf_counter()
    async with no_reuse_client() as client:   # new connection per request: spread over the pods
        tasks = [asyncio.create_task(stream_completion(client, url, backend, f"Request {i}: a long story.", TOKENS))
                 for i in range(N)]
        await asyncio.sleep(SCALE_AT_S)
```

- `async with no_reuse_client() as client:` opens one HTTP client that stays open for the whole experiment: everything indented under it (starting the requests, scaling, watching Prometheus, collecting the results) runs while the client exists. The client must not close while requests are still streaming through it, which is why the results are collected inside the block (the `gather` at the end of the next-but-one chunk).
- `asyncio.create_task(...)` schedules each request to start running *now*, in the background, and returns a `Task` handle. This is different from `gather` in `load_spread.py`: here the script must do other things (scale, print) while the requests run, then collect the results later.
- Each request uses a new connection (the client has keep-alive off), so the Service spreads them over the 3 pods (randomly, so not necessarily 2/2/2).
- `await asyncio.sleep(SCALE_AT_S)` lets them stream for 4 s.

### Lines 44–46: Scale down mid-flight

```python
        print(f"t={time.perf_counter() - t0:.1f}s scaling {START} -> {END} with {N} requests in flight "
              f"(request_action={cfg.request_action.policy})")
        scale(cfg, END)
```

- Prints the time, what is happening, and which request action this cluster was deployed with, so the output records whether this run was drain or abort.
- `scale(cfg, END)` sets replicas to 1. Kubernetes picks two pods to remove. With `drain`, each runs the preStop hook (waits until its requests finish) before getting SIGTERM; with `abort`, they get SIGTERM immediately.
- Note: `scale` is a normal (blocking) function called from async code. While `kubectl` runs (a fraction of a second), the event loop is blocked, so token reads pause briefly. The tokens are buffered by the network, not lost, so this doesn't change the outcome.

### Lines 47–53: Watch Prometheus during the drain, then collect the results

```python
        for _ in range(3):
            await asyncio.sleep(3)
            print(f"t={time.perf_counter() - t0:.0f}s"
                  f"  holding resources={prom.query_scalar(f'sum(kube_pod_status_scheduled{{{sel},condition=\"true\"}})')}"
                  f"  draining={prom.query_scalar(f'count(kube_pod_deletion_timestamp{{{sel}}}) or vector(0)')}"
                  f"  deployment status.replicas={prom.query_scalar(f'kube_deployment_status_replicas{{{sel}}}')}")
        results = await asyncio.gather(*tasks)
```

- Three times, every 3 s (so at about t = 7, 10, 13 s), print three Prometheus numbers. The f-strings use `{{{sel}}}`: `{{` is a literal brace, `{sel}` inserts the filter, `}}` closes, giving for example `kube_pod_deletion_timestamp{namespace="llm"}`. Python 3.12 allows the `\"` quotes inside the f-string expression.
- `holding resources`: `sum(kube_pod_status_scheduled{...,condition="true"})`, the number of pods placed on the node, which hold their CPU reservation whether or not they are terminating. This is the "cost" view.
- `draining`: `count(kube_pod_deletion_timestamp{...})` counts pods that have been told to terminate but still exist. `or vector(0)` returns 0 instead of an empty result when there are none.
- `deployment status.replicas`: `kube_deployment_status_replicas`, what the Deployment reports. This number drops to 1 right away, because the Deployment stops counting terminating pods.
- What to expect with drain: holding resources 3 while the deployment status already says 1, and draining 2 → 1 → 0 as each removed pod's requests finish. This gap is Stage 2 review finding 3: a cost panel based on Deployment status would hide the draining pods, which are exactly the "pinned replica-seconds" the Phase 4 study measures. With abort: holding resources stays 3 until about t = 34 s, when the grace-period SIGKILL removes the frozen pods.
- Prometheus lag applies here too: values can be up to one scrape interval (5 s) old. NOTES.md saw `draining=0` at 3 s after the scale-down because Prometheus hadn't scraped kube-state-metrics yet. Read these as "about right, a few seconds late".
- `results = await asyncio.gather(*tasks)` waits for all six tasks and returns their results in order. It is the last line inside the `async with` block, so the client closes only after every request has finished streaming.

### Lines 55–60: Classify and print the results

```python
    for i, r in enumerate(results):
        if r.ok and r.completion_tokens == TOKENS:
            print(f"  req {i}: COMPLETED {TOKENS} tokens, e2e {r.e2e_s:.1f}s")
        else:
            print(f"  req {i}: BROKEN after {len(r.chunk_times_s)}/{TOKENS} tokens, e2e {r.e2e_s or 0:.1f}s, "
                  f"err={r.error}")
```

- This loop runs after the `async with` block, so the HTTP client is already closed; it only prints the collected `results`. `enumerate` numbers them 0–5.
- A request counts as COMPLETED only if it ended normally *and* received all 400 tokens. Checking the count too guards against a stream that ended "cleanly" but early.
- Otherwise it's BROKEN: the print shows how many tokens arrived (`len(r.chunk_times_s)`, one chunk per token for llama.cpp), the elapsed time (`r.e2e_s or 0` avoids a formatting crash if it's `None`), and the error text.
- Expected output with drain: six `COMPLETED 400 tokens` lines, because a draining pod keeps serving the requests it already has. Expected with abort (NOTES.md): about four lines like `BROKEN after` roughly 100`/400 tokens, e2e` about 34 s, with an error mentioning "peer closed connection". The e2e of about 34 s is the tell-tale sign: 4 s until the scale-down plus the 30 s grace period. The 2 completed ones were on the pod that survived. The exact number broken depends on how many requests the random spread put on the removed pods.

### Line 62: Run it

```python
asyncio.run(main())
```

- Same as in `load_spread.py`: run the `main` coroutine in a fresh event loop.

### Design notes

- The script measures both sides at once: what the user sees (completed vs broken requests) and what the operator pays (pods holding resources). Drain trades the first for the second, and this script makes that trade visible in one run.
- The outcome depends on random placement: if all requests happened to land on the surviving pod, abort would show 6/6 too. One run proves the effect exists; it doesn't measure its rate. The Stage 5 runner will repeat such tests.
- It leaves the Deployment at 1 replica. That's the usual `initial_replicas`, but if you had scaled to something else before, you'll need to scale back.

## `scripts/docs_sync.py`

**What this file is for.** A maintenance tool for this walkthrough. After you edit code, line numbers shift and some code blocks here go out of date. This script fixes every `### Lines A–B` heading automatically and tells you exactly which chunks you must update by hand (because their code changed). It never edits code or explanations.

**Where it fits.** It reads the same `docs/walkthrough/*.md` format that `tests/test_docs_walkthrough.py` checks. Workflow after a code change: `uv run python scripts/docs_sync.py`, update the chunks it lists, run it again until it prints no `UPDATE BY HAND` line, then `uv run pytest -q tests/test_docs_walkthrough.py`.

### Lines 1–14: Docstring

```python
"""Keep docs/walkthrough/ in step with the code after you edit a file.

What it does, for every "## `path`" section of every walkthrough page:
  1. Matches each chunk's code block, line by line, against the source file.
  2. Where everything matches, rewrites the `### Lines A–B` heading numbers
     (they shift whenever lines are added or removed above them).
  3. Where a code block no longer matches the file, it changes nothing in
     that section and prints the first line that differs. Then you update
     that code block and its explanation by hand, and run it again.

Usage:  uv run python scripts/docs_sync.py [PAGE ...]   (then: uv run pytest -q tests/test_docs_walkthrough.py)
        PAGE = page file names (e.g. 03-cli-and-cluster.md) to limit it to those pages,
        so several people (or agents) can each keep their own pages in sync at once.
"""
```

- Explains the three things the script does and how to run it. `[PAGE ...]` in the usage line means "zero or more page names" (square brackets mark an optional argument, `...` that it can repeat). With no names it checks every page; with names, only those pages. Why that exists: the script reads and rewrites whole page files, so if two people (or two agents) each ran it over all pages while editing different pages, one run could write back a stale copy of a page the other had just edited. Each limiting it to their own pages avoids that. The key promise: where code and docs disagree, it changes nothing in that section and tells you where, so it can never "fix" docs into a wrong state.

### Lines 16–25: Imports and patterns

```python
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs" / "walkthrough"
SECTION = re.compile(r"^## `([^`]+)`\s*$", re.MULTILINE)
CHUNK = re.compile(r"^### Lines? (\d+)(?:[–-](\d+))?(\b.*)$", re.MULTILINE)   # "Lines A–B" or "Line A"
ANY_HEADING = re.compile(r"^### ", re.MULTILINE)
CODE = re.compile(r"^```[^\n]*\n(.*?)^```\s*$", re.MULTILINE | re.DOTALL)
```

- `re` (regular expressions), `sys` (exit status), `Path` (file paths).
- `ROOT` is the repository folder (this file is in `scripts/`, so its parent's parent). `DOCS` is the walkthrough folder.
- `SECTION` matches a file heading like ``## `src/pas/cli.py` `` and captures the path.
- `CHUNK` matches a chunk heading: `### Lines A–B...` or `### Line A...`. Group 1 is A, group 2 is B (optional), group 3 is the rest of the heading (the title), which is kept unchanged.
- `ANY_HEADING` matches any `### ` heading. A chunk's body ends at the next one, whether it's another chunk or `### Design notes`. (A bug where single-line headings like `### Line 19:` weren't recognised, and got merged into the chunk above, was found and fixed this way.)
- `CODE` matches one fenced code block and captures its contents (`DOTALL` lets `.` match newlines; `.*?` is non-greedy so each block is matched separately). It is the same pattern the test uses.

### Lines 28–37: Walking a section, chunk by chunk

```python
def sync_section(rel: str, text: str) -> tuple[str, str | None]:
    """Return (section text with corrected headings, problem message or None)."""
    source = (ROOT / rel).read_text().splitlines()
    pos = 0            # index into `source` where the next chunk's code must start matching
    out, last = [], 0
    for h in CHUNK.finditer(text):
        nxt = ANY_HEADING.search(text, h.end())   # a chunk ends at the next ### heading of any kind
        body_end = nxt.start() if nxt else len(text)
        shown = [ln.rstrip() for blk in CODE.findall(text[h.end():body_end]) for ln in blk.splitlines() if ln.strip()]
        first = None
```

- `sync_section` handles one file's section and returns the corrected text plus a problem message (or `None`).
- `source` is the code file as a list of lines. `pos` is where the next code line must be found in it; it only moves forward, which enforces "every line, in order".
- `out` collects the pieces of the rewritten text; `last` is how far the original text has been copied.
- For each chunk heading `h`: find where its body ends (`nxt`), then collect its code lines (`shown`), skipping blank lines.

### Lines 38–47: Matching the chunk's code against the file

```python
        for want in shown:
            while pos < len(source) and not source[pos].strip():
                pos += 1   # skip blank source lines: blank lines are ignored everywhere
            if pos >= len(source) or source[pos].rstrip() != want:
                got = source[pos].rstrip() if pos < len(source) else "<end of file>"
                return text, f"{rel}, chunk '{h.group(0)}': docs show {want!r}, code has {got!r} (line {pos + 1})"
            first = pos if first is None else first
            pos += 1
        if first is None:
            continue   # chunk without code: leave its heading alone
```

- For each documented line, skip blank lines in the source, then require the next source line to be identical (ignoring trailing spaces).
- On the first mismatch, return the section **unchanged** with a message naming the chunk, what the docs show, what the code has, and the line number. That message is what you act on.
- `first` remembers where this chunk's code starts in the file. A chunk without any code block (rare) keeps its heading as it is.

### Lines 48–56: Rewriting the heading and checking the end of the file

```python
        out.append(text[last:h.start()])
        numbers = f"Line {first + 1}" if first + 1 == pos else f"Lines {first + 1}–{pos}"
        out.append(f"### {numbers}{h.group(3)}")
        last = h.end()
    out.append(text[last:])
    rest = [n + 1 for n in range(pos, len(source)) if source[n].strip()]
    if rest:
        return text, f"{rel}: lines {rest[0]}–{rest[-1]} at the end of the file are not in the walkthrough yet"
    return "".join(out), None
```

- Copy the text up to this heading, then write the heading with the true numbers: `Line A` for one line, `Lines A–B` otherwise (B = `pos`, because `pos` is now one past the last matched index, which as a 1-based line number is the last line). The title (`h.group(3)`) is preserved.
- After the last chunk, copy the rest of the section.
- `rest` lists non-blank source lines that no chunk covered, i.e. code added at the end of the file. If there are any, the section is returned unchanged with a message, because new code needs new explanations, which only a person can write.

### Lines 59–81: Doing every page

```python
def main(pages: list[str]) -> int:
    problems = []
    for md in sorted(DOCS.glob("*.md")):
        if pages and md.name not in pages:
            continue
        text = md.read_text()
        heads = list(SECTION.finditer(text))
        parts, last = [], 0
        for i, h in enumerate(heads):
            end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
            new, problem = sync_section(h.group(1), text[h.end():end])
            parts += [text[last:h.end()], new]
            last = end
            if problem:
                problems.append(problem)
        parts.append(text[last:])
        new_text = "".join(parts)
        if new_text != text:
            md.write_text(new_text)
            print(f"renumbered headings in {md.relative_to(ROOT)}")
    for p in problems:
        print("UPDATE BY HAND:", p)
    return 1 if problems else 0
```

- `main(pages)` takes the page names given on the command line. `if pages and md.name not in pages: continue` skips a page when a list was given and this page (`md.name` is the bare file name, e.g. `05-tests-and-scripts.md`) is not on it. An empty list is "falsy", so with no arguments nothing is skipped.
- For every remaining walkthrough page and every file section in it, run `sync_section` and stitch the page back together from the untouched text between sections and the (possibly renumbered) sections.
- Write the page only if something changed, and say so.
- Print every problem with the prefix `UPDATE BY HAND:`, and exit with status 1 if there were any (0 if all is in sync), so it can also be used in scripts.

### Lines 84–85: Entry point

```python
if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
```

- Runs `main()` only when the file is executed as a script (not when imported), and passes its return value to the shell as the exit status. `sys.argv[1:]` is the list of command-line arguments without the script name (`sys.argv[0]`), i.e. the page names, or `[]` if none were given.

### Design notes

- The script only ever changes heading numbers. Code blocks and explanations are always updated by a person, because an explanation that silently no longer matches its code is worse than none.
- It shares its patterns with `tests/test_docs_walkthrough.py`: the test is the referee, the script is the helper.
