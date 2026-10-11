# Backends, the request client and metrics

This page covers the code that talks to a model server and reads numbers back out of it. Read it in this order: `src/pas/backends/__init__.py` (how a backend is chosen), `src/pas/backends/base.py` (the interface every backend implements, including the preStop drain script), `src/pas/backends/llamacpp.py` (the one backend that exists today), `src/pas/client.py` (one streaming request, timed from the client side), `src/pas/metrics.py` (parsing a server's `/metrics` page), `src/pas/prom.py` (asking Prometheus for stored time series) and finally `src/pas/interfaces.py` (the control-plane interfaces the autoscaler will be built on).

## `src/pas/backends/__init__.py`

**What this file is for.** It is the backend *registry*: given the loaded config, it returns the right backend object for `backend.kind` (today only `"llamacpp"`). Every other module asks this function for "the backend" instead of naming `LlamaCppBackend` directly.

**Where it fits.** Called by `src/pas/config.py` (inside `load_config`, to validate `backend.params` early), `src/pas/cli.py` (`pas serve`, `pas smoke`), `src/pas/deploy/manifests.py` (container spec and drain script for the Deployment), `src/pas/deploy/monitoring.py` (metric names for the Grafana dashboard), `scripts/stage2/*.py`, and several tests. It uses `ModelServerBackend` from `base.py`, `Config` from `config.py` and `PasError` from `util.py`.

### Lines 1–5: docstring and imports

```python
"""Backend registry: config `backend.kind` -> implementation class."""

from pas.backends.base import ModelServerBackend
from pas.config import Config
from pas.util import PasError
```

- Line 1 is the module docstring: a one-line summary that this file maps the config value `backend.kind` to an implementation class.
- `from pas.backends.base import ModelServerBackend`: the abstract base class, used here only as the return type annotation. It tells readers (and type checkers) that callers get "some backend", not a specific one.
- `from pas.config import Config`: the validated config object (a pydantic model).
- `from pas.util import PasError`: the project's "expected error" exception. `pas` prints its message and exits with status 1 without a Python traceback, so a typo in `backend.kind` produces a clean message.

### Lines 8–16: `get_backend`

```python
def get_backend(cfg: Config) -> ModelServerBackend:
    kind = cfg.backend.kind
    if kind == "llamacpp":
        from pas.backends.llamacpp import LlamaCppBackend

        return LlamaCppBackend(cfg)
    # "vllm" and "sglang" are added in Phase 2. Only this registry and a new
    # module change; the rest of the code depends only on ModelServerBackend.
    raise PasError(f"unknown backend.kind: {kind!r} (available: llamacpp)")
```

- `def get_backend(cfg: Config) -> ModelServerBackend:` takes the whole config (backends need more than their own section: the model name, file, port, image) and returns a backend instance.
- `kind = cfg.backend.kind` reads the string from `configs/base.yaml` (`backend.kind: llamacpp`).
- `if kind == "llamacpp":` selects the llama.cpp implementation.
- `from pas.backends.llamacpp import LlamaCppBackend` is a *local* (function-level) import. The module is only loaded when that backend is actually chosen. So adding a future vLLM module (with possibly heavy dependencies) would not slow down or break a laptop run that never selects it.
- `return LlamaCppBackend(cfg)` builds the object. Its `__init__` (in `base.py`) validates `backend.params` against the llama.cpp schema, so a bad param fails here.
- The two comment lines say what changes in Phase 2: a new `elif` here plus a new module. Nothing else in the code base names a concrete backend.
- `raise PasError(f"unknown backend.kind: {kind!r} (available: llamacpp)")`: any other value is an error. `{kind!r}` in an f-string inserts `repr(kind)`, so the value appears in quotes, which makes empty strings or stray spaces visible.

### Design notes

- A registry function is the single place that knows the list of backends. Everything else depends on the abstract `ModelServerBackend`, which is what "porting to vLLM is one new module" means in practice.
- `load_config` in `config.py` calls `get_backend(cfg)` and throws the result away. That is deliberate: it makes `backend.params` typos fail when the config is loaded, not halfway through an experiment.
- Pitfall: a new backend must be added both as a module and as a branch here; forgetting the branch gives the "unknown backend.kind" error, which is at least loud.

## `src/pas/backends/base.py`

**What this file is for.** It defines what a "backend" (one LLM server implementation: llama.cpp now, vLLM/SGLang later) must provide, plus the shared data types: canonical metric names (`Metric`), how to run a replica (`ContainerSpec`), one parsed streaming chunk (`StreamChunk`), and the base for per-backend config schemas (`BackendParams`). It also holds behavior that is identical across OpenAI-compatible servers: building the completion request, parsing the SSE stream, the Kubernetes preStop drain script, and translating metric names, plus the name of the environment variable that tells each replica its own name (`POD_NAME_VAR`) and a hook for finding out which replica answered a request (`served_by`).

**Where it fits.** `llamacpp.py` subclasses `ModelServerBackend` and `BackendParams`. `client.py` uses `completion_request` and `parse_sse_line`. `prompts.py` uses `tokenize_request` and `token_count` to build prompts of an exact token length, and `profiling/startup.py` uses `startup_log_markers` (Stage 3). `deploy/manifests.py` uses `container_spec()` for the Deployment and `drain_script()` for the preStop hook (only when `request_action.policy` is `drain`). `cli.py` uses `container_spec()` for `docker run`, and `canonical_metrics()` plus `Metric` in `pas smoke`. `client.py` calls `served_by()` on every chunk, and `POD_NAME_VAR` is shared by `llamacpp.py`, `cli.py` (`pas serve`) and `deploy/manifests.py` (Stage 4). `deploy/monitoring.py` builds dashboard queries from `metric_map` and `max_concurrency`. `tests/test_drain_script.py` executes the generated drain script under `sh`.

### Lines 1–18: module docstring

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
```

- The docstring names three ways servers differ: how to launch them, request details (forcing an exact output length; tokens per streamed chunk), and metric names (`llamacpp:requests_deferred` vs `vllm:num_requests_waiting`, both meaning queue depth).
- It states the key rule: controllers, dashboards and analysis use only the *canonical* names defined in this file, so a new backend needs no autoscaler changes.

### Lines 20–31: imports and the model mount path

```python
from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from pas.config import Config

MODEL_MOUNT = "/models"   # directory inside the container where the weights are mounted
```

- `from __future__ import annotations` makes all annotations lazy strings. It lets annotations like `StreamChunk | None` refer to classes defined later in the file and keeps annotation evaluation cheap.
- `import json`: used to decode each SSE payload.
- `from abc import ABC, abstractmethod`: `ABC` is the base for *abstract base classes*. A method marked `@abstractmethod` has no usable implementation; Python refuses to create an instance of a class that still has unimplemented abstract methods (`TypeError: Can't instantiate abstract class ...`). That turns "you forgot to implement `container_spec`" into an immediate error.
- `from dataclasses import dataclass, field`: `@dataclass` generates `__init__`, `__repr__` and `__eq__` from annotated class attributes. `field(...)` customizes one attribute (used below for a safe mutable default).
- `from enum import StrEnum`: an enum whose members are also real strings (Python 3.11+). `Metric.WAITING == "waiting_requests"` is true and it can be used directly as a dict key, printed, or written to JSON.
- `from pydantic import BaseModel, ConfigDict`: pydantic validates data against type annotations. Used for the backend params schema.
- `from pas.config import Config`: the config type for annotations and `__init__`.
- `MODEL_MOUNT = "/models"`: the directory inside the container where the model weights are mounted (by `docker run -v` in `cli.py` and by a volume in the Kubernetes manifests). A module constant so the launch flags (`-m /models/<file>`) and the mount point cannot disagree.

### Lines 32–36: `POD_NAME_VAR`, each replica knows its own name

```python
# In Kubernetes, every replica's environment has this variable set to its pod
# name (via the downward API), and "$(POD_NAME)" in container args is replaced
# by it. `pas serve` has no such variable; it replaces "$(POD_NAME)" in the
# args with the container name itself before calling docker.
POD_NAME_VAR = "POD_NAME"
```

- Why this exists (Stage 4): when a trace is replayed through a Kubernetes Service against several replicas, the Service picks a pod for each connection and the client never learns which one. To study load imbalance (and later, which replica to remove on scale-down) every request result should say which replica served it. The first step is that every replica knows its own name.
- `POD_NAME_VAR = "POD_NAME"` is the name of the environment variable (a name=value setting every process inherits from whoever started it) that holds the replica's name. One constant, imported by every file that sets or uses it, so the spelling cannot drift.
- The comment explains who sets it. In Kubernetes, `deploy/manifests.py` uses the *downward API* (a Kubernetes feature that passes facts about a pod, such as its name, into its own containers) to set it to the pod name, e.g. `llm-server-7d9c...-x2k4p`. Under `pas serve` there is no Kubernetes and no such environment variable: `cli.py` replaces the `$(POD_NAME)` text in the arguments with the container name `pas-local` directly before calling docker. Nothing in the local container reads the variable, so it does not need to exist there.
- `$(NAME)` in a container's arguments is Kubernetes syntax: before starting the container, Kubernetes replaces it with the value of the environment variable `NAME`. Docker does not do this, so `pas serve` performs the same replacement itself. That is how `llamacpp.py` can put the pod name into llama-server's command line without knowing it in advance.

### Lines 39–52: `Metric`, the canonical metric names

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
```

- `class Metric(StrEnum):` declares the backend-independent vocabulary.
- The docstring sets an important rule: a backend that does not expose a metric leaves it *out* of its map, and consumers must treat it as missing, never as 0. (A "0% KV usage" that is really "unknown" would mislead a controller.)
- `RUNNING = "running_requests"`: a *gauge* (a value that goes up and down): requests currently in the decode batch.
- `WAITING = "waiting_requests"`: gauge: queue depth, requests accepted but not yet scheduled into the batch.
- `PROMPT_TOKENS_TOTAL`: a *counter* (only goes up): input tokens processed. Processing the prompt is *prefill*.
- `GENERATION_TOKENS_TOTAL`: counter: output tokens generated. Producing tokens one step at a time is *decode*.
- `KV_USAGE = "kv_cache_usage_ratio"`: fraction 0..1 of the KV cache in use. The KV cache stores the attention keys/values of every token seen so far, per request; when it is full, a server cannot admit more work.
- `PREEMPTIONS_TOTAL`: counter: requests evicted from the KV cache to make room (vLLM does this under memory pressure).
- The comments mark counters with `_total`, matching the Prometheus naming convention; `pas smoke` in `cli.py` relies on that suffix to decide whether to print a delta.

### Lines 55–69: `ContainerSpec`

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

- `@dataclass` turns the annotated attributes into constructor parameters.
- The docstring explains why the class exists: `docker run` (in `cli.py`) and the Kubernetes Deployment (in `deploy/manifests.py`) are both generated from this one object, so local and cluster runs cannot drift.
- `image: str`: the container image, pinned to a build tag in the config.
- `args: list[str]`: the server's command-line flags.
- `port: int`: the port the server listens on inside the container.
- `health_path: str`: the endpoint that returns HTTP 200 only once the model is loaded. `pas serve` polls it and the Kubernetes readiness probe uses it, so a pod only gets traffic once it can actually serve.
- `metrics_path: str = "/metrics"`: where Prometheus metrics are served. Fields with defaults must come after fields without.
- `model_mount: str = MODEL_MOUNT`: where the weights directory is mounted.
- `env: dict[str, str] = field(default_factory=dict)`: environment variables. A plain `= {}` default is rejected by dataclasses because one dict would be shared by every instance; `default_factory=dict` calls `dict()` to make a fresh one for each instance.

### Lines 72–87: `StreamChunk`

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

- A dataclass for one parsed *server-sent event* (SSE). With `"stream": true`, the server keeps the HTTP response open and writes lines like `data: {...json...}` as tokens are produced, ending with `data: [DONE]`.
- The docstring explains why "chunk" is not "token": llama.cpp sends one token per chunk, vLLM may batch several, so TPOT (time per output token) is computed from the final token count and first/last chunk times, not by counting chunks.
- `text: str = ""`: the text carried by the chunk.
- `done: bool = False`: true only for the `[DONE]` sentinel.
- `finish_reason: str | None = None`: set on the closing chunk, e.g. `"length"` (hit `max_tokens`) or `"stop"`. `str | None` means "a string or None".
- `completion_tokens` / `prompt_tokens`: exact token counts, present only on the final usage chunk.
- `is_token: bool = False`: whether the chunk carries newly generated token(s); `client.py` records a timestamp only for those.
- `model: str | None = None` (Stage 4): the `"model"` field of the JSON chunk. OpenAI-compatible servers put the model name in every chunk; llama.cpp is set up so that this name is the pod's name (see `llamacpp.py`), and `served_by()` reads it from here.
- All fields have defaults, so `StreamChunk()` is valid and the parser fills fields in afterwards.

### Lines 90–93: `BackendParams`

```python
class BackendParams(BaseModel):
    """Base for each backend's `backend.params` schema. Unknown keys are errors, as in the main config."""

    model_config = ConfigDict(extra="forbid")
```

- A pydantic `BaseModel` that each backend subclasses to declare its `backend.params` schema (llama.cpp: threads, parallel, ctx_size, cache_prompt).
- `model_config = ConfigDict(extra="forbid")`: pydantic's class-level settings. (The name `model_config` is pydantic's, meaning "config of this data model", unrelated to the LLM.) `extra="forbid"` makes unknown keys a validation error, so `parralel: 4` fails loudly instead of being ignored, as in the main config.

### Lines 96–110: `ModelServerBackend` class attributes and constructor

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

- `class ModelServerBackend(ABC):` the abstract interface every backend implements.
- `name: str = "abstract"`: a short identifier; subclasses override it (`"llamacpp"`). Printed by `pas smoke`.
- `metric_map: dict[Metric, str] = {}`: canonical metric to the server's own Prometheus name. This is the whole "translation table" that lets dashboards and the drain script stay backend-agnostic. It is a *class* attribute, so subclasses replace it with their own dict.
- `Params: type[BackendParams] = BackendParams`: `type[X]` means "the class X (or a subclass) itself, not an instance". Each backend points this at its own schema class.
- `startup_log_markers: list[tuple[str, str]] = []` (Stage 3) and its comment: a list of `(phase name, log text)` pairs. A model server prints log lines while it starts (reading weights, allocating the KV cache, opening its HTTP port). The startup profiler (`src/pas/profiling/startup.py`) reads the pod's log with timestamps, finds the first line containing each marker text, and computes each phase as the time from the previous marker to this one. The comment's key point: a marker is the line that *ends* its phase. This splits "the replica took 2 s to start" into parts, for example how much is weight loading (which on GPUs dominates and could be sped up by caching) and how much is runtime setup. The log lines are server-specific, so they belong to the backend (one source of truth per fact); the profiler logic stays generic. The empty default means "no breakdown known"; if a marker is never found in the log, the profiler raises a `PasError` naming `backend.startup_log_markers`, so a server upgrade that rewords its log fails loudly.
- `def __init__(self, cfg: Config):` stores the config on the instance.
- `self.params = self.Params.model_validate(cfg.backend.params)`: in the config, `backend.params` is a free-form dict (the main schema cannot know each backend's keys). `model_validate` checks that dict against this backend's schema and returns a typed object, so later code writes `self.params.parallel` with a guaranteed `int >= 1`. `self.Params` looks up the class attribute, which resolves to the subclass's schema.

### Lines 112–119: the two abstract members

```python
    @abstractmethod
    def container_spec(self) -> ContainerSpec:
        """How to launch one replica (used for both `docker run` and Kubernetes)."""

    @property
    @abstractmethod
    def max_concurrency(self) -> int:
        """Most requests one replica processes at once (its batch limit); more get queued."""
```

- `@abstractmethod def container_spec(self) -> ContainerSpec:` every backend must say how to launch one replica. The body is only a docstring, which is a valid function body.
- `@property` then `@abstractmethod` on `max_concurrency`: `@property` makes a method read like an attribute (`backend.max_concurrency`, no parentheses). Stacking `@abstractmethod` under it makes the property mandatory. The order matters: `@property` must be outermost.
- `max_concurrency` is the most requests one replica processes at once (its batch limit); anything beyond is queued. `deploy/monitoring.py` uses it to draw the "slots" line on the dashboard.

### Lines 121–124: `kv_capacity_tokens`

```python
    @property
    @abstractmethod
    def kv_capacity_tokens(self) -> int:
        """Token positions in one replica's KV cache, shared by all its running requests."""
```

- A third required property, read like an attribute (`backend.kv_capacity_tokens`), with the same `@property` over `@abstractmethod` stacking as `max_concurrency`.
- It answers: how many tokens fit in one replica's KV cache in total? Every running request occupies one KV position per token (its prompt plus the tokens generated so far), and all running requests share this pool.
- Why it exists: the trace replayer (`src/pas/replay.py`, page 08) checks before it starts that `max_concurrency x (max_input_tokens + max_output_tokens)` fits into it. If it did not, a burst of long requests could run out of KV space and fail or get cut short, and those failures would be a configuration mistake, not an autoscaling effect. The check makes that mistake fail loudly at the start instead of hiding in the results.
- It is abstract (every backend must answer) because each server sizes its cache differently: llama.cpp from `ctx_size`, vLLM from the GPU memory left after loading the weights.

### Lines 126–132: the tokenizer pair (Stage 3)

```python
    @abstractmethod
    def tokenize_request(self, text: str) -> tuple[str, dict]:
        """(path, JSON body) asking the server to tokenize `text` with the model's own tokenizer."""

    @abstractmethod
    def token_count(self, response: dict) -> int:
        """Number of tokens in the server's answer to tokenize_request."""
```

- Two more required methods, added for the capacity and startup profilers. A *tokenizer* splits text into the model's tokens (whole words, word pieces, punctuation); each model has its own. The profilers need prompts of an *exact* token length (say 512 input tokens), and the only reliable way to count tokens is to ask the model's own tokenizer, which the server exposes over HTTP.
- `tokenize_request(text)` returns the request to send: the URL path and the JSON body. It follows the same pattern as `completion_request` below: the backend builds the request, and the caller (`PromptFactory` in `src/pas/prompts.py`) sends it with its own HTTP client. So the backend never does network I/O and stays easy to test.
- `token_count(response)` reads the token count out of the server's JSON answer, because each server's answer looks different.
- They are `@abstractmethod` without a shared default because there is no standard endpoint: llama.cpp has `/tokenize`, vLLM has its own. A backend that forgets them cannot be instantiated at all, so the gap shows up at config load (`load_config` creates the backend once), not halfway through a profile.

### Lines 134–150: `completion_request`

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

- Returns a tuple `(path, JSON body)` for a streaming completion of exactly `max_tokens` tokens. It is a plain method with a default implementation, so backends only override it if their API differs.
- The docstring: `ignore_eos=True` makes the model keep generating past its natural end-of-sequence token. That is how a trace's recorded output length is reproduced, whatever text comes out. NOTES.md (Stage 1) confirmed it gives `finish_reason=length`.
- `"model": self.cfg.model.name`: the model name the server was started with (`-a` flag in llama.cpp).
- `"prompt": prompt`: raw text, using the `/v1/completions` endpoint (not chat), so no chat template adds hidden tokens.
- `"max_tokens": max_tokens`: output length cap.
- `"temperature": 0.0`: greedy decoding, deterministic text.
- `"stream": True`: ask for SSE streaming, required to measure time to first token.
- `"stream_options": {"include_usage": True}`: ask the server to send a final chunk with exact `usage` token counts, so the client does not have to count chunks.
- `"ignore_eos": ignore_eos`: not part of the OpenAI spec, but llama.cpp and vLLM both accept it.
- `return "/v1/completions", body`: a tuple without parentheses. With the default config, `completion_request("hi", 4)` returns `('/v1/completions', {'model': 'qwen2.5-0.5b-instruct', 'prompt': 'hi', 'max_tokens': 4, 'temperature': 0.0, 'stream': True, 'stream_options': {'include_usage': True}, 'ignore_eos': True})`.

### Lines 152–164: `parse_sse_line`, first half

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
```

- Takes one text line of the stream and returns a `StreamChunk`, or `None` for lines that carry nothing (blank separator lines between events, `: comment` keep-alive lines).
- `if not line.startswith("data:"): return None`: in SSE, each event's content is on a `data:` line; events are separated by blank lines.
- `payload = line[5:].strip()`: slice off the 5 characters `data:` and surrounding whitespace (the space after the colon is optional in SSE).
- `if payload == "[DONE]": return StreamChunk(done=True)`: the OpenAI-style end-of-stream sentinel.
- `obj = json.loads(payload)`: decode the JSON object.
- `chunk = StreamChunk(model=obj.get("model"))`: start with all defaults except `model`, copied from the JSON (`None` if the server did not send one).
- `if obj.get("choices"):` the usage-only final chunk can have an empty `choices` list; `.get` returns `None` if the key is missing, and an empty list is falsy, so both skip this block.
- `c = obj["choices"][0]`: one prompt per request, so only the first choice matters.
- `chunk.text = c.get("text", "")` and `chunk.finish_reason = c.get("finish_reason")`: copy the fields, tolerating their absence.

### Lines 165–173: `parse_sse_line`, deciding "is this a token?"

```python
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

- The comment explains a subtle case: a real token can have empty `text` because it is only part of a multi-byte UTF-8 character (e.g. half an emoji). So "empty text" cannot mean "not a token".
- `chunk.is_token = chunk.finish_reason is None or bool(chunk.text)`: a choice chunk without a finish reason is a token chunk; the closing chunk (with `finish_reason`) counts only if it also carries text, which vLLM may do with the last token. Tried on sample lines: `{"choices":[{"text":"Hi","finish_reason":null}]}` gives `is_token=True`; `{"choices":[{"text":"","finish_reason":"length"}],"usage":{...}}` gives `is_token=False`.
- `if obj.get("usage"):` the final chunk carries `{"usage": {"completion_tokens": N, "prompt_tokens": M}}`; copy both counts.
- `return chunk`.

### Lines 175–197: `drain_script` signature and docstring

```python
    def drain_script(self, settle_s: float = 3, poll_s: float = 1) -> str:
        """Shell script that blocks until this server has no running or queued requests.

        Used as the Kubernetes preStop hook for the "drain" request action.
        Kubernetes runs it before sending SIGTERM. Without it, llama.cpp stops
        generating on SIGTERM and hangs until the SIGKILL at the end of the
        grace period, so in-flight requests are lost (measured 2026-10-05: 4 of
        6 requests cut off on a 3 -> 1 scale-down, after a 30 s freeze).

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

- `drain_script(self, settle_s=3, poll_s=1) -> str` returns *shell script text*, not Python behavior. `deploy/manifests.py` puts it in the pod as a Kubernetes **preStop hook**: `["sh", "-c", script]`. When a pod is deleted (e.g. on scale-down), Kubernetes runs the preStop hook inside the container first, waits for it to finish (up to `terminationGracePeriodSeconds`, here `drain_timeout_s` = 600 s from the config), and only then sends SIGTERM.
- The docstring records why this exists (NOTES.md, Stage 2, "Key finding"): without it, llama.cpp stops generating on SIGTERM but keeps connections open until SIGKILL at the end of the 30 s grace period; on a 3 to 1 scale-down, 4 of 6 in-flight requests were cut off. With the hook, 6/6 completed.
- `settle_s`: when a pod starts terminating it is removed from the Service, but kube-proxy (the node component that routes Service traffic) needs a moment to stop sending it new connections. Sleeping first avoids declaring "idle" just before a late request arrives.
- Fail-safe rules: ending a drain early silently turns it into an abort while results are still labelled "drain", corrupting the study. So: only curl exit code 7 ("connection refused") means the server is gone; any other failure is retried. A missing metric counts as BUSY: a renamed metric makes the drain wait until Kubernetes kills the pod at the grace period, which is visible in events, rather than ending instantly. Labelled series (vLLM style `name{model_name="..."} 3`) are summed. These rules came from the code review recorded in NOTES.md (findings 1 and 2).

### Lines 198–208: metric names and the awk program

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
```

- `spec = self.container_spec()`: to know the port and metrics path.
- `running, waiting = self.metric_map[Metric.RUNNING], self.metric_map[Metric.WAITING]`: the server-specific names, e.g. `llamacpp:requests_processing` and `llamacpp:requests_deferred`. Square-bracket lookup (not `.get`) means a backend without these metrics fails here with `KeyError` rather than producing a script that can never succeed.
- The comment describes the awk program: sum every sample of metric `n` (bare name or `name{labels}`), take the first field after the name/labels as the value (ignoring an optional trailing timestamp), print nothing if absent.
- `awk_sum = ( ... )`: adjacent string literals inside parentheses are joined into one string by Python. This is a plain string (not an f-string), so its `{ }` are literal braces. `\"` is a Python escape for `"`, and `\\{` becomes `\{` in the output. The generated text (seen by running `drain_script()`) is: `awk -v n="$1" '{ name = $0; sub(/[ {].*/, "", name) } name == n { v = $0; sub(/^[^ {]*(\{.*\})? +/, "", v); split(v, a, " "); s += a[1]; f = 1 } END { if (f) print int(s) }'`
- awk basics: awk reads input line by line and runs `pattern { action }` rules on each line. `$0` is the whole line. Variables start as empty/0.
- `awk -v n="$1"`: set awk variable `n` to the shell function's first argument (the metric name). Quoting `"$1"` keeps it one word.
- Rule 1, `{ name = $0; sub(/[ {].*/, "", name) }`: no pattern, so it runs for every line. Copy the line into `name`, then `sub(regex, replacement, var)` replaces the first match in `var`. The regex `[ {].*` means "a space or `{`, then everything after it". Deleting that leaves just the metric name: `llamacpp:requests_processing{slot="0"} 1` becomes `llamacpp:requests_processing`. Comment lines (`# TYPE ...`) become `#`, which never equals a metric name.
- Rule 2, pattern `name == n`: exact string equality, so `llamacpp:requests_processing_total` is not confused with `llamacpp:requests_processing` (a test checks this). Action: `v = $0`, then `sub(/^[^ {]*(\{.*\})? +/, "", v)` removes the prefix. The regex reads: `^` start of line; `[^ {]*` any run of characters that are not space or `{` (the name); `(\{.*\})?` an optional group: a literal `{`, anything, a literal `}` (the labels; `?` makes the group optional; `.*` is greedy so it reaches the last `}`); ` +` one or more spaces. What remains starts with the value. `split(v, a, " ")` splits on spaces into array `a`, so `a[1]` is the value and a possible timestamp in `a[2]` is ignored. `s += a[1]` adds it to the sum (awk converts strings to numbers, which handles `1.0` and `1e+00`). `f = 1` records "found".
- Rule 3, `END { if (f) print int(s) }`: runs after the last line. Print only if the metric was found; otherwise print nothing (that empty output is how "missing" reaches the shell). `int(s)` truncates to an integer because the shell test `[ "$r" -eq 0 ]` only compares integers and would error on `0.0`.
- The awk program is wrapped in single quotes in the shell so `$0` and `$1` inside it are not expanded by the shell.

### Lines 209–221: the shell script itself

```python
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

- `return f"""\` starts a triple-quoted f-string; the trailing backslash swallows the first newline so the script starts at `metric()`. In an f-string, `{...}` inserts a value and `{{`/`}}` produce literal braces. With the default config the output is the script shown line by line below.
- `metric() {{ printf '%s\\n' "$m" | {awk_sum}; }}` renders as `metric() { printf '%s\n' "$m" | awk ...; }`: a shell function. It prints the saved metrics text `$m` and pipes it to awk. `printf '%s\n'` is used instead of `echo` because `echo` may interpret backslashes or options differently between shells; `printf` prints the text exactly. `"$m"` in quotes keeps newlines. The `;` before `}` is required in sh when the body is on one line.
- `sleep {settle_s:g}`: the settle pause. `:g` is a number format that drops pointless decimals, so `3` prints as `3` and `0.01` as `0.01` (sh `sleep` accepts both on Linux).
- `while true; do ... done`: loop until an `exit`.
- `m=$(curl -sf -m 5 localhost:{spec.port}{spec.metrics_path}); rc=$?`: `$(...)` is *command substitution*: run the command and capture its standard output into `m`. `$?` is the exit status of the last command; for an assignment from `$(...)`, that is curl's exit status, saved in `rc` before anything overwrites it. curl flags: `-s` silent (no progress bar), `-f` fail on HTTP errors (status >= 400 gives exit code 22 instead of printing the error page), `-m 5` give up after 5 seconds (exit 28). It targets `localhost` because the hook runs inside the pod's own network namespace. Rendered: `localhost:8080/metrics`.
- `[ "$rc" -eq 7 ] && exit 0`: `[ ... ]` is the `test` command; `-eq` compares integers. `&&` runs the right side only if the left succeeded. curl exit code 7 means "failed to connect" (connection refused): nothing listens on the port, so the server is already gone and there is nothing to drain. The trailing `#` comment is part of the script.
- `if [ "$rc" -eq 0 ]; then`: only trust a successful scrape. Codes 22, 28 and others fall through to `sleep` and retry.
- `r=$(metric {running}); q=$(metric {waiting})`: call the shell function with each metric name; rendered `metric llamacpp:requests_processing`. `r` and `q` are integers, or empty if the metric is missing.
- `if [ -n "$r" ] && [ -n "$q" ] && [ "$r" -eq 0 ] && [ "$q" -eq 0 ]; then exit 0; fi`: `-n` means "string is non-empty". Exit 0 (success, Kubernetes proceeds to SIGTERM) only if both metrics exist and both are zero. Because the `-n` checks come first and `&&` short-circuits, an empty value never reaches `-eq` and a missing metric always means "keep waiting" (busy). Waiting requests matter as much as running ones: a queued request would otherwise be lost.
- `fi`, `sleep {poll_s:g}`, `done`: end the `if`, wait one poll interval (1 s), loop.
- The closing `"""` ends the string with a final newline.
- `tests/test_drain_script.py` runs exactly this script with `sh -c`, putting a fake `curl` first on `PATH` that replays scripted exit codes and bodies, to check waiting, retries on 22/28, exit on 7, label summing, float formats, and missing-metric-is-busy. NOTES.md records that the server image uses `mawk`, and the script parses correctly there too.

