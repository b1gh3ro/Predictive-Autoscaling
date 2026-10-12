# Phase 2 preparation: GPU cluster checklist and vLLM plan

Status: draft, written 2026-10-11 before we have cluster access. Nothing here has
been run on a GPU yet. **"Verify"** marks a claim that comes from docs or other
people's logs and must be checked against the real cluster and the pinned vLLM
version before any measurement depends on it.

---

## 1. What to find out about the cluster

Do not assume anything about the cluster's software. Ask the admins, and run the
block below on a login node and, if allowed, on one GPU node.

| # | Question | Why it matters |
|---|---|---|
| 1 | GPU model, memory, count per node (A100-40/80, H100-80?) | which models fit; TP=4 for 70B needs 4 GPUs in one node |
| 2 | Interconnect inside the node (NVLink/NVSwitch or PCIe only) and between nodes (InfiniBand/RoCE, RDMA) | TP over PCIe is much slower; changes the 32B/70B plan |
| 3 | Is Kubernetes available to us? Which version? Can we create Deployments in our own namespace? | our whole deploy path (`deploy/manifests.py`) assumes it |
| 4 | NVIDIA device plugin or GPU Operator installed? MIG on? Time-slicing? | how a pod asks for `nvidia.com/gpu`; MIG/time-slicing would distort measurements |
| 5 | Container runtime (containerd, CRI-O) and NVIDIA container toolkit | image pulls and container start time are phases we measure |
| 6 | Storage: shared/network filesystem (NFS, Lustre, Ceph, PVC storage classes) and local NVMe on GPU nodes (size, mount path, can pods use it?) | weight loading is the condition we vary most |
| 7 | CUDA driver version (and max CUDA it supports) | decides which vLLM image will run at all |
| 8 | Image registry: can nodes pull from Docker Hub / ghcr.io / nvcr.io? Internal mirror? Rate limits? | the vLLM image is ~10+ GB; "fully cold" includes pulling it |
| 9 | Hugging Face access from nodes (internet, proxy, gated-model tokens) | Llama models are gated |
| 10 | Access method and quotas: SSH, Slurm, kubectl, Jupyter; max GPUs and hours; exclusive nodes? | budget for section 3; shared nodes add noise |
| 11 | Monitoring: Prometheus, DCGM exporter, Grafana already running? Can we install our own? | our metrics path; GPU utilization per pod |
| 12 | Root on nodes? (drop page cache, delete cached images with `crictl rmi`) | needed for "fully cold" and "cold disk" conditions |

**Copy-paste block.** Read-only: it only prints information, and every command is
guarded so missing tools are skipped. It writes `~/pas-cluster-facts.txt`.

```bash
OUT=~/pas-cluster-facts.txt
r() { echo "### \$ $*"; timeout 30 bash -c "$*" 2>&1 | head -200; echo; }
{
  echo "date: $(date -Is)  host: $(hostname)  user: $(whoami)"
  r 'uname -a; cat /etc/os-release | head -4'
  r 'nproc; free -g; df -h'
  r 'lsblk -d -o NAME,SIZE,ROTA,TYPE,MODEL'                 # ROTA=0 + nvme = local NVMe
  r 'mount | grep -Ei "nfs|lustre|ceph|gpfs|beegfs|wekafs" | head -20'
  r 'nvidia-smi'
  r 'nvidia-smi --query-gpu=index,name,memory.total,driver_version,mig.mode.current,persistence_mode --format=csv'
  r 'nvidia-smi topo -m'                                    # NV# = NVLink, PIX/PHB/SYS = PCIe paths
  r 'nvidia-smi nvlink -s | head -40'
  r 'nvcc --version'
  r 'ibstat 2>/dev/null || ibv_devinfo 2>/dev/null | head -40'
  r 'command -v docker podman nerdctl crictl apptainer singularity enroot kubectl helm sinfo'
  r 'crictl --version; crictl images 2>/dev/null | head -20'
  r 'sinfo -o "%P %a %l %D %G %N" 2>/dev/null | head -30'   # Slurm partitions and GPUs (gres)
  r 'kubectl version'
  r 'kubectl config get-contexts'
  r 'kubectl get nodes -o wide'
  r 'kubectl get nodes -L nvidia.com/gpu.product,nvidia.com/gpu.count,nvidia.com/mig.strategy'
  r 'kubectl get nodes -o custom-columns=NAME:.metadata.name,GPU:.status.allocatable.nvidia\.com/gpu'
  r 'kubectl get pods -A -o wide | grep -Ei "nvidia|gpu-operator|dcgm|device-plugin|prometheus|grafana|keda"'
  r 'kubectl get clusterpolicy -o yaml | head -80'          # present only with the GPU Operator
  r 'kubectl get runtimeclass; kubectl get storageclass; kubectl get crd | grep -Ei "monitoring|keda|nvidia"'
  r 'kubectl auth can-i --list | head -40'
  r 'curl -sI https://registry-1.docker.io/v2/ | head -1; curl -sI https://huggingface.co | head -1'
} > "$OUT"
echo "wrote $OUT"
```

