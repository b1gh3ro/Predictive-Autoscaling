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

MODEL_MOUNT = "/models"   # directory inside the container where the weights are mounted
# In Kubernetes, every replica's environment has this variable set to its pod
# name (via the downward API), and "$(POD_NAME)" in container args is replaced
# by it. `pas serve` has no such variable; it replaces "$(POD_NAME)" in the
# args with the container name itself before calling docker.
POD_NAME_VAR = "POD_NAME"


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


class BackendParams(BaseModel):
    """Base for each backend's `backend.params` schema. Unknown keys are errors, as in the main config."""

    model_config = ConfigDict(extra="forbid")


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

    def served_by(self, chunk: StreamChunk) -> str | None:
        """Which replica produced this response, if the backend can tell (None = unknown).

        Through a Kubernetes Service the client can't see which pod answered;
        each backend needs its own trick to reveal it.
        """
        return None

    def canonical_metrics(self, samples: dict[str, float]) -> dict[Metric, float]:
        """Translate parsed Prometheus samples ({name: value}) into canonical names."""
        return {m: samples[n] for m, n in self.metric_map.items() if n in samples}