### Lines 223–229: `served_by`, which replica answered

```python
    def served_by(self, chunk: StreamChunk) -> str | None:
        """Which replica produced this response, if the backend can tell (None = unknown).

        Through a Kubernetes Service the client can't see which pod answered;
        each backend needs its own trick to reveal it.
        """
        return None
```

- `served_by(chunk)` (Stage 4) returns the name of the replica that produced a streamed response, or `None` when the backend has no way to tell. `client.py` calls it for every chunk and stores the first non-`None` answer in `RequestResult.served_by`.
- The docstring says why this is a per-backend method. A Kubernetes Service forwards each connection to some pod, and the HTTP response carries no standard field naming that pod. Each server needs its own trick: llama.cpp reports a configurable model alias (see `llamacpp.py`); vLLM in Phase 2 may need another one (for example a response header).
- The default `return None` is honest: unknown, rather than a guess. Analysis code must accept `None`.

### Lines 231–233: `canonical_metrics`

```python
    def canonical_metrics(self, samples: dict[str, float]) -> dict[Metric, float]:
        """Translate parsed Prometheus samples ({name: value}) into canonical names."""
        return {m: samples[n] for m, n in self.metric_map.items() if n in samples}
```

- Takes parsed Prometheus samples (`{server_name: value}`, from `metrics.parse_prometheus_text`) and returns `{Metric: value}`.
- The dict comprehension loops over `metric_map.items()` (canonical `m`, server name `n`) and keeps only names present in `samples`. A metric the server did not report is *absent* in the result, never 0, matching the rule in `Metric`'s docstring (`tests/test_stage1.py` asserts `Metric.KV_USAGE not in canon`).

