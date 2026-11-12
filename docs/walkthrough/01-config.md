# Configuration, policies and shared helpers

This page covers the files everything else stands on. Read them in order:
`configs/base.yaml` shows *what* can be configured, `pyproject.toml` how the package is installed,
`config.py` how the YAML becomes one validated Python object, and `plugins.py` how the pluggable
policies (autoscaler, victim selection, routing, request action) are named and checked. `util.py`
and `stats.py` are small helpers used everywhere: errors, shell commands, polling, clocks, and
summary statistics.

## `configs/base.yaml`

**What it's for.** The only place where default values live: model, server image, CPU threads,
cluster layout, ports, trace window, SLO, profiling and policies. Every command loads it first;
an experiment changes only what it needs with `-c FILE` or `--set key.path=value`. The resolved
result is saved with every run, so a result folder always says exactly what was measured.

### Lines 1–18: header and `experiment`

```yaml
# Base configuration: every setting and its default (the only place defaults live).
# An experiment = this file + optional override files (-c) + `--set key.path=value`.
# The resolved config is saved with every result. Schema: src/pas/config.py.

experiment:
  name: default
  seed: 0
  results_dir: results          # each run writes results/<timestamp>_<kind>_<name>/ (never overwritten)
  # Refuse to measure on battery: Windows throttles the CPU, which changed
  # TTFT by 3x and TPOT by 1.5x in our tests (NOTES.md, 2026-10-04).
  require_ac_power: true
  # Open-loop load: if requests leave this much later than scheduled (p95), the
  # load generator, not the server, was the bottleneck, and the step is flagged.
  max_generator_lag_s: 0.1
  # A request is given up when no data arrives for this long (a read timeout,
  # not a total deadline: a slow stream that keeps sending tokens may run longer).
  # Failed requests in results are mostly these.
  request_timeout_s: 300
```

