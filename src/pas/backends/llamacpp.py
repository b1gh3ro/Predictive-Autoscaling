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

from pas.backends.base import MODEL_MOUNT, BackendParams, ContainerSpec, Metric, ModelServerBackend


class LlamaCppParams(BackendParams):
    threads: int = Field(ge=1)      # CPU threads for decode and prefill: one replica's compute budget
    parallel: int = Field(ge=1)     # slots = max requests decoded together (batch size cap)
    ctx_size: int = Field(ge=1)     # total KV-cache tokens, shared by all slots
    cache_prompt: bool              # reuse KV of earlier prompts (prefix caching)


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

    @property
    def max_concurrency(self) -> int:
        return self.params.parallel

    def tokenize_request(self, text: str) -> tuple[str, dict]:
        return "/tokenize", {"content": text}

    def token_count(self, response: dict) -> int:
        return len(response["tokens"])

    def container_spec(self) -> ContainerSpec:
        p = self.params
        port = self.cfg.backend.port
        args = [
            "-m", f"{MODEL_MOUNT}/{self.cfg.model.file}",
            "--host", "0.0.0.0",                        # listen on all interfaces (needed inside a container)
            "--port", str(port),
            "-a", self.cfg.model.name,                  # model name clients put in requests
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