### Design notes

- The split is: what differs between servers is abstract or a class attribute (`container_spec`, `max_concurrency`, `tokenize_request`, `token_count`, `metric_map`, `Params`, `startup_log_markers`); what is the same for OpenAI-compatible servers has a default implementation (`completion_request`, `parse_sse_line`, `drain_script`, `canonical_metrics`, and `served_by`, whose default is "unknown"). A vLLM module overrides only what is truly different.
- The drain script is built from canonical names, so vLLM reuses it unchanged; NOTES.md notes that whether vLLM drains on its own on SIGTERM still has to be checked in Phase 2.
- Fail-safe over fail-fast in the drain: the costly failure is an early "idle" that silently corrupts results, so every doubtful case (timeouts, HTTP errors, missing metric) is treated as busy. The worst case becomes a visible kill at `drain_timeout_s`.
- Pitfalls: `int(s)` truncates, so a fractional gauge below 1 would read as 0 (fine for request counts, which are whole numbers). `metric_map` is a mutable class attribute; subclasses must *assign* their own dict, never mutate the base one. The drain needs `curl`, `awk` and `sh` inside the server image.
- The `settle_s` of 3 s is a guess; NOTES.md lists "does it fully cover kube-proxy propagation under load?" as an open question for Stage 5.

## `src/pas/backends/llamacpp.py`

