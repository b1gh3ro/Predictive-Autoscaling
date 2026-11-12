# Model-server backends, the HTTP client, metrics and the policy interfaces

This page covers the code that talks to a model server and reads numbers back from it, plus the interfaces the autoscaling research will plug into.
Read it in order: the backend registry and interface (`backends/`), the one backend that exists (llama.cpp), one timed streaming request (`client.py`), reading a `/metrics` page (`metrics.py`) and Prometheus (`prom.py`), and last the control-plane interfaces (`interfaces.py`).

## `src/pas/backends/__init__.py`

**What it's for.** The backend registry: turns `backend.kind` from the config into a backend object. Everything else (`config.py`, `cli.py`, `deploy/manifests.py`, `deploy/monitoring.py`, the profilers, `replay.py`) calls `get_backend(cfg)` instead of naming `LlamaCppBackend`, so adding vLLM in Phase 2 touches only this file and a new module.

### Lines 1–19: registry

```python
"""Backend registry: config `backend.kind` -> implementation class.

To add a backend (e.g. vLLM in Phase 2): write a ModelServerBackend subclass in
its own module and add it to BACKENDS. The rest of the code depends only on the
ModelServerBackend interface.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pas.backends.base import ModelServerBackend
from pas.backends.llamacpp import LlamaCppBackend
from pas.util import PasError

if TYPE_CHECKING:
    from pas.config import Config

BACKENDS: dict[str, type[ModelServerBackend]] = {b.name: b for b in (LlamaCppBackend,)}
```

- `Config` is imported only for type checking: `config.py` itself imports `get_backend` (to validate `backend.params` while loading), so a real import here would be circular.
- `BACKENDS` is keyed by each class's own `name`, so the name is written once, in the class.

### Lines 22–26: `get_backend`

```python
def get_backend(cfg: Config) -> ModelServerBackend:
    try:
        return BACKENDS[cfg.backend.kind](cfg)
    except KeyError:
        raise PasError(f"unknown backend.kind: {cfg.backend.kind!r} (available: {', '.join(BACKENDS)})") from None
```

An unknown `kind` becomes a `PasError` that lists the valid choices. `from None` hides the internal `KeyError` from the traceback.

## `src/pas/backends/base.py`

**What it's for.** The interface every model server implements, plus the parts that are the same for all OpenAI-compatible servers: building a completion request, parsing the streamed answer, the Kubernetes drain script, and translating metric names. Its docstring states the main rule: the rest of the code uses only *canonical* metric names, so porting to vLLM means one new backend module and no change to controllers or analysis.

### Lines 1–32: docstring and imports

```python
"""The model-server backend interface.

A "backend" is one LLM server implementation (llama.cpp, vLLM, SGLang).
They do the same job but differ in three ways the rest of the system must
not care about:

  1. How to launch them: image, command-line flags, health endpoint.
  2. How to talk to them. All three speak the OpenAI-compatible HTTP API, but
     the details differ: how to force an exact output length, and how many
     tokens arrive in each streamed chunk.
  3. What their Prometheus metrics are called. llama.cpp has
     `llamacpp:requests_deferred`, vLLM has `vllm:num_requests_waiting`, and
     both mean "queue depth".

Point 3 matters most for the research. Controllers, dashboards and analysis
only use the CANONICAL metric names defined below. Porting to vLLM in Phase 2
then means writing one new backend module, with no changes to the autoscaler.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum

from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from pas.config import Config
```

Standard library plus pydantic. `Config` is again a type-checking-only import, to avoid an import cycle.

### Lines 34–39: shared constants

```python
MODEL_MOUNT = "/models"   # directory inside the container where the weights are mounted
# In Kubernetes, every replica's environment has this variable set to its pod
# name (via the downward API), and "$(POD_NAME)" in container args is replaced
# by it. `pas serve` has no such variable; it replaces "$(POD_NAME)" in the
# args with the container name itself before calling docker.
POD_NAME_VAR = "POD_NAME"
```

- `MODEL_MOUNT` is used by both `docker run` and the Kubernetes pod, so the path lives here once.
- `POD_NAME_VAR` is how a replica learns its own name. llama.cpp puts it into its model alias (see `llamacpp.py`), which lets every response say which pod answered (Stage 4). Load imbalance, and later the choice of which replica to remove, need that per-request label.

### Lines 42–60: `Metric`, the canonical names

```python
class Metric(StrEnum):
    """Backend-independent metric names.

    Not every backend exposes every metric. CPU llama.cpp has no real
    "KV-cache usage" or "preemptions", for example. A backend leaves those out
    of its map, and consumers must handle a missing value instead of assuming 0.
    """

    RUNNING = "running_requests"            # requests currently being decoded (in the batch)
    WAITING = "waiting_requests"            # queue depth: accepted but not yet scheduled
    PROMPT_TOKENS_TOTAL = "prompt_tokens_total"          # counter: input tokens processed (prefill)
    GENERATION_TOKENS_TOTAL = "generation_tokens_total"  # counter: output tokens generated (decode)
    KV_USAGE = "kv_cache_usage_ratio"       # 0..1 fraction of KV-cache memory in use
    PREEMPTIONS_TOTAL = "preemptions_total"  # counter: requests evicted from KV cache (vLLM)

    @property
    def is_counter(self) -> bool:
        """Counters only go up (look at their rate); the others are gauges (current values)."""
        return self.value.endswith("_total")
```