- `seed` feeds every random choice (prompts, Poisson arrivals, trace sampling), so a config replays identically.
- `require_ac_power` exists because a battery run made TTFT 3x worse (NOTES.md, Stage 1, "smoke test x5 on battery").
- `max_generator_lag_s` guards [open-loop](00-index.md#concepts-explained-once-here-pages-link-back) measurements: if our own load generator falls behind, the latency it reports is not the server's fault.

### Lines 20–25: `model`

```yaml
model:
  name: qwen2.5-0.5b-instruct
  # Where to fetch weights from and what file to load.
  hf_repo: Qwen/Qwen2.5-0.5B-Instruct-GGUF
  file: qwen2.5-0.5b-instruct-q4_k_m.gguf
  local_dir: data/models        # on the WSL ext4 disk (fast), gitignored
```

A 0.5B model quantized to 4 bits (GGUF `q4_k_m`), small enough for several CPU replicas on one laptop. Weights sit on the WSL disk, not the Windows one, because reads across the boundary are slow.

### Lines 27–47: `backend`

```yaml
backend:
  # Which model server implementation to use. Only the backend module knows
  # backend-specific flags, endpoints and metric names; everything else in the
  # repo talks to it through pas.backends.base.ModelServerBackend.
  kind: llamacpp
  local_host_port: 18080        # localhost port of the single `pas serve` replica (--target local)
  # Pinned build (b11382). The plain `:server` tag is rebuilt daily, which would
  # silently change performance between experiments.
  image: ghcr.io/ggml-org/llama.cpp:server-b11382
  port: 8080
  # Backend-specific knobs. For llama.cpp:
  #   threads   - CPU threads used for generation (one replica's "compute")
  #   parallel  - number of slots = max concurrently decoding requests (batch size cap)
  #   ctx_size  - TOTAL KV-cache tokens, shared/split across slots
  params:
    threads: 4
    parallel: 4
    ctx_size: 10240               # >= parallel x (trace.max_input_tokens + max_output_tokens) = 4 x 2560
    #   cache_prompt - reuse KV of previous prompts (prefix caching). OFF for now:
    #                  synthetic trace prompts would get artificial cache hits.
    cache_prompt: false
```

- The image is pinned to one build: a moving tag would change performance between experiments without anyone noticing.
- `params` is free-form here; each backend checks it with its own schema (page 2). `ctx_size` is the [KV cache](00-index.md#concepts-explained-once-here-pages-link-back) shared by the `parallel` slots, so each slot gets 2560 tokens: enough for the largest clamped trace request.
- `cache_prompt: false`: synthetic prompts share prefixes by accident, which would make prefill look cheaper than it is.

### Lines 49–56: `hardware`

```yaml
hardware:
  profile: laptop-cpu           # later: a100-80g, h100-80g, ... (selects capacity/startup profiles)
  cpus_per_replica: 4           # Kubernetes CPU request/limit per model-server pod (Stage 2)
  memory_per_replica: 1Gi
  # Pin the local `pas serve` replica to specific CPUs (docker --cpuset-cpus),
  # e.g. "0-3" or "12-15". null = no pinning. Used to compare performance
  # cores with efficiency cores. Not applied in Kubernetes.
  cpuset: null
```

`cpus_per_replica` is what a pod *reserves*, whether it is serving, starting or draining. That reservation is the cost the scale-down research tries to reduce ([holding resources](00-index.md#concepts-explained-once-here-pages-link-back)).

### Lines 58–83: `cluster`

```yaml
cluster:
  provider: kind
  name: pas                     # kind cluster name -> kubectl context "kind-pas"
  namespace: llm                # where model-server pods live
  initial_replicas: 1           # replicas when the cluster is (re)deployed
  min_replicas: 1
  max_replicas: 4               # 4 x 4 CPUs = 16 of 20 laptop CPUs; the rest is for k8s, monitoring, replayer
  node_image: null              # kindest/node image; null = kind's default (recorded in NOTES.md)
  # How often Prometheus reads each model server's /metrics. This bounds how
  # fresh the data any autoscaler or dashboard can see is: a 5 s scrape means
  # a burst is visible at the earliest about 5 s after it starts.
  scrape_interval_s: 5
  # Ports on the laptop (localhost) for reaching services inside the cluster.
  llm_host_port: 8000
  prometheus_host_port: 9090
  grafana_host_port: 3000
  monitoring_chart_version: "91.9.0"   # kube-prometheus-stack Helm chart (pinned)
  # Autoscaling components (Stage 5), installed by `pas cluster up`, pinned:
  keda_chart_version: "2.21.0"         # KEDA: scales on a Prometheus query (feeds the HPA an external metric)
  metrics_server_chart_version: "3.14.0"   # metrics-server: container CPU for the plain CPU HPA
  # EMULATION, off by default. Each new replica first runs an init container
  # that sleeps this long while already holding its CPUs, the way a GPU replica
  # holds its GPU while loading weights for ~50 s or more. Laptop startup is
  # ~2 s, so without this, scale-up lateness barely exists here. Results with
  # a non-zero value must be labelled as emulated.
  emulated_startup_delay_s: 0
```

- `max_replicas: 4` leaves 4 of the 20 CPUs for Kubernetes, Prometheus and the replayer, so the measuring tools don't compete with the servers.
- `scrape_interval_s` is a floor on how fast any metric-driven autoscaler can react. Keep it in mind when comparing reactive and predictive policies.
- `emulated_startup_delay_s` makes laptop startup look like GPU startup (weights loading while the GPU is already held). It is the knob that makes scale-up lateness measurable here.

### Lines 85–105: `trace`

```yaml
trace:                          # which recorded traffic to replay (Stage 4); see src/pas/trace.py
  name: burstgpt
  url: https://github.com/HPMLL/BurstGPT/releases/download/v2.0/BurstGPT_1.csv   # 52 MB
  path: data/traces/BurstGPT_1.csv
  # Default window: day 28, 20 min, 603 requests, 0.50 req/s, peaks of 1.6 req/s over 10 s,
  # inter-arrival CV 3.0. Among the 165 windows of 0.4-0.6 req/s, one of the closest to the
  # whole trace's prompt/output length distribution (none is close: NOTES.md, Stage 4).
  # Burstier alternative: 2550000 (peaks 3.1 req/s, CV 5.4).
  window_start_s: 2406000       # trace seconds; inspect any window with `pas trace stats`
  window_duration_s: 1200       # trace seconds
  time_compression: 1.0         # >1 replays faster than real time, same burst shape
  rate_scale: 1.0               # <1 drops requests at random, >1 adds jittered copies
  duplicate_jitter_s: 1.0       # copies from rate_scale > 1 are shifted by up to this much
  skip_failed: true             # drop rows with 0 response tokens (1.8% of BurstGPT: failed upstream)
  # BurstGPT timestamps are whole seconds: ~half of a window's requests share a second
  # with others. true = spread each uniformly within its second (seeded) instead of
  # sending them at the identical instant, an artifact of rounding, not user behaviour.
  spread_within_second: true
  models: []                    # e.g. [ChatGPT] to keep one model's traffic; [] = all
  max_input_tokens: 2048        # clamp (BurstGPT p99 is ~3400 tokens; 2048 takes ~9.5 s to prefill here)
  max_output_tokens: 512        # clamp (BurstGPT p99 ~1500)
```

The comments record why this window was picked and what each transform does; the details are in `trace.py` (page 7). Note that no 20-minute window matches the whole trace's length distribution (NOTES.md, Stage 4), so results are about this window, not BurstGPT in general.

### Lines 107–115: `slo`

```yaml
slo:
  # scaled: TTFT limit = ttft_scale x the TTFT of the same prompt length on an
  #         idle replica (from the capacity profile). Chosen 2026-10-09: on the
  #         laptop CPU, long prompts are slow even unloaded (NOTES.md).
  # fixed:  TTFT limit = ttft_ms for every request.
  mode: scaled
  ttft_scale: 5
  ttft_ms: 2000                 # fixed mode only
  tpot_ms: 100                  # time between output tokens; ~5x the unloaded ~21 ms on the laptop
```

A fixed TTFT limit would fail every long prompt even on an idle replica (prefill on CPU is slow), so the default scales the limit with prompt length. See [SLO](00-index.md#concepts-explained-once-here-pages-link-back) and `slo.py`.

### Lines 117–157: `profiling`

```yaml
profiling:                      # `pas profile startup|capacity` (Stage 3), `pas profile reaction` (Stage 5)
  profiles_dir: profiles        # machine-readable results: profiles/<hardware>/<model>.yaml (committed)
  startup:
    runs: 10                    # replicas started per condition; report median and spread, never one run
    drop_page_cache: false      # true: evict the model file from RAM before each start (cold disk read)
    probe_prompt_tokens: 16     # prompt length of the first/second request sent to each new replica
    probe_output_tokens: 16     # their output length (>= 2, so TPOT is defined)
    ready_timeout_s: 180        # a new replica not Ready within this (+ any emulated delay) is an error
    max_clock_jump_s: 0.02      # wall-vs-monotonic drift above this within a run = the wall clock jumped: run invalid
  capacity:
    # (input tokens, output tokens) request shapes to profile.
    mixes: [[128, 128], [512, 128], [1024, 64], [128, 512]]
    concurrency: [1, 2, 4, 8]   # closed loop: N clients, each sending back to back
    # Open loop: Poisson arrivals at these fractions of the best closed-loop
    # request rate, to find where p95 TTFT/TPOT cross the SLO.
    rate_fractions: [0.5, 0.75, 0.9, 1.0, 1.2]
    # Each step lasts long enough to collect min_requests_per_step requests
    # (a p95 of 4 requests means nothing), but at least min_step_s and at most
    # max_step_s. Steps cut off by max_step_s are flagged as low-count.
    min_requests_per_step: 30
    min_step_s: 20
    max_step_s: 360              # 30 requests at 0.1 req/s (the slowest shapes at half load) need ~300 s
    settle_s: 3                 # idle gap between steps so one step's queue can't leak into the next
    prompts_per_mix: 120        # distinct prompts prepared per shape (reused in a cycle if a step needs more)
  # `pas profile reaction` (Stage 5): how fast Kubernetes' own autoscalers react, step by step.
  # One run: start at cluster.min_replicas with the policy active, hold a constant load
  # (closed loop: `concurrency` requests always in the system) for load_s, stop it, and
  # follow the HPA, the Deployment and the pods until the extra replicas are gone.
  # The policies' own settings are in autoscaler.params.
  reaction:
    policies: [keda, hpa_cpu]
    runs: 3                     # per policy, in ABBA order (keda, hpa_cpu, hpa_cpu, keda, ...)
    concurrency: 8              # keda: ceil(8 / target_per_replica 3) = 3 replicas wanted
    input_tokens: 128
    output_tokens: 256          # ~10-20 s per request under load: the load stays steady
    load_s: 120                 # scale-up worst case ~35 s + startup (~52 s with the emulated delay)
    poll_s: 1                   # how often the HPA, Deployment and pods are read: the timing resolution
  # Session check / drift check: a reference throughput more than this far from the
  # profile's (or from the start of a sweep) is flagged. The laptop varies ~30%
  # between sessions but only 2-5% within one (NOTES.md, Stage 3).
  session_tolerance: 0.10
```
- `runs: 10` and `min_requests_per_step: 30` follow the rule "never report one run": a p95 needs enough samples to mean anything.
- `reaction` (Stage 5) configures `pas profile reaction`: one load step per run against each Kubernetes autoscaler, to time how fast it adds and removes replicas. `concurrency: 8` is chosen against KEDA's target of 3 requests per replica: ceil(8 / 3) = 3 replicas wanted, a clear scale-up from 1 that stays under the 4-replica ceiling. A closed loop keeps exactly 8 requests in the system, so the load is a clean step. `load_s: 120` leaves room for the slowest expected scale-up, and `poll_s: 1` is how finely the timings are resolved.
- `session_tolerance` exists because the laptop's speed varies ~30% between sessions; an experiment re-measures a reference point first and flags drift ([session check](00-index.md#concepts-explained-once-here-pages-link-back)).

### Lines 159–190: policies: autoscaler, victim selection, routing

```yaml
# Pluggable policies (src/pas/plugins.py). Each section: `policy` picks one, and
# `params` holds one settings block per policy, so switching policy needs no other edit.

autoscaler:                     # how many replicas (bounds: cluster.min_replicas / max_replicas)
  # static:  a fixed count, no autoscaler
  # keda:    Kubernetes' HPA fed by KEDA with requests in the system (running + queued) per replica
  # hpa_cpu: Kubernetes' HPA on CPU utilization (the naive baseline: CPU reads ~60% with one
  #          request and ~100% when full, so it can't tell "busy" from "overloaded"; NOTES.md, Stage 5)
  # Planned: ewma_ucb (Stage 6). Both HPA policies run Kubernetes' real controller: its 15 s sync,
  # 10% tolerance and stabilization windows are part of what is measured.
  policy: static
  params:
    static:
      replicas: 2               # this many replicas for the whole run
    keda:
      target_per_replica: 3     # desired = ceil(requests in system / 3): 75% of 4 slots (latency breaks at ~75-90%)
      scale_up_window_s: 0      # HPA stabilization windows (Kubernetes' defaults: 0 up, 300 down)
      scale_down_window_s: 300
      tail_s: 360               # keep recording after the replay: the scale-down window plus draining
    hpa_cpu:
      target_utilization_pct: 70
      scale_up_window_s: 0
      scale_down_window_s: 300
      tail_s: 360

victim_selection:               # which replica to remove on scale-down
  policy: kubernetes_default    # Kubernetes' own choice; ours come with the scale-down research
  params: {}

routing:                        # which replica gets a request
  policy: kube_service          # plain Kubernetes Service load balancing (a pod per connection)
  params: {}
```

- Each section is one decision an autoscaling system makes; `plugins.py` lists what is implemented.
- `params` has one block *per policy* (`params.static.replicas`), not one shared block. To try another policy you change only `policy`; its defaults are already here, and the blocks of unused policies are still validated.
- `victim_selection` and `routing` have only Kubernetes' built-in behaviour today. They are named anyway, so results record which choice produced them once the scale-down research adds alternatives.

### Lines 192–202: `request_action`

```yaml
request_action:                 # what happens to in-flight requests on a removed replica
  # drain: wait until the replica is idle, then stop it (keeps paying for it meanwhile)
  # abort: Kubernetes default; llama.cpp stops generating on SIGTERM and hangs until
  #        SIGKILL 30 s later, so running requests are lost (NOTES.md, Stage 2)
  # Planned: replay, migrate (the architectural change, months 5+)
  policy: drain
  params:
    drain:
      timeout_s: 600            # after this, the pod is killed even if requests are still running
      settle_s: 3               # before checking: lets kube-proxy stop sending new connections
      poll_s: 1                 # how often the hook checks whether the server is idle
```

- This is the choice at the heart of the later scale-down work: what happens to requests still running on the replica being removed.
- `drain` keeps paying for the pod while it finishes; `abort` loses the requests (NOTES.md, Stage 2: llama.cpp hangs on SIGTERM). Replay and migrate are the alternatives to be built.
- `timeout_s` becomes the pod's grace period, so it must exceed the longest request you expect to finish.

## `pyproject.toml`

**What it's for.** Defines the Python package `pas`: its dependencies, the `pas` command, and pytest settings. `uv` reads it to build the environment (`uv run ...`).

### Lines 1–28: package, dependencies, entry point, test settings

```toml
[project]
name = "pas"
version = "0.1.0"
description = "Testbed for measuring GPU waste and SLO violations in elastic LLM serving"
requires-python = ">=3.12"
dependencies = [
    "pydantic>=2.7",   # typed, validated config (one schema for every experiment)
    "pyyaml>=6.0",     # config files are YAML
    "httpx>=0.27",     # async HTTP client with streaming (replayer, smoke test)
    "matplotlib>=3.11.2", # result plots (pas analyze)
]

[project.scripts]
pas = "pas.cli:main"

[dependency-groups]
dev = ["pytest>=8", "pytest-asyncio>=0.23"]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/pas"]

[tool.pytest.ini_options]
testpaths = ["tests"]
asyncio_mode = "auto"
```

- Only four runtime dependencies; Docker, kind, kubectl and Helm are called as programs through `util.run`, not as Python libraries.
- `[project.scripts]` makes `pas` a command that calls `pas.cli.main`.
- The `src/` layout means tests import the installed package, not files that happen to be next to them.
- `asyncio_mode = "auto"` lets `async def` tests run without a decorator on each.

## `src/pas/config.py`

**What it's for.** Turns `base.yaml` plus overrides into one validated `Config` object. `cli.main` calls `load_config` before any command; scripts call it too. Every result folder gets `dump_config`'s output, so a run can be reproduced from one file.

### Lines 1–15: module docstring

```python
"""One config system for everything.

How it works:
  1. Load configs/base.yaml.
  2. Deep-merge each override file on top, in order (later files win).
  3. Apply `--set a.b.c=value` overrides from the command line.
  4. Validate the result against the pydantic schema below.

Validation catches typos early: an unknown key such as `slo.ttft_m` is an
error, not a silently ignored setting. A silently ignored setting is the
classic way to run an expensive experiment with the wrong parameters.

The resolved config (after all merging) is what gets saved with each result,
so a run can be reproduced from that single file.
"""
```

The docstring is the design: merge, override, then validate strictly. The point of strictness is cost: a typo in a setting should fail in a second, not after a two-hour replay with the default value.

### Lines 17–31: imports and paths

```python
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from pas.backends import get_backend
from pas.plugins import validate_plugins
from pas.util import PasError

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_CONFIG = REPO_ROOT / "configs" / "base.yaml"
```

`REPO_ROOT` is two levels above this file (`src/pas/`), so paths in the config are relative to the repo wherever `pas` is run from.

### Lines 34–41: the strict base class

```python
class _Strict(BaseModel):
    # extra="forbid" -> unknown keys are errors (see module docstring).
    model_config = ConfigDict(extra="forbid")


# The schema below declares types and constraints only. Default VALUES live in
# exactly one place, configs/base.yaml, which is always loaded first. Defaults
# repeated here could silently disagree with the YAML.
```

- Every schema below inherits `extra="forbid"`: an unknown key is an error.
- No field has a default. If it did, a key missing from the YAML would silently take a value written in Python, and the two places could disagree. A missing key is an error instead.

### Lines 43–66: `experiment` and `model`

```python
class ExperimentCfg(_Strict):
    name: str
    seed: int
    results_dir: str
    require_ac_power: bool
    max_generator_lag_s: float = Field(gt=0)
    request_timeout_s: float = Field(gt=0)


class ModelCfg(_Strict):
    name: str
    hf_repo: str
    file: str
    local_dir: str

    @property
    def local_path(self) -> Path:
        return REPO_ROOT / self.local_dir / self.file

    def require_local_path(self) -> Path:
        """The weights file, or a PasError telling the user how to get it."""
        if not self.local_path.exists():
            raise PasError(f"model file missing: {self.local_path}\nrun: uv run pas fetch-model")
        return self.local_path
```

`Field(gt=0)` / `Field(ge=0)` are constraints checked at load time. `require_local_path` turns a missing weights file into a message that says which command fixes it.

### Lines 69–83: `backend` and `hardware`

```python
class BackendCfg(_Strict):
    kind: str
    local_host_port: int
    image: str
    port: int
    # Backend-specific knobs. Each backend validates them with its own schema
    # (see ModelServerBackend.Params), because they differ per server.
    params: dict[str, Any]


class HardwareCfg(_Strict):
    profile: str
    cpus_per_replica: float = Field(gt=0)
    memory_per_replica: str
    cpuset: str | None
```

`params: dict[str, Any]` is deliberately loose here: only the backend knows its own flags. `load_config` checks it right after (below).

### Lines 86–115: `cluster`

```python
class ClusterCfg(_Strict):
    provider: str
    name: str
    namespace: str
    initial_replicas: int = Field(ge=0)
    min_replicas: int = Field(ge=0)
    max_replicas: int = Field(ge=1)
    node_image: str | None
    # Whole seconds: Prometheus durations like "0.5s" are invalid.
    scrape_interval_s: int = Field(ge=1)
    llm_host_port: int
    prometheus_host_port: int
    grafana_host_port: int
    monitoring_chart_version: str
    keda_chart_version: str
    metrics_server_chart_version: str
    emulated_startup_delay_s: float = Field(ge=0)

    @model_validator(mode="after")
    def _replica_bounds(self) -> ClusterCfg:
        """min <= initial <= max, checked after all fields are parsed."""
        if not self.min_replicas <= self.initial_replicas <= self.max_replicas:
            raise ValueError(f"need min_replicas <= initial_replicas <= max_replicas, got "
                             f"{self.min_replicas} / {self.initial_replicas} / {self.max_replicas}")
        return self

    @property
    def context(self) -> str:
        """kubectl context name. Always passed explicitly, so pas never touches another cluster."""
        return f"kind-{self.name}"
```

- `@model_validator(mode="after")` checks a rule that involves several fields, once all of them are parsed.
- `context` gives one spelling of the kubectl context. All kubectl/helm calls pass it explicitly, so `pas` can never change another cluster that happens to be the current one.

### Lines 118–138: `trace` and `slo`

```python
class TraceCfg(_Strict):
    name: str
    url: str
    path: str
    window_start_s: float = Field(ge=0)
    window_duration_s: float = Field(gt=0)
    time_compression: float = Field(gt=0)
    rate_scale: float = Field(gt=0)
    duplicate_jitter_s: float = Field(ge=0)
    skip_failed: bool
    spread_within_second: bool
    models: list[str]
    max_input_tokens: int = Field(ge=1)
    max_output_tokens: int = Field(ge=1)


class SloCfg(_Strict):
    mode: Literal["scaled", "fixed"]
    ttft_scale: float = Field(gt=0)
    ttft_ms: float = Field(gt=0)
    tpot_ms: float = Field(gt=0)
```

`Literal["scaled", "fixed"]` rejects any other mode string at load time.

### Lines 141–176: `profiling`

```python
class StartupProfilingCfg(_Strict):
    runs: int = Field(ge=1)
    drop_page_cache: bool
    probe_prompt_tokens: int = Field(ge=1)
    probe_output_tokens: int = Field(ge=2)   # >= 2 so TPOT is defined
    ready_timeout_s: float = Field(gt=0)
    max_clock_jump_s: float = Field(gt=0)


class CapacityProfilingCfg(_Strict):
    mixes: list[tuple[int, int]] = Field(min_length=1)   # (input tokens, output tokens)
    concurrency: list[int] = Field(min_length=1)
    rate_fractions: list[float] = Field(min_length=1)
    min_requests_per_step: int = Field(ge=1)
    min_step_s: float = Field(gt=0)
    max_step_s: float = Field(gt=0)
    settle_s: float = Field(ge=0)
    prompts_per_mix: int = Field(ge=1)


class ReactionProfilingCfg(_Strict):
    policies: list[str] = Field(min_length=1)   # autoscaler policies; checked against autoscalers.HPA_POLICIES
    runs: int = Field(ge=1)
    concurrency: int = Field(ge=1)
    input_tokens: int = Field(ge=1)
    output_tokens: int = Field(ge=1)
    load_s: float = Field(gt=0)
    poll_s: float = Field(gt=0)


class ProfilingCfg(_Strict):
    profiles_dir: str
    startup: StartupProfilingCfg
    capacity: CapacityProfilingCfg
    reaction: ReactionProfilingCfg
    session_tolerance: float = Field(gt=0)
```
Nested sections are nested classes; each level is strict. `ReactionProfilingCfg.policies` is a plain list of names here: whether each name is a Kubernetes autoscaler is checked by the reaction profiler against `autoscalers.HPA_POLICIES`, so the list of those names exists in only one place.

### Lines 179–201: policy sections and the whole config

```python
class PluginCfg(_Strict):
    """Selects one implementation of a pluggable interface; params holds one block per policy.

    The blocks' contents are checked by pas.plugins (each policy has its own schema).
    """

    policy: str
    params: dict[str, dict[str, Any]]


class Config(_Strict):
    experiment: ExperimentCfg
    model: ModelCfg
    backend: BackendCfg
    hardware: HardwareCfg
    cluster: ClusterCfg
    trace: TraceCfg
    slo: SloCfg
    profiling: ProfilingCfg
    autoscaler: PluginCfg
    victim_selection: PluginCfg
    routing: PluginCfg
    request_action: PluginCfg
```

- All four policy sections share `PluginCfg`: a policy name plus a dict of blocks keyed by policy name. The contents of each block are checked in `plugins.py`, because they differ per policy.
- `Config` lists the top-level sections; a misspelled section name is an error like any other key.

### Lines 204–211: `server_url`

```python
def server_url(cfg: Config, target: str) -> str:
    """Base URL of the model server to talk to.

    target "local"   = the single `pas serve` Docker container
    target "cluster" = the Kubernetes Service, which spreads requests over all replicas
    """
    port = {"local": cfg.backend.local_host_port, "cluster": cfg.cluster.llm_host_port}[target]
    return f"http://localhost:{port}"
```

One function decides where requests go, so `smoke`, profilers and replay agree on the port for each target.

### Lines 214–233: `deep_merge` and `parse_set`

```python
def deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge `override` into a copy of `base`. Dicts merge; anything else replaces."""
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def parse_set(expr: str) -> dict:
    """Turn 'a.b.c=3' into {'a': {'b': {'c': 3}}}. The value is parsed as YAML, so 3 -> int, true -> bool."""
    if "=" not in expr:
        raise PasError(f"--set expects key.path=value, got {expr!r}")
    path, raw = expr.split("=", 1)
    value: Any = yaml.safe_load(raw)
    for key in reversed(path.strip().split(".")):
        value = {key: value}
    return value
```

- `deep_merge` lets an override file contain only the keys it changes. Lists are replaced, not appended, so `mixes: [[128, 128]]` means exactly one mix.
- It deep-copies, so merging never modifies `base` (the caller may reuse it).
- `parse_set` reads the value as YAML: `--set cluster.max_replicas=3` gives the integer 3 and `--set trace.models=[ChatGPT]` a list. The key path is split on dots, so keys themselves cannot contain dots.

### Lines 236–253: `load_config` and `dump_config`

```python
def load_config(files: list[str | Path] = (), sets: list[str] = ()) -> Config:
    """base.yaml, then each override file in order, then each --set; validated."""
    data = yaml.safe_load(BASE_CONFIG.read_text())
    for f in files:
        data = deep_merge(data, yaml.safe_load(Path(f).read_text()) or {})
    for s in sets:
        data = deep_merge(data, parse_set(s))
    cfg = Config.model_validate(data)
    # The free-form blocks get their own schemas: backend.params (per backend) and
    # each plug-in's params (per policy). Checked now, so a typo fails at once.
    get_backend(cfg)
    validate_plugins(cfg)
    return cfg


def dump_config(cfg: Config) -> str:
    """The resolved config as YAML: what gets saved next to every result."""
    return yaml.safe_dump(cfg.model_dump(mode="json"), sort_keys=False)
```

- Order: base, then files, then `--set`, so the command line always wins.
- `get_backend(cfg)` builds the backend, which validates `backend.params`; `validate_plugins` does the same for the policy blocks. Both run here so that every command fails at start-up on a bad config, not when it first touches the setting.
- `mode="json"` turns tuples and paths into plain YAML lists and strings, so the saved file loads back with `load_config`.

## `src/pas/plugins.py`

**What it's for.** The registry of pluggable policies: which names exist for each of the four decisions, and the settings schema of each. `config.load_config` calls `validate_plugins`; code that acts on a policy calls `params(cfg, section)` to get its typed settings (`replay.py` for the replica count, `manifests.py` for the drain hook). Interfaces for what each decision means are in `interfaces.py` (page 2).

### Lines 1–20: module docstring

```python
"""Pluggable policies: which implementations exist, and the settings schema of each.

Four config sections choose a policy (see src/pas/interfaces.py for what each
decides):

    autoscaler         how many replicas
    victim_selection   which replica to remove on scale-down
    routing            which replica gets a request
    request_action     what happens to in-flight requests on a removed replica

Each section has `policy: <name>` and `params: {<name>: {...settings...}}`:
one settings block per policy, so switching policy (`--set request_action.policy=abort`)
needs no other edits, and every policy's defaults can live in configs/base.yaml.

`validate_plugins` runs when the config is loaded: an unknown policy name, a
params block for a policy that doesn't exist, or a typo inside a block is an
error immediately, not halfway through an experiment.

To add a policy: write its params schema here and add one line to POLICIES.
"""
```

Why one block per policy, instead of one `params` block for whichever policy is chosen:

- Switching policy is a one-key change. With a single shared block, switching would also require replacing every setting in it, and a leftover setting from the old policy would be an error (or, worse, silently mean something else).
- Every policy's defaults can live in `base.yaml`, keeping "defaults only in base.yaml" true for policies too.
- Comparing policies in one experiment means writing each one's settings once, then only flipping `policy`.


### Lines 22–31: imports

```python
from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from pas.util import PasError

if TYPE_CHECKING:
    from pas.config import Config
```

`TYPE_CHECKING` imports `Config` only for type checkers: `config.py` imports this module, so a real import back would be circular.

### Lines 34–64: settings schemas

```python
class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid")   # a misspelled setting is an error


class NoParams(_Params):
    """A policy without settings."""


class StaticParams(_Params):
    replicas: int = Field(ge=1)       # this many replicas for the whole run


class _HpaParams(_Params):
    """Settings shared by the policies that run Kubernetes' HPA."""
    scale_up_window_s: int = Field(ge=0, le=3600)     # HPA behavior.scaleUp.stabilizationWindowSeconds
    scale_down_window_s: int = Field(ge=0, le=3600)   # HPA behavior.scaleDown.stabilizationWindowSeconds
    tail_s: float = Field(ge=0)                       # recording continues this long after the replay


class KedaParams(_HpaParams):
    target_per_replica: float = Field(gt=0)           # requests in the system (running + queued) per replica


class HpaCpuParams(_HpaParams):
    target_utilization_pct: int = Field(ge=1, le=100)


class DrainParams(_Params):
    timeout_s: int = Field(ge=1)      # Kubernetes kills the pod after this long, drained or not
    settle_s: float = Field(ge=0)     # pause before checking: lets kube-proxy stop sending new connections
    poll_s: float = Field(gt=0)       # how often the drain hook checks whether the server is idle
```

- Same strictness as the main config: unknown keys are errors.
- `NoParams` is the schema of a policy without settings, so it can still be checked (an empty or missing block).
- `DrainParams.timeout_s` is an integer because it becomes Kubernetes' `terminationGracePeriodSeconds`, which takes whole seconds.

### Lines 67–81: `POLICIES`

```python
POLICIES: dict[str, dict[str, type[_Params]]] = {
    "autoscaler": {"static": StaticParams, "keda": KedaParams, "hpa_cpu": HpaCpuParams},
    "victim_selection": {"kubernetes_default": NoParams},
    "routing": {"kube_service": NoParams},
    "request_action": {"drain": DrainParams, "abort": NoParams},
}


def _validate(section: str, policy: str, block: dict) -> _Params:
    """One params block, with errors that name its place in the config (not the schema class)."""
    try:
        return POLICIES[section][policy].model_validate(block)
    except ValidationError as e:
        problems = "; ".join(f"{'.'.join(map(str, err['loc'])) or '(block)'}: {err['msg']}" for err in e.errors())
        raise PasError(f"{section}.params.{policy}: {problems}") from None
```

The single list of what is implemented. Adding a policy is one schema plus one line here; the config accepts the new name everywhere at once. The empty-looking entries for `victim_selection` and `routing` are where the scale-down research will add its own choices.

### Lines 84–100: `params` and `validate_plugins`

```python
def params(cfg: Config, section: str) -> _Params:
    """The validated settings of the policy chosen in `section` (missing block = no settings)."""
    plugin = getattr(cfg, section)
    known = POLICIES[section]
    if plugin.policy not in known:
        raise PasError(f"{section}.policy={plugin.policy!r} is not implemented (available: {', '.join(known)})")
    return _validate(section, plugin.policy, plugin.params.get(plugin.policy, {}))


def validate_plugins(cfg: Config) -> None:
    """Every section names a known policy, and every params block belongs to one and is valid."""
    for section, known in POLICIES.items():
        params(cfg, section)
        for name, block in getattr(cfg, section).params.items():
            if name not in known:
                raise PasError(f"{section}.params.{name}: no such policy (available: {', '.join(known)})")
            _validate(section, name, block)
```

- `params` returns the chosen policy's settings as a typed object (`params(cfg, "autoscaler").replicas`). A missing block is treated as empty, so a policy without settings needs no `{}` in the YAML; a policy *with* required settings then fails with a clear "field required".
- `validate_plugins` also checks blocks of policies that are *not* selected, so a typo in a block you are about to switch to is caught now, not in the next experiment.
- `_validate` turns pydantic's error into a `PasError` that names the place in the config, e.g. `request_action.params.drain: timeout_s: Input should be greater than or equal to 1`, instead of the schema class's name.

## `src/pas/util.py`

**What it's for.** Small helpers every module uses: the user-facing error type, running shell commands, downloading files, polling until something is true, and reading both clocks at once. CLAUDE.md requires all commands to go through `run` and all polling through `wait_until`, so behaviour (echoing, timeouts) is the same everywhere.

### Lines 1–12: docstring and imports

```python
"""Small helpers shared across the package: user-facing errors, shell commands, polling."""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import httpx
```

Standard library plus `httpx` for `download`.

### Lines 15–34: `Stamp` and `now`

```python
class Stamp(NamedTuple):
    """A moment, read from two clocks at once.

    wall  time.time(): comparable with timestamps from other programs (server
          logs, Prometheus), but it can jump when the system clock is corrected
          (WSL re-syncs with Windows; NOTES.md, Stage 3).
    mono  time.monotonic(): never jumps, so durations are computed from it.
    """

    wall: float
    mono: float

    @property
    def offset(self) -> float:
        """wall - mono. Constant unless the wall clock jumped, so a change in it reveals a jump."""
        return self.wall - self.mono


def now() -> Stamp:
    return Stamp(time.time(), time.monotonic())
```

- Both clocks are read together because each answers a different question: wall time lines up with Prometheus and logs, monotonic time gives correct durations ([wall vs monotonic](00-index.md#concepts-explained-once-here-pages-link-back)).
- `offset` lets analysis detect a wall-clock jump during a run: it should stay constant. WSL did jump during Stage 3 (NOTES.md, Stage 3).
- Used by `loadgen.py` to stamp each request and by `deploy/kube.py` to stamp pod events.

### Lines 37–42: `PasError`

```python
class PasError(Exception):
    """An expected failure with a message meant for the user (missing model, wrong cluster, ...).

    `pas` prints the message and exits with status 1, without a Python traceback.
    Unexpected bugs still raise ordinary exceptions and show the full traceback.
    """
```

The split matters for a beginner reading output: a `PasError` is something to fix in your setup (`cli.main` prints one line); a traceback means a bug in `pas`.

### Lines 45–59: `run`

```python
def run(cmd: list[str], *, input: str | None = None, check: bool = True,
        echo: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    """Run a command.

    echo     print the command first, so you can see (and copy) what pas does.
    capture  collect stdout/stderr as text (for commands whose output we parse)
             instead of letting them stream to the terminal.
    check    raise CalledProcessError if the command fails.
    """
    if echo:
        print("  $ " + " ".join(cmd))
    # Flush our own output first, or (when redirected to a file) it appears
    # after the subprocess's output, which writes straight to the file.
    sys.stdout.flush()
    return subprocess.run(cmd, input=input, text=True, check=check, capture_output=capture)
```

- The argument is a list, never a shell string: no quoting bugs, no shell injection.
- `echo` prints each command so you can rerun it by hand when something fails.
- With `check=True`, a failed command raises `CalledProcessError`; `cli.main` prints the command and its captured error output.

### Lines 62–77: `download`

```python
def download(url: str, path: Path) -> None:
    """Download `url` to `path`, streaming 1 MiB at a time (never the whole file in RAM).

    It writes to `<path>.part` and renames at the end; rename is atomic, so a
    half-downloaded file can never be mistaken for a complete one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    print(f"downloading {url}")
    with httpx.stream("GET", url, follow_redirects=True, timeout=60) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for block in r.iter_bytes(1 << 20):
                f.write(block)
    tmp.rename(path)
    print(f"saved {path} ({path.stat().st_size / 1e6:.0f} MB)")
```

Used by `pas fetch-model` and `pas fetch-trace`. The `.part` file plus rename means an interrupted download leaves no file under the real name, so the next run downloads again instead of loading a truncated file.

### Lines 80–97: `wait_until`

```python
def wait_until(check: Callable[[], bool], timeout_s: float, interval_s: float,
               retry_on: tuple[type[BaseException], ...] = ()) -> bool:
    """Call `check()` every `interval_s` until it returns True (-> True) or `timeout_s` passes (-> False).

    Exceptions listed in `retry_on` count as "not yet", for example a server
    that isn't listening yet. Any other exception propagates.
    """
    # monotonic: a clock that never jumps backwards, unlike wall-clock time.
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if check():
                return True
        except retry_on:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval_s)
```

- `check` runs once more after the deadline is reached, so a condition that becomes true just in time still counts.
- `retry_on` names the errors that mean "not ready yet" (for example a connection refused while a server starts). Anything else is a real failure and propagates instead of being retried until the timeout.
- Returns a bool instead of raising, so each caller writes its own error message (which replica, which log to look at).

## `src/pas/stats.py`

**What it's for.** Turns a list of measurements (TTFT of every request, every startup phase) into count, mean, spread and [percentiles](00-index.md#concepts-explained-once-here-pages-link-back). It is how the project follows "never report one run". `loadgen.step_summary`, the startup profiler, `trace.py` and `replay.py` call `summarize`; tables print with `fmt_summary`.

### Lines 1–12: docstring and imports

```python
"""Summary statistics used by every measurement.

One rule for the whole project: never report a single run. Every measured
quantity is summarized as count, mean, spread and percentiles. p50 is the
median ("typical"), p95/p99 are the tail ("the slow 5% / 1%"), which is what
SLOs are written against.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
```

`summarize` takes any `Iterable`, so callers can pass a generator (`r["ttft_s"] for r in ok`) without building a list.

### Lines 15–25: `percentile`

```python
def percentile(sorted_values: list[float], p: float) -> float:
    """p-th percentile (0-100) of an already sorted list, interpolating linearly between neighbours.

    Same definition as numpy's default ("linear"): with 10 values, p50 lies
    halfway between the 5th and 6th smallest.
    """
    if not sorted_values:
        raise ValueError("percentile of an empty list")
    k = (len(sorted_values) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo)
```

- The caller sorts once; `summarize` then asks for five percentiles.
- Linear interpolation: for `[1, 2, 3, 4]`, p50 is at position 1.5, so 2.5.
- With 30 samples, only one or two values lie above p95, so one slow request moves it a lot. That is why load steps have a minimum request count.
- An empty list raises instead of returning 0, which would look like a perfect latency.

### Lines 28–39: `summarize`

```python
def summarize(values: Iterable[float]) -> dict[str, float]:
    """n, mean, std, min, p10, p50, p90, p95, p99, max of the non-None values ({"n": 0} if none)."""
    v = sorted(x for x in values if x is not None)
    if not v:
        return {"n": 0}
    mean = sum(v) / len(v)
    # Sample standard deviation (divides by n-1): the usual estimate from a sample.
    std = math.sqrt(sum((x - mean) ** 2 for x in v) / (len(v) - 1)) if len(v) > 1 else 0.0
    out = {"n": len(v), "mean": mean, "std": std, "min": v[0]}
    out.update({f"p{p}": percentile(v, p) for p in (10, 50, 90, 95, 99)})
    out["max"] = v[-1]
    return out
```

- `None` values are dropped (a failed request has no TTFT, a one-token answer no TPOT); `is not None` keeps genuine zeros.
- `{"n": 0}` is the shape of "no data", and callers check `n`.
- Standard deviation divides by `n - 1` (sample standard deviation); dividing by `n` underestimates spread in small samples such as 10 startup runs. A single value gets `std = 0` with `n = 1` next to it.
- Keys are inserted from small to large, which is the order they appear in saved JSON and YAML.

### Lines 42–48: `flat`

```python
def flat(s: dict[str, float], name: str, percentiles: tuple[int, ...] = (50, 95), digits: int = 4) -> dict:
    """Flatten a summary into named fields: flat(ttft, "ttft") -> {"ttft_p50_s": .., "ttft_p95_s": ..}.

    Missing percentiles (an empty summary, e.g. no TPOT for 1-token outputs)
    become NaN ("not a number"), so the keys are always there.
    """
    return {f"{name}_p{p}_s": round(s.get(f"p{p}", math.nan), digits) for p in percentiles}
```

Produces the flat column names used in per-step and per-run tables. NaN rather than a missing key keeps every row with the same columns, so tables and CSV files line up.

### Lines 51–61: `_num` and `fmt_summary`

```python
def _num(x: float) -> str:
    """3 significant digits, but never scientific notation for large values (2500, not 2.5e+03)."""
    return f"{x:.0f}" if abs(x) >= 100 else f"{x:.3g}"


def fmt_summary(s: dict[str, float], scale: float = 1.0, unit: str = "s") -> str:
    """'p50 1.23s  [p10 1.1 .. p90 1.5]  n=10' for printing tables."""
    if not s.get("n"):
        return "n=0"
    return (f"p50 {_num(s['p50'] * scale)}{unit}  [p10 {_num(s['p10'] * scale)} .. p90 {_num(s['p90'] * scale)}]"
            f"  n={s['n']}")
```

A one-line summary for terminal tables: median plus the p10–p90 range and `n`, so a printed number always comes with its spread and sample size. `scale` and `unit` convert, for example, seconds to milliseconds.