**What this file is for.** The concrete backend for llama.cpp's `llama-server`, used on the laptop (CPU). It declares the llama.cpp-specific params schema, names the log lines that mark its startup phases, maps canonical metrics to llama.cpp's metric names, says how to ask the server to count tokens, and builds the command line for one replica.

**Where it fits.** Created only by `get_backend` in `backends/__init__.py`. It imports `MODEL_MOUNT`, `POD_NAME_VAR`, `BackendParams`, `ContainerSpec`, `Metric`, `ModelServerBackend` and `StreamChunk` from `base.py`. Its values come from the `backend:` and `model:` sections of `configs/base.yaml`. Its `ContainerSpec` feeds `pas serve` (`cli.py`) and the Kubernetes Deployment (`deploy/manifests.py`).

### Lines 1–21: module docstring (how llama-server serves many users)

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
```

- *Slots* (`-np N`): each slot holds one request's state. All busy slots are decoded together in one batched forward pass per step. *Continuous batching* means requests join and leave the batch at any step instead of waiting for a whole batch to finish. Slots play the role of vLLM's max batch size.
- *KV cache*: per request, the attention keys/values of every token so far, so they are not recomputed each step. llama.cpp has a pool of `ctx_size` token positions. With `--kv-unified`, all slots share one pool (closer to vLLM's paged KV cache); without it each slot gets a fixed `ctx_size/N` slice and one long request can fail while the pool is mostly empty.
- A request arriving while all slots are busy is *deferred* (queued), so `llamacpp:requests_deferred` is the queue-depth signal.
- Limitations verified on build b11382: no KV-usage gauge, no preemption counter, no server-side TTFT/TPOT histograms. Latency is measured client-side (`client.py`), which also includes network and queueing time.

### Lines 23–35: imports

```python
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

- `from __future__ import annotations`: lazy annotations, as in `base.py`.
- `from pydantic import Field`: `Field(ge=1)` adds a constraint, "greater than or equal to 1".
- The `base.py` import brings in everything this backend builds on. It grew to seven names in Stage 4 (`POD_NAME_VAR` and `StreamChunk` are new), so it is written one name per line inside parentheses: parentheses let a Python statement span several lines, and one name per line keeps future diffs to one line each (this is the layout the `ruff` formatter produces).

### Lines 38–42: `LlamaCppParams`

```python
class LlamaCppParams(BackendParams):
    threads: int = Field(ge=1)      # CPU threads for decode and prefill: one replica's compute budget
    parallel: int = Field(ge=1)     # slots = max requests decoded together (batch size cap)
    ctx_size: int = Field(ge=1)     # total KV-cache tokens, shared by all slots
    cache_prompt: bool              # reuse KV of earlier prompts (prefix caching)
```