**Send back:** the file, plus the admins' answers on quotas, root access, whether
nodes are exclusive, and the storage paths we may use. Remove anything secret
(hostnames are fine unless policy says otherwise).

---

## 2. The vLLM backend mapped onto our interface

New module `src/pas/backends/vllm.py`; nothing outside `backends/` changes. Pin
the image by digest (`vllm/vllm-openai:vX.Y.Z@sha256:...`), chosen after we know
the driver version (item 7).

**`Params` (strict schema; defaults go in `configs/base.yaml`).** `tensor_parallel_size`,
`max_num_seqs`, `max_num_batched_tokens`, `max_model_len`, `gpu_memory_utilization`,
`enable_prefix_caching`, `enforce_eager`, `compilation_config` (dict or None),
`enable_sleep_mode`, `shutdown_timeout`. Set every one explicitly: vLLM's defaults
for `max_num_seqs`/`max_num_batched_tokens` vary by version and GPU, and a silent
default would make profiles from two versions incomparable. Flags:
https://docs.vllm.ai/en/latest/cli/serve.html

**`metric_map`** (V1 engine, https://docs.vllm.ai/en/latest/usage/metrics.html).
The docs list counter names without `_total`; the Prometheus client appends
`_total` in the `/metrics` text. **Verify** by `curl /metrics` on the pinned image.

| canonical | vLLM |
|---|---|
| RUNNING | `vllm:num_requests_running` |
| WAITING | `vllm:num_requests_waiting` |
| PROMPT_TOKENS_TOTAL | `vllm:prompt_tokens_total` |
| GENERATION_TOKENS_TOTAL | `vllm:generation_tokens_total` |
| KV_USAGE | `vllm:kv_cache_usage_perc` (0–1; older V0 name: `vllm:gpu_cache_usage_perc`) |
| PREEMPTIONS_TOTAL | `vllm:num_preemptions_total` |

Later: prefix-cache hits/queries counters (`vllm:prefix_cache_hits` /
`vllm:prefix_cache_queries`, in tokens) and the server-side TTFT histogram
(`vllm:time_to_first_token_seconds`) as a cross-check. Series carry `model_name`
and `engine` labels (the engine index); `metrics.py` and `drain_script` sum
labelled samples, which is right for counts but **wrong for `KV_USAGE`** if a
pod ever runs several engines (data parallel: one series per `engine`).
`vllm:engine_sleep_state` exists too (useful for C6/C7). `gpu_cache_usage_perc`
no longer exists in current source.

**`max_concurrency`** = `max_num_seqs`. Caveat: the real limit is
`min(max_num_seqs, KV tokens / tokens per request)`. vLLM logs both numbers at
startup ("GPU KV cache size: N tokens", "Maximum concurrency for L tokens per
request: X") and the profile should store them.

**Tokenize.** `POST /tokenize` with `{"model": ..., "prompt": text}`; the
response has `count`, `max_model_len`, `tokens` (and optional `token_strs`)
(`TokenizeResponse` in `vllm/entrypoints/serve/tokenize/protocol.py` on main;
**verify** on the pinned version). `token_count` = `response["count"]`. The
request's `add_special_tokens` defaults to true (BOS included, like a
completion); still check the count against `usage.prompt_tokens` once.

**`startup_log_markers`.** Lines seen in a vLLM v0.10.0 log
(https://huggingface.co/datasets/Hamerlate/tts/blob/main/traverse_bs_util_sim_decoding.log)
and in common `vllm serve` output. **Verify every one against real logs of the
pinned version**:

| phase (ends at) | log line contains |
|---|---|
| runtime_init | `Initializing a V1 LLM engine` (Python imports, config, process spawn) |
| weights_load | `Model loading took` (follows `Loading weights took`) |
| torch_compile | `torch.compile takes` in v0.10; current main logs `torch.compile took X s in total` (so match `torch.compile t`). Cache hit: `Directly load the compiled graph(s) for compile range ...` |
| kv_cache_alloc | `GPU KV cache size:` (memory profiling run + allocation; same line as `Maximum concurrency for`) |
| cuda_graphs | `Graph capturing finished` |
| engine_ready | `init engine (profile, create kv cache, warmup model) took` |
| http_start | `Application startup complete` (uvicorn) |

Two design problems for `profiling/startup.py`, which today requires every marker
in order and raises if one is missing:
1. Markers depend on the condition: `--enforce-eager` prints no compile or graph
   lines, and a compile-cache hit prints a different line. Proposal: markers may be
   optional (phase recorded as 0 / absent), or the marker list is chosen per
   condition. Decide before measuring.
2. With TP>1 each worker logs its own lines (prefixed with the worker name); take
   the **last** occurrence across ranks, since the slowest rank gates the phase.

Readiness: vLLM opens its HTTP port only after engine init (**verify**), and
`/health` returns 200 unless the engine is dead (503 only on `EngineDeadError`,
`vllm/entrypoints/serve/instrumentator/health.py` on main). So a **sleeping**
engine still answers 200: in C6/C7 the readiness probe must not be `/health`
alone (use `GET /is_sleeping`, or take the pod out of the Service), or the
Service would route requests to a pod that cannot serve.

**Which pod served a request.** The llama.cpp trick (last alias is reported) does
not transfer as is. Options, best first:
1. **Our own router to pod IPs** (headless Service + client-side choice). We then
   know the pod by construction. Placement imbalance and victim selection are
   research topics, so we will want our own router anyway. Flag: this is the main
   design choice for later scale-down work.
2. `--served-model-name $(POD_NAME) <model>`: vLLM accepts any listed name and
   reports the **first** one in the response `model` field (documented on
   `ModelConfig.served_model_name`; **verify** once on the pinned image). Side
   effect (same docstring): the `model_name` metric label becomes the pod name.
   Note the opposite convention from llama.cpp (last alias).
3. Send our own `X-Request-Id` header and join it with `--enable-log-requests`
   output from each pod's log (works always, but only offline).

**Drain.** Test before trusting anything. `vllm serve` has `--shutdown-timeout`
("0 = abort, >0 = wait", default 0, in `vllm/engine/arg_utils.py` on main; a
recent flag, **verify** the pinned version has it), so the default is
probably to abort in-flight requests on SIGTERM, like llama.cpp. Experiment (8B,
1 GPU, ~1 h): rerun `scripts/stage2/scaledown_inflight.py` with (a) the defaults,
(b) `--shutdown-timeout 120`, (c) our preStop `drain` hook. For each, record
completed vs cut-off requests and how long the pod held its GPU after the scale
command. Also check that the image contains `curl` and `awk` (the hook needs them).

**Differences from llama.cpp a beginner should know**
- **Paged KV cache:** KV memory is split into blocks (usually 16 tokens on CUDA;
  the default is chosen per attention backend, so record it) handed out on
  demand, so many requests share one pool without fragmentation. When it runs out,
  vLLM **preempts** a request (frees its blocks, recomputes it later). That is
  where `KV_USAGE` and `PREEMPTIONS_TOTAL` finally become real.
- **Batching is nearly free:** GPU decode is memory-bandwidth bound, so batch 1
  and batch 64 cost about the same per step. Our laptop finding (1.1–1.8x at batch
  4) will not hold; `profiling.capacity.concurrency` must go up to hundreds.
- **Chunked prefill** (on by default in V1): long prompts are split into chunks of
  `max_num_batched_tokens` and mixed with decode steps, so one long prompt no longer
  freezes everyone's TPOT as it did on CPU (Stage 3). The SLO fit will change.
- **Prefix caching is on by default** (for most generative models; record the resolved value). Unique prompts (ours) avoid hits; real
  traces with shared system prompts will hit. Keep it on (realistic) but always
  log the hit rate.
- **GPU memory is reserved up front** (`gpu_memory_utilization`, default 0.92 on
  current main, 0.9 in older releases; set it explicitly): `nvidia-smi` shows the GPU "full" even when idle. Use
  `KV_USAGE`, not GPU memory, as the pressure signal.

---

## 3. Cold-start experiment matrix

**Models** (Qwen family, close to our laptop model's tokenizer): M1
Qwen2.5-7B-Instruct (TP=1); M2 DeepSeek-R1-Distill-Qwen-7B (TP=1, reasoning,
long outputs); M3 Qwen2.5-32B-Instruct (TP=2); M4 Llama-3.3-70B-Instruct or
Qwen2.5-72B (TP=4, only on an NVLink node).

**Conditions** (one factor changed from the baseline at a time):

| id | condition | how |
|---|---|---|
| C0 | baseline warm: image present, weights on local NVMe, compile cache warm, graphs on | default |
| C1 | fully cold: image absent, weights on network storage, page cache dropped, compile cache empty | `crictl rmi` + drop caches (root) |
| C2 | image present, weights on network storage | PVC / shared FS mount |
| C3 | weights on local NVMe, page cache dropped | needs root |
| C4 | compile cache off | `VLLM_DISABLE_COMPILE_CACHE=1` (https://docs.vllm.ai/en/latest/design/torch_compile.html) |
| C5 | no CUDA graphs / no compile | `--enforce-eager` (also run a short capacity check: the throughput cost) |
| C6 | sleep L1 wake (weights offloaded to CPU RAM, KV cache discarded; host needs RAM for the weights) | `--enable-sleep-mode`, `VLLM_SERVER_DEV_MODE=1`, `POST /sleep?level=1`, `POST /wake_up` (https://docs.vllm.ai/en/latest/features/sleep_mode.html) |
| C7 | sleep L2 wake (weights and KV cache discarded) | `level=2`; wake with `POST /wake_up?tags=weights`, then `POST /collective_rpc` `{"method":"reload_weights"}`, then `POST /wake_up?tags=kv_cache` (per the sleep-mode docs) |

The compile cache lives in `$VLLM_CACHE_ROOT/torch_compile_cache/` (default
`~/.cache/vllm`, or under `$XDG_CACHE_HOME`). Inside a container that is the
container's own filesystem, so **every new pod starts with an empty cache unless
that directory is a mounted volume**. C0 ("compile cache warm") therefore needs a
hostPath/PVC mount; C1 means emptying it. Design choice for `container_spec()`.

**Repeats and cost.** Wall time per cycle guessed as warm 1–2 min (7B) to 5–8 min
(70B), cold 2–4x that. Our profiler scales 1 -> 2 replicas, which doubles GPU
cost; for GPUs add a setting to scale 0 -> 1 (the existing replica adds nothing
to a startup measurement).

| model | conditions x repeats | wall | GPU-h (0 -> 1) |
|---|---|---|---|
| M1 7B | C0 10, C1 5, C2–C5 5 each, C6/C7 10 each | ~3 h | ~3 |
| M2 R1-7B | C0 10, C4 5 (same architecture as M1) | ~1 h | ~1 |
| M3 32B | C0 10, C1 3, C2 5, C4 5, C5 3, C6/C7 5 each | ~4 h | ~8 |
| M4 70B | C0 5, C2 3, C4 3, C6 5 | ~3 h | ~12 |

About 11 h and ~25 GPU-h for startup. Capacity profiling (prefill tokens/s,
decode tokens/s vs batch, KV capacity, load at which p95 TTFT/TPOT break, for each
input/output mix, written to `profiles/<gpu>/<model>.yaml`) adds roughly 2–3 h per
model, ~30 GPU-h. Plan on **~60 GPU-h total plus 20% for reruns**. These are
guesses; replace them after the first M1 runs.

**Order.** (1) Cluster facts. (2) Smoke test M1 and confirm metric names, tokenize
and `/health`. (3) The SIGTERM/drain experiment. (4) M1 C0 with 3 runs, then fix
markers from the real log. (5) The rest of M1, then M1 capacity. (6) M2. (7) M3.
(8) M4 only if a 4-GPU NVLink node and the budget allow. Run a C0 reference
first in every session and interleave conditions (Stage 3: sessions differ more
than runs within a session).

---

## 4. Risks, and what to do without Kubernetes

| risk | mitigation |
|---|---|
| No Kubernetes | Slurm or plain SSH: run the same `ContainerSpec` with docker/podman/apptainer (the `pas serve` path), our own router in front, and a small process-level "autoscaler" that starts and stops containers. Lost: scheduling/API phases and Service behavior; record them as "n/a", not 0. Keep the policy code unchanged (it is a pure function of `Observation`). If allowed, a single-node k3s or kind on one GPU node with the NVIDIA device plugin is the closest equivalent. |
| No root on nodes | C1 and C3 impossible; say so in the results and use C2 (network storage) as the cold-ish case |
| Shared nodes | log other GPU processes with every result; more repeats |
| Driver too old for current vLLM | pick the newest vLLM image built for that CUDA; pin it; note the version in every profile |
| Gated models / no internet | pre-download to shared storage; record checksums |
| Log lines change between vLLM versions | markers checked against real logs once per pinned version; the profiler fails loudly on a missing marker, which is the right behavior |
| MIG or time-sliced GPUs | not comparable to full GPUs; ask for whole GPUs or label results clearly |

---

## Fact-check (2026-10-11)

Checked against vLLM docs and `main` source (the pinned version may differ;
re-check there), llama.cpp b11382 source, and the repo.
Confirmed: V1 metric names (`num_requests_running/waiting`, `prompt_tokens`,
`generation_tokens`, `kv_cache_usage_perc`, `num_preemptions`; `_total` added by
the Prometheus client), `--shutdown-timeout` (default 0 = abort),
`--enforce-eager` disables both torch.compile and CUDA graphs,
`VLLM_DISABLE_COMPILE_CACHE`, sleep levels and endpoints (`VLLM_SERVER_DEV_MODE=1`),
`--enable-log-requests`, startup lines `Initializing a V1 LLM engine`,
`Loading weights took`, `Model loading took`, `GPU KV cache size:`,
`Graph capturing finished`, `init engine (profile, create kv cache, warmup model) took`.
Repo names (`metric_map`, `drain_script`, `startup_log_markers`,
`scripts/stage2/scaledown_inflight.py`, `profiling.capacity.concurrency`) exist.
Corrected or added:
- Metric labels are `model_name` **and** `engine`; extra metric names.
- `/tokenize` fields confirmed from source (`count`, `max_model_len`, `tokens`, `token_strs`).
- `torch.compile takes` is old wording; main says `torch.compile took`.
- `/health` returns 200 while sleeping (only engine death gives 503).
- `--served-model-name`: first name in responses and in the metric label (documented, no longer "from memory").
- KV block size is backend-dependent; `gpu_memory_utilization` was 0.9 in older releases.
- Compile cache location and the need to mount it for a warm C0.
- C7 wake needs `reload_weights`.

Sources: https://docs.vllm.ai/en/latest/usage/metrics.html ,
https://github.com/vllm-project/vllm/blob/main/vllm/v1/metrics/loggers.py ,
https://github.com/vllm-project/vllm/blob/main/vllm/engine/arg_utils.py ,
https://github.com/vllm-project/vllm/blob/main/vllm/config/model.py ,
https://github.com/vllm-project/vllm/blob/main/vllm/config/cache.py ,
https://github.com/vllm-project/vllm/blob/main/vllm/entrypoints/serve/tokenize/protocol.py ,
https://github.com/vllm-project/vllm/blob/main/vllm/entrypoints/serve/instrumentator/health.py ,
https://github.com/vllm-project/vllm/blob/main/vllm/compilation/monitor.py ,
https://github.com/vllm-project/vllm/blob/main/vllm/envs.py ,
https://docs.vllm.ai/en/latest/features/sleep_mode.html ,
https://docs.vllm.ai/en/latest/design/torch_compile.html