- One name per *meaning* (queue depth, tokens generated), independent of any server.
- A missing metric must stay missing. Treating "not exposed" as 0 would make, say, KV usage look idle on llama.cpp; `canonical_metrics` below leaves such entries out.
- `is_counter` uses the Prometheus naming convention (`_total`); see [counter vs gauge](00-index.md#concepts-explained-once-here-pages-link-back).

### Lines 63–77: `ContainerSpec`

```python
@dataclass
class ContainerSpec:
    """Everything needed to run one replica, as `docker run` or as a Kubernetes pod.

    The local `docker run` path and the Kubernetes manifests are both generated
    from this one spec, so the two cannot drift apart.
    """

    image: str
    args: list[str]
    port: int
    health_path: str                 # returns 200 only once the model is loaded and ready
    metrics_path: str = "/metrics"
    model_mount: str = MODEL_MOUNT
    env: dict[str, str] = field(default_factory=dict)
```

The single source of truth for launching a replica (CLAUDE.md: "launch settings only in `container_spec()`"). `health_path` matters for measurements: it marks the boundary between "starting" and "ready" in cold-start profiles (Stage 3).

### Lines 80–95: `StreamChunk`

```python
@dataclass
class StreamChunk:
    """One parsed server-sent-event chunk from a streaming completion.

    A chunk is not always a token. llama.cpp usually sends one token per
    chunk, while vLLM may batch several. TPOT is therefore computed from the
    final token count and the first/last chunk times, not by counting chunks.
    """

    text: str = ""
    done: bool = False
    finish_reason: str | None = None
    completion_tokens: int | None = None   # only present on the final usage chunk
    prompt_tokens: int | None = None
    is_token: bool = False                 # chunk carries newly generated token(s)
    model: str | None = None               # the response's "model" field (see served_by)
```

The server streams its answer as server-sent events (SSE): lines of `data: {json}`. A chunk is one such line, parsed. `model` is kept because llama.cpp is configured to put the pod name there (`served_by`).

### Lines 98–101: `BackendParams`

```python
class BackendParams(BaseModel):
    """Base for each backend's `backend.params` schema. Unknown keys are errors, as in the main config."""

    model_config = ConfigDict(extra="forbid")
```

Base class for each backend's settings schema. `extra="forbid"` turns a typo in `backend.params` into an error instead of a silently ignored key.

### Lines 104–118: class attributes and `__init__`

```python
class ModelServerBackend(ABC):
    name: str = "abstract"
    # Canonical metric -> backend-specific Prometheus metric name.
    metric_map: dict[Metric, str] = {}
    # Each backend sets this to its own BackendParams subclass.
    Params: type[BackendParams] = BackendParams
    # Startup phases as seen in the server's own log, in order: (phase, text of
    # the log line that ENDS that phase). The startup profiler measures the time
    # between consecutive markers, so each backend only declares its markers.
    startup_log_markers: list[tuple[str, str]] = []

    def __init__(self, cfg: Config):
        self.cfg = cfg
        # Validate the free-form `backend.params` dict against this backend's schema.
        self.params = self.Params.model_validate(cfg.backend.params)
```

- Subclasses fill in *data* (`metric_map`, `Params`, `startup_log_markers`); generic code (dashboard, drain hook, startup profiler) reads it. That keeps server-specific facts in one place.
- The params are validated on construction. Since `load_config` calls `get_backend`, a bad setting fails when the config loads, not halfway through an experiment.

### Lines 120–140: what every backend must provide

```python
    @abstractmethod
    def container_spec(self) -> ContainerSpec:
        """How to launch one replica (used for both `docker run` and Kubernetes)."""

    @property
    @abstractmethod
    def max_concurrency(self) -> int:
        """Most requests one replica processes at once (its batch limit); more get queued."""

    @property
    @abstractmethod
    def kv_capacity_tokens(self) -> int:
        """Token positions in one replica's KV cache, shared by all its running requests."""

    @abstractmethod
    def tokenize_request(self, text: str) -> tuple[str, dict]:
        """(path, JSON body) asking the server to tokenize `text` with the model's own tokenizer."""

    @abstractmethod
    def token_count(self, response: dict) -> int:
        """Number of tokens in the server's answer to tokenize_request."""
```

- `max_concurrency` and `kv_capacity_tokens` let generic code reason about one replica's limits. `replay.py` refuses to run when `max_concurrency × (trace.max_input_tokens + trace.max_output_tokens)` does not fit in the KV cache, so a misconfiguration cannot show up as fake SLO violations (NOTES.md, Stage 4).
- The tokenizer pair lets `prompts.py` build prompts of an exact token length with the model's own tokenizer (Stage 3).

### Lines 142–158: `completion_request`

```python
    def completion_request(self, prompt: str, max_tokens: int, ignore_eos: bool = True) -> tuple[str, dict]:
        """(path, JSON body) for a streaming completion of exactly `max_tokens` tokens.

        ignore_eos=True makes the model keep generating past its natural stop.
        This is how a trace's recorded output length is reproduced, whatever
        text the model would have produced.
        """
        body = {
            "model": self.cfg.model.name,
            "prompt": prompt,
            "max_tokens": max_tokens,
            "temperature": 0.0,
            "stream": True,
            "stream_options": {"include_usage": True},   # final chunk reports exact token counts
            "ignore_eos": ignore_eos,
        }
        return "/v1/completions", body
```

- `ignore_eos` plus `max_tokens` reproduce a trace's output length exactly; NOTES.md, Stage 1 confirms it yields `finish_reason=length`.
- `temperature: 0.0` makes runs repeatable.
- `include_usage` asks for a final chunk with exact token counts, which `client.py` uses for TPOT.

### Lines 160–181: `parse_sse_line`

```python
    def parse_sse_line(self, line: str) -> StreamChunk | None:
        """Parse one line of an OpenAI-style SSE stream ('data: {...}')."""
        if not line.startswith("data:"):
            return None
        payload = line[5:].strip()
        if payload == "[DONE]":
            return StreamChunk(done=True)
        obj = json.loads(payload)
        chunk = StreamChunk(model=obj.get("model"))
        if obj.get("choices"):
            c = obj["choices"][0]
            chunk.text = c.get("text", "")
            chunk.finish_reason = c.get("finish_reason")
            # The text can be "" for a real token (part of a multi-byte UTF-8
            # character), so "has a choice and is not the closing chunk" is
            # what defines a token chunk. Some servers (vLLM) put the last token
            # in the same chunk as finish_reason, so non-empty text counts too.
            chunk.is_token = chunk.finish_reason is None or bool(chunk.text)
        if obj.get("usage"):
            chunk.completion_tokens = obj["usage"].get("completion_tokens")
            chunk.prompt_tokens = obj["usage"].get("prompt_tokens")
        return chunk
```

- Non-`data:` lines (blank separators, comments) return `None` and are skipped.
- The `is_token` rule is the subtle part, explained in the comment: empty text can still be a token, and vLLM may send the last token together with `finish_reason`. Getting this wrong shifts TTFT and TPOT.
- `json.loads` raises `ValueError` on a malformed event; `client.py` catches it and records the request as failed.

### Lines 183–206: `drain_script`, why it exists

```python
    def drain_script(self, settle_s: float, poll_s: float) -> str:
        """Shell script that blocks until this server has no running or queued requests.

        Used as the Kubernetes preStop hook for the "drain" request action.
        Kubernetes runs it before sending SIGTERM. Without it, llama.cpp stops
        generating on SIGTERM and hangs until the SIGKILL at the end of the
        grace period, so in-flight requests are lost (measured 2026-10-05: 4 of
        6 requests cut off on a 3 -> 1 scale-down, after a 30 s freeze).

        settle_s and poll_s come from request_action.params.drain (configs/base.yaml).
        `settle_s` first: a terminating pod is removed from the Service, but
        kube-proxy needs a moment to stop sending it new connections. Without
        the pause, a request could slip in right after we decided "idle".

        Fail-safe rules. A drain that ends early silently turns into an abort
        while the run is still labelled "drain", which would corrupt the study:
          - Only "connection refused" (curl exit 7) means the server is gone.
            Timeouts, HTTP errors and other failures are retried.
          - A missing metric counts as BUSY, never idle. If a backend renames
            its metrics, the drain waits until terminationGracePeriodSeconds
            and Kubernetes records a kill. That is visible, unlike an instant
            "idle".
          - Labelled series (vLLM: name{model_name="..."} 3) are summed.
        """
```

This is the scale-down [drain](00-index.md#concepts-explained-once-here-pages-link-back) action, run as a [preStop hook](00-index.md#concepts-explained-once-here-pages-link-back). `deploy/manifests.py` attaches it when `request_action.policy` is `drain`.

- The finding behind it is NOTES.md, Stage 2: without the hook llama.cpp freezes on SIGTERM, and 4 of 6 requests were lost on a 3 → 1 scale-down; with it, 6 of 6 finished.
- The fail-safe rules came from the Stage 2 code review: the whole study compares drain to abort, so a drain that silently ends early would mislabel results. Erring towards "busy" costs only time, and a kill at the grace period is visible in Kubernetes events.
- Research note: while draining, the pod still holds its resources. That cost is exactly what replay or migrate (`interfaces.py`) would try to cut.

### Lines 207–230: `drain_script`, the script

```python
        spec = self.container_spec()
        running, waiting = self.metric_map[Metric.RUNNING], self.metric_map[Metric.WAITING]
        # Sum every sample of metric `n`: the bare name or name{labels}. The
        # value is the first field after the name/labels; a trailing optional
        # timestamp is ignored. Prints nothing if the metric is absent.
        awk_sum = (
            "awk -v n=\"$1\" '"
            "{ name = $0; sub(/[ {].*/, \"\", name) } "
            "name == n { v = $0; sub(/^[^ {]*(\\{.*\\})? +/, \"\", v); split(v, a, \" \"); s += a[1]; f = 1 } "
            "END { if (f) print int(s) }'"
        )
        return f"""\
metric() {{ printf '%s\\n' "$m" | {awk_sum}; }}
sleep {settle_s:g}
while true; do
  m=$(curl -sf -m 5 localhost:{spec.port}{spec.metrics_path}); rc=$?
  [ "$rc" -eq 7 ] && exit 0              # connection refused: server already gone
  if [ "$rc" -eq 0 ]; then
    r=$(metric {running}); q=$(metric {waiting})
    if [ -n "$r" ] && [ -n "$q" ] && [ "$r" -eq 0 ] && [ "$q" -eq 0 ]; then exit 0; fi
  fi
  sleep {poll_s:g}
done
"""
```

- Built from canonical names via `metric_map`, so a vLLM backend reuses it unchanged.
- The `awk` program sums every sample of a metric, with or without labels, and prints nothing when the metric is absent. The `[ -n ... ]` tests then treat "absent" as busy.
- `curl -sf -m 5`: silent, fail on HTTP errors, 5 s timeout. Exit code 7 (connection refused) is the only "server gone" signal.
- `{settle_s:g}` prints `3` rather than `3.0`. `tests/test_drain_script.py` runs this script under `sh` with a fake `curl`, and NOTES.md, Stage 2 records that it works with the image's `mawk`.
- If the server never becomes idle, Kubernetes kills the pod after `terminationGracePeriodSeconds` (`request_action.params.drain.timeout_s`).

### Lines 232–242: `served_by` and `canonical_metrics`

```python
    def served_by(self, chunk: StreamChunk) -> str | None:
        """Which replica produced this response, if the backend can tell (None = unknown).

        Through a Kubernetes Service the client can't see which pod answered;
        each backend needs its own trick to reveal it.
        """
        return None

    def canonical_metrics(self, samples: dict[str, float]) -> dict[Metric, float]:
        """Translate parsed Prometheus samples ({name: value}) into canonical names."""
        return {m: samples[n] for m, n in self.metric_map.items() if n in samples}
```

- `served_by` defaults to "unknown"; each backend supplies its own trick (llama.cpp: the model alias).
- `canonical_metrics` keeps only metrics the server reported, so absent stays absent. `pas smoke` uses it on parsed `/metrics` pages.

## `src/pas/backends/llamacpp.py`

**What it's for.** The only backend today: llama.cpp's `llama-server` on CPU (pinned build b11382). It maps the generic interface onto llama-server's flags, endpoints and metric names. The docstring explains slots, the shared KV pool and why latency is measured on the client; read it first.

### Lines 1–35: docstring and imports

```python
"""llama.cpp `llama-server` backend (CPU, laptop testbed).

How llama-server serves several users at once:
  - It has N "slots" (-np N). Each slot holds one request's state. All busy
    slots are decoded together in one batched forward pass per step
    ("continuous batching": requests join and leave the batch at any step).
    Slots therefore play the role of vLLM's max batch size.
  - The KV cache stores the attention keys/values of every token seen so far
    for each request. It is a pool of `ctx_size` token positions. With
    --kv-unified, all slots share one pool, which is closer to how vLLM pages
    its KV cache. Without it, each slot gets a fixed ctx_size/N partition, and
    a single long request fails even when the pool is mostly empty.
  - A request that arrives while all slots are busy is "deferred" (queued).
    `llamacpp:requests_deferred` is therefore our queue-depth signal.

Limitations compared with vLLM, verified on build b11382:
  - No KV-cache usage gauge and no preemption counter in /metrics.
  - No server-side TTFT/TPOT histograms. Latency must be measured client-side
    by the replayer, which is the more honest measurement anyway because it
    includes network and queueing time.
"""

from __future__ import annotations

from pydantic import Field

from pas.backends.base import (
    MODEL_MOUNT,
    POD_NAME_VAR,
    BackendParams,
    ContainerSpec,
    Metric,
    ModelServerBackend,
    StreamChunk,
)
```

Everything comes from `base.py`; nothing else in the repo imports this module except the registry.

### Lines 38–42: `LlamaCppParams`

```python
class LlamaCppParams(BackendParams):
    threads: int = Field(ge=1)      # CPU threads for decode and prefill: one replica's compute budget
    parallel: int = Field(ge=1)     # slots = max requests decoded together (batch size cap)
    ctx_size: int = Field(ge=1)     # total KV-cache tokens, shared by all slots
    cache_prompt: bool              # reuse KV of earlier prompts (prefix caching)
```

Types and limits only. The values live in `configs/base.yaml` (one source of truth), and `ge=1` rejects zero or negative settings at load time.

### Lines 45–60: name, startup markers, metric names

```python
class LlamaCppBackend(ModelServerBackend):
    name = "llamacpp"
    Params = LlamaCppParams
    # Verified against the b11382 log (NOTES.md, Stage 3).
    startup_log_markers = [
        ("runtime_init", "load_model: loading model"),     # process start -> starts reading the model
        ("weights_load", "load_model: initializing"),      # read/mmap weights, parse vocabulary
        ("context_init", "llama_server: model loaded"),    # threads, KV cache, warmup pass
        ("http_start", "llama_server: listening on"),      # HTTP server up
    ]
    metric_map = {
        Metric.RUNNING: "llamacpp:requests_processing",
        Metric.WAITING: "llamacpp:requests_deferred",
        Metric.PROMPT_TOKENS_TOTAL: "llamacpp:prompt_tokens_total",
        Metric.GENERATION_TOKENS_TOTAL: "llamacpp:tokens_predicted_total",
    }
```

- `startup_log_markers` split a cold start into phases (NOTES.md, Stage 3). Log wording can change between builds, which is one more reason the image is pinned; the profiler fails loudly if a marker is missing.
- `metric_map` has no `KV_USAGE` or `PREEMPTIONS_TOTAL`: llama.cpp does not expose them. `requests_deferred` is the queue depth.

### Lines 62–77: limits, `served_by`, tokenizer

```python
    @property
    def max_concurrency(self) -> int:
        return self.params.parallel

    def served_by(self, chunk: StreamChunk) -> str | None:
        return chunk.model

    @property
    def kv_capacity_tokens(self) -> int:
        return self.params.ctx_size   # with --kv-unified, one pool of ctx_size positions for all slots

    def tokenize_request(self, text: str) -> tuple[str, dict]:
        return "/tokenize", {"content": text}

    def token_count(self, response: dict) -> int:
        return len(response["tokens"])
```

- One replica decodes at most `parallel` requests; all of them share one KV pool of `ctx_size` positions (with `--kv-unified`). `ctx_size` was raised to 10240 so 4 slots × (2048 + 512) tokens fit (NOTES.md, Stage 4).
- `served_by` is just the response's `model` field, made to hold the pod name in `container_spec`.

### Lines 79–109: `container_spec`

```python
    def container_spec(self) -> ContainerSpec:
        p = self.params
        port = self.cfg.backend.port
        args = [
            "-m", f"{MODEL_MOUNT}/{self.cfg.model.file}",
            "--host", "0.0.0.0",                        # listen on all interfaces (needed inside a container)
            "--port", str(port),
            # Model aliases. llama-server accepts any model name in requests and
            # always reports its LAST alias in responses (verified on b11382), so
            # the pod's own name goes last: every response then says which pod
            # served it (see served_by).
            "-a", f"{self.cfg.model.name},$({POD_NAME_VAR})",
            "-t", str(p.threads),                       # decode threads
            "-tb", str(p.threads),                      # prefill threads (keep equal: one CPU budget per replica)
            "-np", str(p.parallel),                     # slots = max concurrent requests in the batch
            "-c", str(p.ctx_size),                      # total KV-cache tokens
            "--kv-unified",                             # one shared KV pool (see module docstring)
            "--metrics",                                # enable Prometheus /metrics
            "--no-webui",
            "--cache-ram", "0",                         # no host-RAM prompt cache (default 8 GiB would blow pod memory limits)
        ]
        if not p.cache_prompt:
            args.append("--no-cache-prompt")
        return ContainerSpec(
            image=self.cfg.backend.image,
            args=args,
            port=port,
            # /health returns 503 while the model loads and 200 once it can serve.
            # This is the boundary between "starting" and "ready" in cold-start measurements.
            health_path="/health",
        )
```

- The alias trick: llama-server reports its last alias, so `$(POD_NAME)` goes last. Kubernetes substitutes the pod name; `pas serve` substitutes the container name.
- `-t` and `-tb` are kept equal so one replica has one fixed CPU budget for both prefill and decode.
- `--cache-ram 0` and (by default) `--no-cache-prompt`: synthetic prompts would otherwise get artificial cache hits, and the default 8 GiB prompt cache would break pod memory limits (NOTES.md, Stage 1). Prefix caching can later become a deliberate experimental variable.
- `/health` returns 503 while loading and 200 when ready; that is the readiness probe and the end of a cold start.

## `src/pas/client.py`

**What it's for.** Sends one streaming completion and times it from the client side. `pas smoke`, the load generator (`loadgen.py`), the profilers and the trace replayer all go through `stream_completion`, so every latency number in the project comes from this one function. The docstring defines [TTFT, TPOT and E2E](00-index.md#concepts-explained-once-here-pages-link-back) exactly.

### Lines 1–21: docstring, imports, timeout

```python
"""Send one streaming completion and time it from the client side.

Latency definitions used throughout the project:
  TTFT (time to first token): request sent -> first generated token received.
                              Includes queueing + prefill (processing the prompt).
  TPOT (time per output token): average gap between later tokens
                              = (t_last - t_first) / (n_tokens - 1).
                              Reflects decode speed, which slows as the batch grows.
  E2E: request sent -> last byte. Roughly TTFT + (n-1) * TPOT.

The replayer (Stage 4) reuses this function for every request.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

import httpx

from pas.backends.base import ModelServerBackend
```

`httpx` is an HTTP client with async support, so one process can keep hundreds of requests in flight.

### Lines 23–39: `RequestResult`

```python
@dataclass
class RequestResult:
    ok: bool
    ttft_s: float | None = None
    tpot_s: float | None = None
    e2e_s: float | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    finish_reason: str | None = None
    served_by: str | None = None   # replica that answered, if the backend can tell
    text: str = ""            # the generated output
    # Arrival time (relative to send) of every streamed chunk that carried a token.
    chunk_times_s: list[float] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)
```

One record per request, saved as JSON by the callers. Latencies are `None` when they could not be measured, never 0. `chunk_times_s` keeps the raw timeline so later analysis can recompute anything, and `served_by` feeds the per-pod request counts in replay summaries.

### Lines 42–75: `stream_completion`, the happy path

```python
async def stream_completion(
    client: httpx.AsyncClient,
    base_url: str,
    backend: ModelServerBackend,
    prompt: str,
    max_tokens: int,
) -> RequestResult:
    path, body = backend.completion_request(prompt, max_tokens, ignore_eos=True)
    res = RequestResult(ok=False)
    # perf_counter is a monotonic clock. Use it for durations, never wall-clock
    # time, which NTP can move backwards mid-request.
    t0 = time.perf_counter()
    try:
        async with client.stream("POST", base_url + path, json=body) as r:
            if r.status_code != 200:
                res.error = f"HTTP {r.status_code}: {(await r.aread())[:200]!r}"
                res.e2e_s = time.perf_counter() - t0
                return res
            async for line in r.aiter_lines():
                chunk = backend.parse_sse_line(line)
                if chunk is None:
                    continue
                now = time.perf_counter() - t0
                if chunk.is_token:
                    res.chunk_times_s.append(now)
                res.served_by = res.served_by or backend.served_by(chunk)
                res.text += chunk.text
                if chunk.finish_reason:
                    res.finish_reason = chunk.finish_reason
                if chunk.completion_tokens is not None:
                    res.completion_tokens = chunk.completion_tokens
                    res.prompt_tokens = chunk.prompt_tokens
                if chunk.done:
                    break
```

- Times are taken with a monotonic clock, relative to the send time ([wall vs monotonic](00-index.md#concepts-explained-once-here-pages-link-back)).
- A non-200 answer is recorded as an error with the first 200 bytes of the body, not raised: one bad request must not stop a load run.
- Only token chunks get a timestamp; the first non-`None` `served_by` wins.

### Lines 76–96: errors and the final numbers

```python
    except (httpx.HTTPError, ValueError) as e:   # ValueError: a malformed JSON event from the server
        # Keep the partial timing: when a request broke, and how many tokens
        # it had received, is data (e.g. work lost to an aborted scale-down).
        res.error = f"{type(e).__name__}: {e}"
        res.e2e_s = time.perf_counter() - t0
        if res.chunk_times_s:
            res.ttft_s = res.chunk_times_s[0]
        return res
    res.e2e_s = time.perf_counter() - t0
    if res.finish_reason is None:
        # Stream closed cleanly but the server never said it was finished.
        res.error = "stream ended without finish_reason"
        res.ttft_s = res.chunk_times_s[0] if res.chunk_times_s else None
        return res
    if res.chunk_times_s:
        res.ttft_s = res.chunk_times_s[0]
        n = res.completion_tokens or len(res.chunk_times_s)
        if n > 1:
            res.tpot_s = (res.chunk_times_s[-1] - res.chunk_times_s[0]) / (n - 1)
    res.ok = True
    return res
```

- A broken stream keeps its partial timing. When a request died and how many tokens it had received is data: it is the work lost by an aborted scale-down.
- A stream that closes without `finish_reason` counts as a failure, so a truncated answer is never mistaken for a complete one.
- TPOT divides by the server's exact token count when available, because a chunk is not always one token (see `StreamChunk`).

### Lines 99–122: the two client kinds

```python
def _timeout(read_timeout_s: float) -> httpx.Timeout:
    # A read timeout: the request is given up when no data arrives for this long
    # (config experiment.request_timeout_s). Connecting must succeed within 5 s.
    return httpx.Timeout(read_timeout_s, connect=5)


def no_reuse_client(timeout_s: float) -> httpx.AsyncClient:
    """An HTTP client that opens a NEW connection for every request (for load).

    Behind a Kubernetes Service, kube-proxy chooses a pod per *connection*, so
    a new connection per request lets the Service balance every request.
    max_keepalive_connections=0 closes each connection after its response.
    Build one client per load run and share it: constructing a client costs
    ~20 ms of CPU, which used to block every other request in flight.
    """
    return httpx.AsyncClient(timeout=_timeout(timeout_s), limits=httpx.Limits(max_keepalive_connections=0))


def single_connection_client(timeout_s: float) -> httpx.AsyncClient:
    """An HTTP client that sends everything over ONE connection, so (behind a
    Service) every call reaches the same pod. `pas smoke` uses it to read that
    pod's metrics before and after its request."""
    return httpx.AsyncClient(timeout=_timeout(timeout_s),
                             limits=httpx.Limits(max_connections=1, max_keepalive_connections=1))
```

- `no_reuse_client` is for load. A [Service](00-index.md#concepts-explained-once-here-pages-link-back) balances connections, not requests, so a new connection per request is what lets it spread the load. The "one client per run" rule is a Stage 4 finding: building a client per request blocked the event loop, and open-loop send lag fell from up to 150 ms to 4 ms after the fix (NOTES.md, Stage 4).
- `single_connection_client` is the opposite: `pas smoke` needs its metric reads and its request to hit the same pod.
- The timeout comes from the config (`experiment.request_timeout_s`, 300 s) because it decides which requests count as failed, so it must be saved with every result. It is a *read* timeout: a request is given up when no data arrives for that long, not after a total deadline, so a slow stream that keeps sending tokens may run longer (Stage 4 saw end-to-end times of 650 s). It is long because one request on a busy CPU replica can legitimately wait minutes for its first token.
- `connect=5`: failing to connect is quick to detect, unlike a slow answer.

## `src/pas/metrics.py`

**What it's for.** A tiny parser for the text a server's `/metrics` page returns. It is for direct checks without Prometheus: today `pas smoke` reads a pod's counters before and after its request. Stored time series come from `prom.py` instead.

### Lines 1–25: docstring, imports, sample pattern

```python
"""Minimal parser for the Prometheus text exposition format.

A /metrics endpoint returns plain text like:

    # HELP llamacpp:prompt_tokens_total Number of prompt tokens processed.
    # TYPE llamacpp:prompt_tokens_total counter
    llamacpp:prompt_tokens_total 1234
    vllm:num_requests_waiting{model_name="x"} 3

Two metric types matter for us:
  - counter: only goes up (total tokens). Its *rate* over time (tokens/sec) is
    what you plot or feed to a controller.
  - gauge: a current value that goes up and down (queue depth, running requests).

Prometheus scrapes these periodically and stores the time series. This
parser is only for quick direct checks of one pod (`pas smoke`; later perhaps
a controller reading a pod directly). Unlabeled and labeled samples are summed per metric name,
which is right for a single-model server.
"""

from __future__ import annotations

import re

_SAMPLE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+(\S+)")
```

The regex captures a metric name, an optional `{labels}` block and the value; anything after the value (an optional timestamp) is ignored. It assumes no `}` inside label values, which holds for the servers used here.

### Lines 28–41: `parse_prometheus_text`

```python
def parse_prometheus_text(text: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        m = _SAMPLE.match(line)
        if not m:
            continue
        name, _labels, value = m.groups()
        try:
            out[name] = out.get(name, 0.0) + float(value)
        except ValueError:
            continue
    return out
```

Comments and unparsable lines are skipped. Samples with the same name are summed across labels, the same rule as the drain script, which is correct for one model per server.

## `src/pas/prom.py`

**What it's for.** The one way the code reads Prometheus (CLAUDE.md: "Prometheus access through `pas.prom.Prometheus`"). Used by `deploy/ops.py` (scrape-target health, waiting for idle replicas), the dashboard queries in `deploy/monitoring.py` (`namespace_selector`), the reaction profiler (series saved with results) and the Stage 2 scripts.

### Lines 1–16: docstring and imports

```python
"""Read data back out of Prometheus over its HTTP API.

Prometheus stores every scraped metric as time series. Three API endpoints are used:
  /api/v1/query        evaluate a PromQL expression *now*, e.g. sum(rate(x[30s]))
  /api/v1/query_range  evaluate it at every step of a time range: a series to save with results
  /api/v1/targets      what Prometheus is scraping, and whether each scrape succeeds

(pas/metrics.py is different: it reads one server's /metrics page directly,
without Prometheus.)
"""

from __future__ import annotations

import httpx

from pas.config import Config
```
Unlike the backend modules, this imports `Config` at runtime; there is no cycle here.

### Lines 19–31: namespace selector and the client

```python
def namespace_selector(cfg: Config) -> str:
    """PromQL label matcher for series from the model-server namespace, e.g. namespace="llm"."""
    return f'namespace="{cfg.cluster.namespace}"'


class Prometheus:
    def __init__(self, cfg: Config, timeout_s: float = 5):
        self.base = f"http://localhost:{cfg.cluster.prometheus_host_port}"
        self.timeout_s = timeout_s
        # How long to wait before trusting a counter: Prometheus holds values as of its
        # last scrape (up to one interval old); two intervals plus slack guarantees a
        # scrape that happened entirely after whatever we are waiting for.
        self.settle_s = cfg.cluster.scrape_interval_s * 2 + 2
```
- `namespace_selector` is the one place the label matcher for "our" pods is written.
- Prometheus is reached through a host port of the kind cluster.
- `settle_s` encodes the measurement rule "wait two scrape intervals before reading counters" (NOTES.md, Stage 2, "Prometheus lag"): with a 5 s interval that is 12 s.

### Lines 33–60: instant queries

```python
    def _get(self, path: str, params: dict) -> dict:
        r = httpx.get(self.base + path, params=params, timeout=self.timeout_s)
        r.raise_for_status()
        try:
            body = r.json()
        except ValueError as e:   # not JSON (e.g. a proxy error page): same handling as an HTTP error
            raise httpx.HTTPError(f"Prometheus returned no JSON: {e}") from e
        if body.get("status") != "success":
            raise httpx.HTTPError(f"Prometheus error: {body.get('error')}")
        return body["data"]

    def query(self, promql: str, at: float | None = None) -> list[tuple[dict[str, str], float]]:
        """Evaluate an instant query -> [(labels, value), ...]. Empty list = no matching series.

        `at`: evaluate as of this Unix time instead of now (e.g. the end of a past run).
        """
        params = {"query": promql} if at is None else {"query": promql, "time": at}
        result = self._get("/api/v1/query", params)["result"]
        return [(s["metric"], float(s["value"][1])) for s in result]

    def query_by(self, promql: str, label: str, at: float | None = None) -> dict[str, float]:
        """Instant query keyed by one label, e.g. query_by('sum by (pod) (...)', 'pod')."""
        return {labels.get(label, ""): v for labels, v in self.query(promql, at)}

    def query_scalar(self, promql: str, at: float | None = None) -> float | None:
        """Instant query expected to return one series (e.g. a sum). None if there is none."""
        result = self.query(promql, at)
        return result[0][1] if result else None
```
- `_get` turns HTTP errors, a body that isn't JSON (e.g. a proxy's error page) and Prometheus-level errors (`status` not `success`, for example a PromQL syntax error) into `httpx.HTTPError`, so a bad query never looks like "no data" and callers that retry on `HTTPError` (`wait_idle`) handle all three.
- `query` returns `(labels, value)` pairs; `query_by` and `query_scalar` are shapes callers need often. An empty result means no matching series, which `query_scalar` reports as `None`, not 0.

### Lines 62–78: range queries and targets

```python
    def query_range(self, promql: str, start: float, end: float,
                    step_s: float) -> list[tuple[dict[str, str], list[tuple[float, float]]]]:
        """Evaluate at start, start + step, ..., end (Unix times) -> [(labels, [(time, value), ...]), ...].

        Each point is the latest scraped value at or before that time, so a
        step finer than the scrape interval shows *when* a new value became
        visible, to within the step. Prometheus refuses more than 11,000 points per series.
        """
        result = self._get("/api/v1/query_range",
                           {"query": promql, "start": start, "end": end, "step": step_s})["result"]
        return [(s["metric"], [(float(t), float(v)) for t, v in s["values"]]) for s in result]

    def targets(self, scrape_pool_prefix: str) -> dict[str, str]:
        """{pod name: health ('up' / 'down' / 'unknown')} for active targets in matching scrape pools."""
        active = self._get("/api/v1/targets", {"state": "active"})["activeTargets"]
        return {t["labels"].get("pod", "?"): t["health"]
                for t in active if t["scrapePool"].startswith(scrape_pool_prefix)}
```
- `query_range` evaluates the same PromQL at every `step_s` between `start` and `end`, giving one list of `(time, value)` points per series. Experiments call it after a run to save the series they need with their results, because Prometheus here keeps data for only 3 days.
- Each point is "the latest scraped value at or before that time". So with a 1 s step, the point where a value changes tells you, to within a second, when the new value became visible in Prometheus. The reaction profiler uses exactly that to time the metric pipeline.
- Prometheus refuses more than 11,000 points per series, which a 1 s step over a ~10-minute run is far below.
- `targets` answers "is Prometheus actually scraping each replica?", keyed by pod name.

## `src/pas/interfaces.py`

**What it's for.** The four decisions an elastic serving system makes, as abstract interfaces: how many replicas, which replica to remove, where to route, and what to do with requests on a removed replica. The first, `AutoscalingPolicy`, is implemented in `policies.py` (page 11). The other three have no implementations yet (the choices are Kubernetes behaviours selected in config, registered in `plugins.py`). They exist now because the later research plugs in here, and the design rule must hold from the start.

### Lines 1–38: docstring and imports

```python
"""Pluggable control-plane interfaces.

These four interfaces are where the later architectural work plugs in:

  AutoscalingPolicy  - how many replicas should exist?              (HPA, KEDA, EWMA-UCB, oracle)
  VictimSelector     - on scale-down, WHICH replicas to remove?      (default, least-remaining-work, ...)
  Router             - which replica gets a new request?             (k8s Service, least-loaded, prefix-aware)
  RequestAction      - what happens to requests on a removed replica? (drain now; replay / migrate later)

DESIGN RULE (important for months 5+): a policy decides from `Observation`
snapshots only (it may remember earlier ones). It never calls Kubernetes,
Prometheus or a simulator itself. Two "environments" build Observations and
apply decisions: the real cluster driver and the discrete-event simulator. That is how the
SAME policy code runs in both. If a policy needs a new signal (for example
per-request remaining tokens), add it to Observation and fill it in both
environments. Do not reach around the interface.

STATUS: AutoscalingPolicy is implemented (src/pas/policies.py) and runs in
both environments: the simulator (sim/engine.py) and the real cluster
(controller.py). The other three still have only Kubernetes' behaviours,
selected in config (registry: plugins.py): the ReplicaSet's own victim
choice, the Service's routing, and drain (preStop hook) or abort on
scale-down. The simulator imitates the victim choice and drain; it routes
to the least-loaded replica (sim/engine.py says why).

Why the victim selector and request action are separate interfaces even
though only defaults exist: the field map suggests the biggest recoverable
waste may be scale-down lag. Replicas are "pinned" by long-running requests
and cannot be removed until those finish. Choosing the replica with the least
remaining work, or moving its requests elsewhere, is exactly the change these
hooks allow without rewriting the autoscaler.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
```

What to take from it:

- **Policies decide from an `Observation` only.** A policy never calls Kubernetes or Prometheus. An *environment* builds the snapshot and applies the decision. There are two: the discrete-event simulator (`sim/engine.py`) and the controller on the real cluster (`controller.py`). So the *same* policy object runs in both, and a result from the simulator is about the code that would run on a cluster. A new signal is added to `Observation` and filled in by both environments.
- "It may remember earlier ones": the implemented policies keep memory between calls (recent recommendations, a smoothed load level), so a policy is not a pure function of one snapshot. The rule is about where its information comes from: a policy reads nothing except the `Observation`s it is handed and changes nothing except its own memory.
- **Status.** Only the autoscaling decision has our own implementations. Victim choice, routing and the request action on the real cluster are still Kubernetes' behaviours; the simulator imitates two of them (it removes replicas in Kubernetes' order and drains them). Routing is the exception: the simulator sends each request to the ready replica with the fewest requests, as an LLM gateway would, while a Kubernetes Service picks a pod per connection and spreads load less evenly. The same router serves every simulated policy, so none is favoured, but it is one more way the simulator differs from the laptop cluster.
- **Victim selection and request action are separate on purpose.** The working hypothesis is that much recoverable waste is scale-down lag: replicas pinned by long requests. Picking the replica with the least remaining work, or replaying or migrating its requests, changes only these hooks, not the autoscaler.

### Lines 41–44: replica phases and in-flight requests

```python
class ReplicaPhase(StrEnum):
    STARTING = "starting"   # scheduled / loading weights; costs resources, serves nothing
    READY = "ready"         # serving
    DRAINING = "draining"   # removed from routing, finishing in-flight work; still costs resources
```

- The phases follow the cost model: STARTING and DRAINING both [hold resources](00-index.md#concepts-explained-once-here-pages-link-back) but only READY serves. Separating them is what lets the study say *where* GPU-hours go.
- `frozen=True` makes snapshots immutable, so a policy cannot change the state it was given.
- `target_output_tokens` is known in replay and simulation but not in production; a policy that uses it is an oracle unless it models the uncertainty.

### Lines 47–84: `ReplicaState` and `Observation`

```python
@dataclass(frozen=True)
class RequestState:
    """An in-flight request, as far as the control plane can see it."""

    request_id: str
    replica_id: str
    arrival_s: float
    prompt_tokens: int
    generated_tokens: int = 0
    # Known exactly in trace replay and in the simulator. In production it is
    # unknown or predicted, so policies must not rely on it unless they model
    # that uncertainty.
    target_output_tokens: int | None = None


@dataclass(frozen=True)
class ReplicaState:
    replica_id: str
    phase: ReplicaPhase
    created_s: float                  # when resources were allocated (cost starts here)
    ready_s: float | None = None      # when it could first serve (None while STARTING)
    running: int = 0                  # requests in the batch
    waiting: int = 0                  # requests queued on this replica
    kv_usage: float | None = None     # 0..1 if the backend exposes it
    inflight: tuple[RequestState, ...] = ()


@dataclass(frozen=True)
class Observation:
    """Everything a policy may look at, at time `now_s`."""

    now_s: float
    replicas: tuple[ReplicaState, ...]
    # Recent demand signals, computed by the environment from metrics:
    arrival_rate: float = 0.0          # requests/s
    prompt_token_rate: float = 0.0     # input tokens/s
    gen_token_rate: float = 0.0        # output tokens/s
    extra: dict = field(default_factory=dict)  # experimental signals, without changing the schema
```

- Per replica: phase, timestamps (cost starts at `created_s`, usefulness at `ready_s`), load, and its in-flight requests. That is what a victim selector needs to estimate remaining work.
- `kv_usage` is optional because llama.cpp does not expose it (see `Metric`).
- `extra` allows trying a signal before committing it to the schema. The implemented policies read most of their inputs from it: `in_system` (requests running + queued, as of the last scrape), `scrape_s` (when that scrape was, so a policy can tell a new sample from a repeated one), `counters` (requests arrived and completed, prompt and output tokens so far: the forecaster's inputs), `utilization` (per ready replica, for the CPU HPA; simulator only) and `future_peak` (the true peak load ahead; simulator only, for the oracle). The first three are filled in by both environments.

### Lines 87–104: scaling, victim and routing policies

```python
class AutoscalingPolicy(ABC):
    period_s: float = 15.0   # how often the environment asks (Kubernetes' HPA: every 15 s)

    @abstractmethod
    def desired_replicas(self, obs: Observation) -> int:
        """Return the target replica count. The environment applies the actuation delays."""


class VictimSelector(ABC):
    @abstractmethod
    def select(self, obs: Observation, n: int) -> list[str]:
        """Choose `n` replica ids to remove."""


class Router(ABC):
    @abstractmethod
    def route(self, obs: Observation, request: RequestState) -> str:
        """Choose a replica id for a new request."""
```

- Each is one method from a snapshot to a decision. `desired_replicas` returns only a target; the environment adds the real delays (startup, drain), so a policy cannot pretend scaling is instant.
- `period_s` is how often the environment should call `desired_replicas`. It is a class attribute with a default of 15 s, the sync period of Kubernetes' HPA; a policy that decides at another pace sets its own value (our controller policies use `control_period_s`, 5 s). The pace belongs to the policy because it is part of what is being compared: a policy asked three times as often reacts sooner. Both environments read it: the simulator schedules its next "policy decides" event `period_s` later, and the cluster controller sleeps that long between decisions. On the cluster `period_s` must equal `cluster.scrape_interval_s` (`Controller` refuses anything else): there each decision reads the counters afresh, so one decision is one metric sample, and the forecasters count their history in samples one scrape interval apart.

### Lines 107–124: request actions

```python
class RequestActionKind(StrEnum):
    DRAIN = "drain"       # let it finish on the old replica (replica stays alive and paid for)
    ABORT = "abort"       # kill it with the replica (the client sees a broken stream)
    REPLAY = "replay"     # cancel and re-submit elsewhere (recompute prefill plus generated tokens)
    MIGRATE = "migrate"   # move its KV cache to another replica and continue (Llumnix-style)


@dataclass(frozen=True)
class RequestPlan:
    request_id: str
    action: RequestActionKind
    target_replica_id: str | None = None


class RequestAction(ABC):
    @abstractmethod
    def plan(self, obs: Observation, victim_id: str) -> list[RequestPlan]:
        """Decide what to do with each in-flight request on a replica being removed."""
```

- The four options trade cost against waste: DRAIN keeps paying for the old replica; ABORT loses the work and breaks the client's stream; REPLAY pays to recompute prefill and the tokens already generated; MIGRATE moves the KV cache (as Llumnix does) and continues. Today only drain and abort exist (`request_action.policy`).
- `plan` returns one `RequestPlan` per request, so a mix is possible (for example, drain nearly finished requests and replay long ones).