- Subclasses `BackendParams`, so unknown keys are errors. These four keys are what `backend.params` must contain for llama.cpp.
- `threads: int = Field(ge=1)`: CPU threads; one replica's compute budget. A `Field(...)` without a default value is still required.
- `parallel: int = Field(ge=1)`: number of slots, the batch size cap.
- `ctx_size: int = Field(ge=1)`: total KV-cache tokens shared by all slots.
- `cache_prompt: bool`: whether to reuse the KV of earlier prompts (prefix caching). Required, no default.

### Lines 45–54: class header and `startup_log_markers`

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
```

- `class LlamaCppBackend(ModelServerBackend):` the concrete backend.
- `name = "llamacpp"` and `Params = LlamaCppParams`: override the base class attributes; `__init__` in the base class then validates `backend.params` with `LlamaCppParams`.
- `startup_log_markers` (Stage 3) fills in the base class's list with four llama-server log texts. Each pair is (phase name, text of the log line that ends the phase), and each phase runs from the previous marker (or, for the first one, the server's first log line) to this one. The comment on line 40 matters: these strings were checked against a real log of the pinned build b11382, and log wording can change between builds, which is one more reason the image is pinned.
- `("runtime_init", "load_model: loading model")`: from the process starting until it begins loading the model: parsing flags, setting up the CPU backend and thread pools.
- `("weights_load", "load_model: initializing")`: reading the GGUF file. llama.cpp *memory-maps* it (`mmap`: the file is mapped into the process's address space and pages are read from disk, or from the page cache, as they are touched) and parses the vocabulary. This is the phase that on a GPU becomes "copy the weights into GPU memory", the dominant part of a ~50 s GPU startup.
- `("context_init", "llama_server: model loaded")`: creating the inference context: worker threads, allocating the KV cache (`ctx_size` tokens), and a warm-up pass through the model.
- `("http_start", "llama_server: listening on")`: the HTTP server is open. After this the readiness probe can succeed, and the profiler measures the remaining gap until Kubernetes marks the pod Ready separately.

### Lines 55–60: `metric_map`

```python
    metric_map = {
        Metric.RUNNING: "llamacpp:requests_processing",
        Metric.WAITING: "llamacpp:requests_deferred",
        Metric.PROMPT_TOKENS_TOTAL: "llamacpp:prompt_tokens_total",
        Metric.GENERATION_TOKENS_TOTAL: "llamacpp:tokens_predicted_total",
    }
```

- `metric_map`: `RUNNING` is `llamacpp:requests_processing`, `WAITING` is `llamacpp:requests_deferred`, the two token counters are `llamacpp:prompt_tokens_total` and `llamacpp:tokens_predicted_total`. `KV_USAGE` and `PREEMPTIONS_TOTAL` are deliberately absent (llama.cpp does not expose them), and `pas smoke` prints them as "not exposed".

### Lines 62–64: `max_concurrency`

```python
    @property
    def max_concurrency(self) -> int:
        return self.params.parallel
```

- Implements the abstract property: one replica runs at most `parallel` requests at once (its slot count). `tests/test_util_and_backend.py` checks that `--set backend.params.parallel=6` gives `max_concurrency == 6`.

### Lines 66–67: `served_by`

```python
    def served_by(self, chunk: StreamChunk) -> str | None:
        return chunk.model
```

- Overrides the base class's "unknown" default. For llama.cpp the replica's name is simply the chunk's `"model"` field, because `container_spec()` below makes the pod name the alias llama-server reports in every response.

### Lines 69–71: `kv_capacity_tokens`

```python
    @property
    def kv_capacity_tokens(self) -> int:
        return self.params.ctx_size   # with --kv-unified, one pool of ctx_size positions for all slots
```

- Implements the abstract property: one llama-server's KV cache holds `ctx_size` token positions (10240 in `base.yaml`).
- The comment says why the whole `ctx_size` counts as one pool: `container_spec()` below passes `--kv-unified`, so all slots share it. Without that flag each slot would get only `ctx_size / parallel` positions, and the right answer here would be per slot, not the total.

### Lines 73–77: `tokenize_request` and `token_count`

```python
    def tokenize_request(self, text: str) -> tuple[str, dict]:
        return "/tokenize", {"content": text}

    def token_count(self, response: dict) -> int:
        return len(response["tokens"])
```

- Implements the two abstract tokenizer methods (Stage 3). llama-server has a `/tokenize` endpoint: you POST `{"content": "some text"}` and it answers `{"tokens": [id, id, ...]}`, the list of token IDs the model's tokenizer produced. It is the same tokenizer the server uses for prompts, so a count from here matches what the server will actually process.
- `tokenize_request` returns that path and body; `token_count` returns the length of the `"tokens"` list. A missing key raises `KeyError`, which would mean the server answered something unexpected, so failing loudly is right.

### Lines 79–99: `container_spec`, the command line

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
```

- `p = self.params` and `port = self.cfg.backend.port` are short local names.
- `"-m", f"{MODEL_MOUNT}/{self.cfg.model.file}"`: path to the GGUF weights file inside the container.
- `"--host", "0.0.0.0"`: listen on all network interfaces. The default `127.0.0.1` would only accept connections from inside the container itself, so port mapping and Kubernetes traffic would fail.
- `"--port", str(port)`: arguments must be strings for the command line, hence `str(...)`.
- The four comment lines and `"-a", f"{self.cfg.model.name},$({POD_NAME_VAR})"` set the model *aliases*, a comma-separated list of names for the loaded model. The result is e.g. `qwen2.5-0.5b-instruct,$(POD_NAME)`; Kubernetes (or `pas serve`) replaces `$(POD_NAME)` with the replica's name before llama-server starts (see `POD_NAME_VAR` in `base.py`). The comment records a behaviour checked by hand on build b11382: llama-server accepts any model name in requests, and it writes its *last* alias into the `"model"` field of every response. Putting the pod name last therefore makes every response name the pod that served it, which `served_by()` reads. This relies on undocumented behaviour of one build, one more reason the image is pinned; a new build must be re-checked (a replay would then show `served_by` as the model name instead of pod names).
- `"-t"` and `"-tb"`: threads for decode and for prefill (batch) work, kept equal so a replica has one CPU budget.
- `"-np", str(p.parallel)`: slot count.
- `"-c", str(p.ctx_size)`: total KV-cache tokens.
- `"--kv-unified"`: one shared KV pool.
- `"--metrics"`: enable the Prometheus `/metrics` endpoint (off by default in llama-server).
- `"--no-webui"`: skip the built-in chat web page.
- `"--cache-ram", "0"`: disable the host-RAM prompt cache, whose default 8 GiB would exceed the pod memory limit.

### Lines 100–109: optional flag and the returned spec

```python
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

- `if not p.cache_prompt: args.append("--no-cache-prompt")`: turn off prefix reuse. NOTES.md explains why it is off for now: synthetic prompts would get artificial cache hits. Prefix caching becomes a deliberate experimental variable later.
- `return ContainerSpec(...)` with the image from the config (pinned to `server-b11382`), the args and port. `metrics_path`, `model_mount` and `env` keep their defaults.
- `health_path="/health"`: the comment explains it returns 503 while loading and 200 when ready, which is the "starting vs ready" boundary in cold-start measurements.

### Design notes

- Everything llama.cpp-specific lives in this one file; a vLLM backend would be a sibling module with its own params, metric map and command line.
- Pinning the image tag and validating params strictly follows the project rule that every result must be reproducible from its saved config.
- Identifying the serving pod through the model alias is a trick, not an API: it costs nothing per request and needs no proxy, but it depends on the alias behaviour of b11382.
- Pitfall: llama.cpp metric names have changed between builds before; if a rename happens, `pas smoke` shows the metric as missing and the drain script waits (busy) instead of ending early, which is the intended fail-safe.
- The missing KV-usage gauge matters for later stages: a laptop controller cannot use KV pressure as a signal, while a vLLM one can. Code must handle the metric being absent.

## `src/pas/client.py`

**What this file is for.** Sends one streaming completion request and measures its latency from the client side: TTFT, TPOT and end-to-end time, plus the arrival time of every token chunk. It records partial results for failed requests, because "how much was received before it broke" is data.

**Where it fits.** `cli.py` (`pas smoke`) calls `stream_completion` on a single shared connection. `scripts/stage2/load_spread.py`, `scripts/stage2/scaledown_inflight.py` and `src/pas/loadgen.py` (the profilers and the Stage 4 replayer) create one `no_reuse_client()` per load run and call `stream_completion` on it for many concurrent requests, each over its own new connection. It calls the backend's `served_by()` on each chunk. It uses the backend's `completion_request` and `parse_sse_line` from `base.py`, and the `httpx` HTTP library.

### Lines 1–12: module docstring (latency definitions)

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
```

- TTFT (time to first token): from sending the request to receiving the first generated token. Includes waiting in the server's queue plus *prefill* (processing the prompt).
- TPOT (time per output token): average gap between later tokens, `(t_last - t_first) / (n_tokens - 1)`. It reflects decode speed, which slows as the batch grows. The `n - 1` is because n tokens have n - 1 gaps between them.
- E2E: request sent to last byte, roughly `TTFT + (n-1) * TPOT`.

### Lines 14–23: imports and timeout

```python
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

import httpx

from pas.backends.base import ModelServerBackend

REQUEST_TIMEOUT_S = 300   # one request may legitimately take minutes (long outputs on CPU)
```

- `import time`: for `time.perf_counter()`.
- `asdict, dataclass, field`: `asdict` converts a dataclass instance into a plain dict (for JSON output).
- `import httpx`: an HTTP client with both sync and async APIs and response streaming.
- `ModelServerBackend`: for the type annotation; the client is backend-agnostic.
- `REQUEST_TIMEOUT_S = 300`: one request may legitimately take minutes on CPU (long outputs). `cli.py` imports it too, so there is one value.

### Lines 26–42: `RequestResult`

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

- A dataclass holding everything measured about one request. Only `ok` is required; the rest start as `None` (unknown) or empty.
- `ttft_s`, `tpot_s`, `e2e_s`: the three latencies, in seconds.
- `prompt_tokens`, `completion_tokens`: exact counts from the server's usage chunk.
- `finish_reason`: e.g. `"length"`.
- `served_by` (Stage 4): the name of the replica that answered (the pod name for llama.cpp), or `None` if the backend cannot tell or no chunk arrived. Trace replays use it to see how the Service spread requests across replicas.
- `text`: the generated output, concatenated from chunks.
- `chunk_times_s: list[float] = field(default_factory=list)`: arrival time (relative to send) of every token-carrying chunk. Same mutable-default rule as `ContainerSpec.env`.
- `error`: a message when something went wrong.
- `to_dict` returns `asdict(self)`, a JSON-friendly dict for saving results.

### Lines 45–56: `stream_completion` signature and start time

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
```

- `async def` makes this a *coroutine function*: calling it returns a coroutine that runs when awaited inside an event loop (`asyncio.run`). While it waits for network data it yields control, so many requests can be in flight at once on one thread (the Stage 2 scripts use `asyncio.gather` for that).
- Parameters: an existing `httpx.AsyncClient` (so the caller controls connection reuse), the server base URL, the backend, the prompt and the output length.
- `path, body = backend.completion_request(prompt, max_tokens, ignore_eos=True)`: unpack the tuple; output length is always forced.
- `res = RequestResult(ok=False)`: pessimistic start; `ok` becomes true only at the very end.
- The comment and `t0 = time.perf_counter()`: `perf_counter` is a high-resolution *monotonic* clock: it never jumps backwards. Wall-clock time (`time.time()`) can be adjusted by NTP mid-request and produce wrong or negative durations. Only differences of `perf_counter` values are meaningful.

### Lines 57–62: open the stream and handle HTTP errors

```python
    try:
        async with client.stream("POST", base_url + path, json=body) as r:
            if r.status_code != 200:
                res.error = f"HTTP {r.status_code}: {(await r.aread())[:200]!r}"
                res.e2e_s = time.perf_counter() - t0
                return res
```

- `try:` the matching `except` (lines 77–84) catches network failures.
- `async with client.stream("POST", base_url + path, json=body) as r:` sends the request and gives a response `r` *before* the body has arrived, so it can be read incrementally. `async with` is the async form of a context manager: on exit it closes the response and returns the connection to the pool, even on error. `json=body` serializes the dict and sets the JSON content type.
- `if r.status_code != 200:` the server refused (e.g. 400 for a bad parameter).
- `res.error = f"HTTP {r.status_code}: {(await r.aread())[:200]!r}"`: `await r.aread()` reads the rest of the body as bytes, `[:200]` keeps the first 200 bytes, `!r` shows them with `repr()`.
- `res.e2e_s = time.perf_counter() - t0` and `return res`: record when it failed and return with `ok=False`.

### Lines 63–78: read the stream

```python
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

- `async for line in r.aiter_lines():` iterate over response lines as they arrive. `async for` awaits each next line without blocking other requests.
- `chunk = backend.parse_sse_line(line)`, and `continue` for lines that are not `data:` events (blank separators).
- `now = time.perf_counter() - t0`: time since the request was sent.
- `if chunk.is_token: res.chunk_times_s.append(now)`: record a timestamp only for chunks carrying generated tokens, so the closing and usage chunks do not distort TTFT/TPOT.
- `res.served_by = res.served_by or backend.served_by(chunk)`: ask the backend which replica produced this chunk, but keep the first answer once there is one. `a or b` evaluates to `a` if `a` is truthy, otherwise to `b`, so after the first chunk that names a replica the backend's answer is no longer used (all chunks of one response come from the same replica anyway).
- `res.text += chunk.text`: build the output text.
- `if chunk.finish_reason:` remember why generation stopped.
- `if chunk.completion_tokens is not None:` copy the exact token counts from the usage chunk. `is not None` (not just truthiness) so a legitimate `0` would still be copied.
- `if chunk.done: break`: stop on `[DONE]`.

### Lines 79–86: network failure mid-request

```python
    except (httpx.HTTPError, ValueError) as e:   # ValueError: a malformed JSON event from the server
        # Keep the partial timing: when a request broke, and how many tokens
        # it had received, is data (e.g. work lost to an aborted scale-down).
        res.error = f"{type(e).__name__}: {e}"
        res.e2e_s = time.perf_counter() - t0
        if res.chunk_times_s:
            res.ttft_s = res.chunk_times_s[0]
        return res
```

- `except (httpx.HTTPError, ValueError) as e:` a tuple after `except` catches any of the listed exception types. `httpx.HTTPError` is the base class of httpx's errors: connection refused, timeouts, "peer closed connection" when a pod dies mid-stream.
- `ValueError` (the comment on the line) covers a server that sends a broken event: `parse_sse_line` decodes each `data:` line with `json.loads`, and invalid JSON raises `json.JSONDecodeError`, a subclass of `ValueError`. Without this, one garbled line would raise out of `stream_completion` and crash the whole load run (hundreds of other requests in flight would be lost). Now it becomes one failed request with its partial timing, which is counted and reported like any other failure.
- The comment: partial timing is data. On an aborted scale-down, when the request broke and how many tokens arrived measures the work that was lost.
- `res.error = f"{type(e).__name__}: {e}"`: the exception class name plus its message, e.g. `RemoteProtocolError: ...`.
- `res.e2e_s = ...`: elapsed time until the failure. NOTES.md's corrected abort result (connections closing at t = 34.3 s = 4 s + 30 s grace) came from this field.
- If any tokens arrived, `ttft_s` is the first one; then return with `ok=False`.

### Lines 87–99: finalize a completed stream

```python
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

- `res.e2e_s = time.perf_counter() - t0`: end-to-end time after the stream closed.
- `if res.finish_reason is None:` the connection closed cleanly but the server never said it finished, so this is treated as a failure (`ok=False`), with TTFT kept if available. The conditional expression `a if cond else b` picks a value inline.
- `if res.chunk_times_s:` then `res.ttft_s = res.chunk_times_s[0]`.
- `n = res.completion_tokens or len(res.chunk_times_s)`: prefer the server's exact count (vLLM may put several tokens in a chunk); `or` falls back to the chunk count if the count is `None` (or 0).
- `if n > 1: res.tpot_s = (res.chunk_times_s[-1] - res.chunk_times_s[0]) / (n - 1)`: TPOT needs at least two tokens. `[-1]` is the last element.
- `res.ok = True` and `return res`: success only if the server sent a finish reason.

### Lines 102–113: `no_reuse_client`

```python
def no_reuse_client() -> httpx.AsyncClient:
    """An HTTP client that opens a NEW connection for every request.

    Behind a Kubernetes Service, kube-proxy chooses a pod per *connection*, so
    a new connection per request lets the Service balance every request (the
    opposite of `pas smoke`, which deliberately reuses one connection).
    max_keepalive_connections=0 closes each connection after its response.
    Build one client per load run and share it: constructing a client costs
    ~20 ms of CPU, which used to block every other request in flight.
    """
    return httpx.AsyncClient(timeout=httpx.Timeout(REQUEST_TIMEOUT_S, connect=5),
                             limits=httpx.Limits(max_keepalive_connections=0))
```

- `def no_reuse_client() -> httpx.AsyncClient:` a plain (not `async`) function that only builds and returns a client; the caller uses it as `async with no_reuse_client() as client:` and passes `client` to `stream_completion` for every request of one load run.
- The first docstring paragraph explains the goal: behind a Kubernetes Service, kube-proxy picks a pod per *connection*, not per request. Reusing a keep-alive connection would send every request to the same pod. A new connection per request lets the Service spread requests over all pods. NOTES.md adds a second reason: a kept-alive connection to a draining pod could still receive new requests.
- `httpx.Limits(max_keepalive_connections=0)`: *keep-alive* means keeping a TCP connection open after a response so the next request can reuse it. Allowing zero kept-alive connections makes the client close each connection when its response ends, so the next request must open a new one. Several requests can still run at the same time, each on its own connection.
- Why one shared client instead of one client per request (the last docstring sentences): this replaced an older helper that built a fresh `httpx.AsyncClient` for every request. Building a client costs about 20 ms of CPU (it sets up TLS/SSL settings and connection-pool objects). The load generator runs all requests in one Python *event loop* (a single thread that switches between waiting tasks), and while that thread is busy building a client, no other task runs: tokens that arrived are not timestamped and scheduled requests are not sent. The review measured this *loop lag* (how late a scheduled send actually happened) at up to 150 ms during bursts with the old helper, and 4 ms with one shared client. 150 ms would have shown up as fake TTFT in the results.
- `httpx.Timeout(REQUEST_TIMEOUT_S, connect=5)`: 300 s for reading/writing, but only 5 s to establish the connection, so a dead address fails quickly.

### Design notes

- Timing is measured on the client because llama.cpp has no server-side latency histograms, and because the client's view includes queueing and network time, which is what users experience.
- Chunk times are kept raw (`chunk_times_s`) so later analysis can compute other statistics (e.g. stalls) without re-running.
- `ok` is strict: a request is OK only with a finish reason. Failed requests keep partial data instead of being dropped, so lost work is measurable.
- Pitfall: TTFT here includes connection setup when using `no_reuse_client()`, since every request opens a new connection. On localhost that is small, but it is part of the number.
- Pitfall: anything CPU-heavy done inside the event loop delays every request in flight and inflates their measured latencies. That is why the client is built once per run (see `no_reuse_client`).
- Pitfall noted in NOTES.md: an aborted request can hang for the whole grace period before erroring, so the replayer will need a stall timeout.

## `src/pas/metrics.py`

**What this file is for.** A small parser for the Prometheus *text exposition format*: the plain text a server returns at `/metrics`. It turns that text into a `{metric_name: value}` dict.

**Where it fits.** `cli.py` (`pas smoke`) reads `/metrics` before and after a request and parses both, then translates them with `backend.canonical_metrics`. `tests/test_stage1.py` tests it. It is for direct reads of one server; reading stored history goes through Prometheus via `prom.py`.

### Lines 1–19: module docstring (the format)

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
parser is only for quick direct checks (smoke tests, the controller reading a
pod directly). Unlabeled and labeled samples are summed per metric name,
which is right for a single-model server.
"""
```

- Shows the format: `# HELP` and `# TYPE` comment lines, then `name value` or `name{labels} value` sample lines.
- *Counter* vs *gauge*: a counter only goes up, so its *rate* over time (tokens/s) is the useful signal; a gauge is a current value.
- Prometheus scrapes these periodically and stores time series. This parser is for quick direct checks. Labelled and unlabelled samples with the same name are summed, which is right for a single-model server.

### Lines 21–25: imports and the sample regex

```python
from __future__ import annotations

import re

_SAMPLE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+(\S+)")
```

- `import re`: regular expressions.
- `_SAMPLE = re.compile(r"...")`: compile once at import time. The leading `_` marks it private to the module. `r"..."` is a raw string, so backslashes reach the regex engine unchanged.
- Group 1 `([a-zA-Z_:][a-zA-Z0-9_:]*)`: the metric name, using Prometheus's allowed characters (a letter, `_` or `:` first, then also digits).
- Group 2 `(\{[^}]*\})?`: optional labels: `{`, any characters except `}`, then `}`.
- `\s+`: whitespace between name/labels and value.
- Group 3 `(\S+)`: the value, any run of non-whitespace (handles `1234`, `1e3`, `NaN`). A trailing timestamp is not captured, since `match` only needs the start of the line to fit.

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

- `out: dict[str, float] = {}`: the result.
- `for line in text.splitlines():` one sample per line.
- Skip empty lines and comments (`#`).
- `m = _SAMPLE.match(line)`: `match` anchors at the start of the line. Lines that do not fit are skipped.
- `name, _labels, value = m.groups()`: unpack the three groups; `_labels` is unused (the underscore says so on purpose).
- `out[name] = out.get(name, 0.0) + float(value)`: sum samples with the same name. `float("NaN")` and `float("+Inf")` parse; garbage raises `ValueError`, which is skipped. Tried: `x 1` plus `x{a="1"} 2` gives `x: 3.0`; `y 1e3 1700000000` gives `y: 1000.0` (timestamp ignored).
- `return out`.

### Design notes

- A tiny regex parser avoids a dependency for a format this simple, and it shares the "sum labelled series" rule with the drain script's awk program.
- Pitfalls: summing per name is wrong for multi-model servers or histograms (`_bucket` series with an `le` label would be added together); a label value containing `}` would not match the label group and the line would be skipped. Neither occurs with llama.cpp today.
- Reading `/metrics` directly gives fresh values; Prometheus is up to one scrape interval behind (NOTES.md, "Prometheus lag").

## `src/pas/prom.py`

**What this file is for.** A small client for the Prometheus HTTP API: run a PromQL query "now", and list the scrape targets with their health.

**Where it fits.** `deploy/cluster.py` uses `targets()` (with `scrape_pool_prefix` from `deploy/manifests.py`) to wait until every ready pod is being scraped (`pas cluster up` step 6/6). `deploy/cluster.py`'s `wait_idle` uses `query_scalar` to wait until no replica runs or queues requests. `scripts/stage2/load_spread.py` uses `query_by` for per-pod token counts; `scripts/stage2/scaledown_inflight.py` uses `query_scalar` to watch scheduled and draining pods. `namespace_selector` is shared by all of these and by the dashboard (`deploy/monitoring.py`). It reads `cluster.prometheus_host_port` (9090) from the config.

### Lines 1–15: docstring and imports

```python
"""Read data back out of Prometheus over its HTTP API.

Prometheus stores every scraped metric as time series. Two API endpoints are used:
  /api/v1/query    evaluate a PromQL expression *now*, e.g. sum(rate(x[30s]))
  /api/v1/targets  what Prometheus is scraping, and whether each scrape succeeds

(pas/metrics.py is different: it reads one server's /metrics page directly,
without Prometheus.)
"""

from __future__ import annotations

import httpx

from pas.config import Config
```

- The two endpoints used: `/api/v1/query` evaluates a PromQL expression at the current time (an *instant query*), e.g. `sum(rate(x[30s]))`; `/api/v1/targets` lists what Prometheus scrapes and whether each scrape succeeds.
- The note distinguishes this from `metrics.py`, which reads one server's page directly.
- Imports: `httpx` for HTTP, `Config` for the port.

### Lines 18–20: `namespace_selector`

```python
def namespace_selector(cfg: Config) -> str:
    """PromQL label matcher for series from the model-server namespace, e.g. namespace="llm"."""
    return f'namespace="{cfg.cluster.namespace}"'
```

- In PromQL, a metric name can be followed by *label matchers* in braces to keep only some series: `llamacpp:requests_processing{namespace="llm"}` keeps the series scraped from pods in the `llm` Kubernetes namespace. This function returns the part inside the braces, built from `cluster.namespace` in the config.
- Why a function for one line: the same matcher used to be typed by hand in five places (the dashboard, `wait_idle` in `deploy/cluster.py`, the Stage 2 scripts). Under the one-source-of-truth rule, if the label or its format ever changes (for example a second filter), it changes here only.
- Callers write `f"sum({name}{{{namespace_selector(cfg)}}})"`. In an f-string `{{` and `}}` are literal braces, and the inner `{...}` inserts the matcher, giving `sum(name{namespace="llm"})`.

### Lines 23–34: constructor and `_get`

```python
class Prometheus:
    def __init__(self, cfg: Config, timeout_s: float = 5):
        self.base = f"http://localhost:{cfg.cluster.prometheus_host_port}"
        self.timeout_s = timeout_s

    def _get(self, path: str, params: dict) -> dict:
        r = httpx.get(self.base + path, params=params, timeout=self.timeout_s)
        r.raise_for_status()
        body = r.json()
        if body.get("status") != "success":
            raise httpx.HTTPError(f"Prometheus error: {body.get('error')}")
        return body["data"]
```

- `self.base = f"http://localhost:{cfg.cluster.prometheus_host_port}"`: Prometheus runs in the kind cluster, and the cluster setup exposes it on this localhost port.
- `timeout_s` defaults to 5 seconds per call.
- `_get` (leading underscore: internal helper) does a synchronous `httpx.get` with query parameters (httpx URL-encodes them, so PromQL with braces and quotes is safe).
- `r.raise_for_status()`: turn HTTP 4xx/5xx into an exception (`httpx.HTTPStatusError`).
- `body = r.json()`: Prometheus answers `{"status": "success", "data": ...}` or `{"status": "error", "error": "..."}`.
- If the status is not `"success"`, raise `httpx.HTTPError` with Prometheus's message, so callers handle one exception family.
- `return body["data"]`: the useful part.

### Lines 36–48: `query`, `query_by`, `query_scalar`

```python
    def query(self, promql: str) -> list[tuple[dict[str, str], float]]:
        """Evaluate an instant query -> [(labels, value), ...]. Empty list = no matching series."""
        result = self._get("/api/v1/query", {"query": promql})["result"]
        return [(s["metric"], float(s["value"][1])) for s in result]

    def query_by(self, promql: str, label: str) -> dict[str, float]:
        """Instant query keyed by one label, e.g. query_by('sum by (pod) (...)', 'pod')."""
        return {labels.get(label, ""): v for labels, v in self.query(promql)}

    def query_scalar(self, promql: str) -> float | None:
        """Instant query expected to return one series (e.g. a sum). None if there is none."""
        result = self.query(promql)
        return result[0][1] if result else None
```

- `query` returns a list of `(labels, value)` pairs. Each result series looks like `{"metric": {labels}, "value": [timestamp, "value-as-string"]}`; `float(s["value"][1])` converts the string. An empty list means no series matched.
- `query_by` turns that into a dict keyed by one label, e.g. `{pod_name: value}` for `sum by (pod) (...)`. A series without that label gets the key `""`.
- `query_scalar` returns the value of the first series, or `None` if there is none. Returning `None` instead of 0 keeps "no data" distinguishable from "zero". `result[0][1]` is the value of the first `(labels, value)` pair.

### Lines 50–54: `targets`

```python
    def targets(self, scrape_pool_prefix: str) -> dict[str, str]:
        """{pod name: health ('up' / 'down' / 'unknown')} for active targets in matching scrape pools."""
        active = self._get("/api/v1/targets", {"state": "active"})["activeTargets"]
        return {t["labels"].get("pod", "?"): t["health"]
                for t in active if t["scrapePool"].startswith(scrape_pool_prefix)}
```

- Asks for active targets only (`state=active`), then returns `{pod name: health}` where health is `"up"`, `"down"` or `"unknown"`.
- The dict comprehension keeps targets whose `scrapePool` starts with the given prefix, e.g. `podMonitor/<namespace>/llm-server/` (the name the Prometheus operator gives jobs created from our PodMonitor). `.get("pod", "?")` tolerates a target without a pod label.

### Design notes

- Synchronous `httpx.get` is fine here: these are occasional checks from scripts and setup code, not the latency-sensitive request path.
- Pitfall (NOTES.md, "Prometheus lag"): answers come from the last scrape, so they can be up to one scrape interval (5 s) old. `scripts/stage2/load_spread.py` waits two scrape intervals (plus 2 s) before its "before" snapshot, and a controller that reads Prometheus inherits this delay.
- Pitfall: a new PodMonitor takes about 3 minutes to become a live target, which is why `cluster up` waits on `targets()`.

## `src/pas/interfaces.py`

**What this file is for.** It defines the control plane's pluggable pieces as abstract interfaces plus immutable snapshot types: `AutoscalingPolicy` (how many replicas), `VictimSelector` (which to remove), `Router` (where a request goes), `RequestAction` (what happens to requests on a removed replica), and the `Observation` they all read.

**Where it fits.** Nothing imports it yet (checked with grep): it is the contract that Stage 6 controllers, the Phase 3 simulator and the cluster driver will be written against. Its `drain` request action already exists in practice as the preStop hook from `base.py`, selected by `request_action.policy` in the config and wired in `deploy/manifests.py`.

### Lines 1–24: module docstring (the design rule)

```python
"""Pluggable control-plane interfaces.

These four interfaces are where the later architectural work plugs in:

  AutoscalingPolicy  - how many replicas should exist?              (HPA, KEDA, EWMA-UCB, oracle)
  VictimSelector     - on scale-down, WHICH replicas to remove?      (default, least-remaining-work, ...)
  Router             - which replica gets a new request?             (k8s Service, least-loaded, prefix-aware)
  RequestAction      - what happens to requests on a removed replica? (drain now; replay / migrate later)

DESIGN RULE (important for months 5+): every policy is a pure function of an
`Observation` snapshot. It never calls Kubernetes, Prometheus or a simulator
itself. Two "environments" build Observations and apply decisions: the real
cluster driver and the discrete-event simulator (Phase 3). That is how the
SAME policy code runs in both. If a policy needs a new signal (for example
per-request remaining tokens), add it to Observation and fill it in both
environments. Do not reach around the interface.

Why the victim selector and request action are separate interfaces even
though only defaults exist: the field map suggests the biggest recoverable
waste may be scale-down lag. Replicas are "pinned" by long-running requests
and cannot be removed until those finish. Choosing the replica with the least
remaining work, or moving its requests elsewhere, is exactly the change these
hooks allow without rewriting the autoscaler.
"""
```

- Lists the four interfaces and example implementations (HPA and KEDA are Kubernetes autoscalers; EWMA-UCB is the planned controller; "oracle" knows the future, as an upper bound).
- The DESIGN RULE: every policy is a *pure function* of an `Observation` snapshot. It never calls Kubernetes, Prometheus or a simulator. Two environments (the real cluster driver and the discrete-event simulator) build Observations and apply decisions, so the same policy code runs in both. A new signal is added to `Observation` and filled in both environments.
- Why victim selection and request action are separate even with only defaults: replicas can be "pinned" by long requests during scale-down, and choosing the replica with least remaining work, or moving requests, is the change these hooks allow.

### Lines 26–36: imports and `ReplicaPhase`

```python
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum


class ReplicaPhase(StrEnum):
    STARTING = "starting"   # scheduled / loading weights; costs resources, serves nothing
    READY = "ready"         # serving
    DRAINING = "draining"   # removed from routing, finishing in-flight work; still costs resources
```

- Same import set as `base.py`: lazy annotations, ABCs, dataclasses, `StrEnum`.
- `ReplicaPhase` values: `STARTING` (costs resources, serves nothing), `READY` (serving), `DRAINING` (removed from routing, finishing in-flight work, still costs resources). The comments tie each phase to cost, which is what the waste study measures.

### Lines 39–51: `RequestState`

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
```

- `@dataclass(frozen=True)`: instances are immutable; assigning to a field raises `FrozenInstanceError`. A policy therefore cannot change the snapshot it is given, and frozen dataclasses are hashable.
- Fields: request id, which replica it is on, arrival time in seconds, prompt length, tokens generated so far (default 0).
- `target_output_tokens: int | None = None`: the final output length. The comment warns it is known exactly only in trace replay and the simulator; in production it is unknown, so policies must not rely on it without modelling that uncertainty.

### Lines 54–63: `ReplicaState`

```python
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
```

- Frozen snapshot of one replica: id, phase, `created_s` (when resources were allocated, i.e. when cost starts), `ready_s` (`None` while starting), `running` and `waiting` counts, `kv_usage` (`None` if the backend does not expose it, following the "missing is not zero" rule).
- `inflight: tuple[RequestState, ...] = ()`: `tuple[X, ...]` means "a tuple of any length of X". A tuple instead of a list keeps the snapshot immutable (a frozen dataclass could still hold a mutable list), and `()` is a safe default because tuples cannot be mutated.

### Lines 66–76: `Observation`

```python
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

- Everything a policy may look at, at time `now_s`: the replicas, plus recent demand rates computed by the environment from metrics (requests/s, input tokens/s, output tokens/s).
- `extra: dict = field(default_factory=dict)`: room for experimental signals without changing the schema. Note the dataclass is frozen, but the dict inside it can still be mutated; policies should treat it as read-only.

### Lines 79–94: the three decision interfaces

```python
class AutoscalingPolicy(ABC):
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

- `AutoscalingPolicy.desired_replicas(obs) -> int`: the target replica count. The environment applies real-world delays (startup time, drain), so the policy stays pure.
- `VictimSelector.select(obs, n) -> list[str]`: which `n` replica ids to remove on scale-down.
- `Router.route(obs, request) -> str`: which replica id gets a new request (today kube-proxy does this randomly per connection; NOTES.md saw a 3/3/6 split).
- Each is an `ABC` with one `@abstractmethod`, so an implementation must provide that method.

### Lines 97–100: `RequestActionKind`

```python
class RequestActionKind(StrEnum):
    DRAIN = "drain"       # let it finish on the old replica (replica stays alive and paid for)
    REPLAY = "replay"     # cancel and re-submit elsewhere (recompute prefill plus generated tokens)
    MIGRATE = "migrate"   # move its KV cache to another replica and continue (Llumnix-style)
```

- `DRAIN`: let the request finish on the old replica, which stays alive and paid for (implemented today by the preStop hook).
- `REPLAY`: cancel and re-submit elsewhere, recomputing prefill and the tokens already generated.
- `MIGRATE`: move the request's KV cache to another replica and continue (as in the Llumnix system).

### Lines 103–113: `RequestPlan` and `RequestAction`

```python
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

- `RequestPlan`: frozen record of the decision for one request: its id, the action, and an optional target replica (needed for replay/migrate, not for drain).
- `RequestAction.plan(obs, victim_id) -> list[RequestPlan]`: for a replica being removed, decide what to do with each in-flight request.

### Design notes

- Policies as pure functions of an `Observation` are what let one implementation drive both the simulator and the real cluster, and make policies easy to unit-test with hand-built snapshots.
- Frozen dataclasses and tuples make accidental mutation of shared state impossible (except inside `extra`).
- Separating "how many" from "which ones" and "what about their requests" mirrors the waste categories the study measures: scale-down lag (pinned replicas, measured at about 13 s per drained pod in NOTES.md) and placement imbalance.
- Pitfall: the interfaces are not exercised by any code yet, so their shape may change once the first real controller (Stage 6) and the simulator (Phase 3) use them.
