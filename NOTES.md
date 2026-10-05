# Lab notebook

Newest entries at the bottom of each section. Record what was run, what was
learned, and what surprised us. Numbers are single runs unless a spread is given.

## Environment

Detected 2026-10-04.

| Item | Value |
|---|---|
| Host OS | Windows 11 Home (10.0.26200), 15.7 GiB physical RAM |
| Linux | WSL2, Ubuntu 24.04.4 LTS, kernel 6.18.40.1-microsoft-standard-WSL2 |
| CPU | Intel i9-13900H, 20 logical CPUs: 6 P-cores (2 threads each) + 8 E-cores (1 thread each) |
| RAM visible to WSL | **7.6 GiB** (WSL default = 50% of host) + 2 GiB swap |
| GPU | none |
| Disk | WSL ext4 `/`: 926 GB free. `D:` (via 9p `/mnt/d`): 621 GB free |
| Docker | 29.1.3, native engine inside WSL (`unix:///var/run/docker.sock`); a Docker Desktop context also exists but is not used |
| kubectl | v1.36.3 (client) |
| kind | v0.33.0 (installed to `~/.local/bin`) |
| Helm | v3.22.0 (installed to `~/.local/bin`) |
| Python | 3.12.3 (system). Project venv managed by uv 0.12.23 (installed) |
| git | 2.43.0 |
| jq | 1.8.2 (installed) |

Repo location: `~/predictive-autoscaling` on WSL ext4, not `/mnt/d`. `/mnt/d`
is a 9p network filesystem: venvs, git and Docker bind mounts there are much
slower, and model-load time (part of cold start) would partly measure 9p
instead of the model server.

### Plan adjustments from the environment

1. **RAM is just under the 8 GB threshold (7.6 GiB visible).** The host has
   16 GB, so this is a WSL default, not a hardware limit. Recommended fix:
   create `C:\Users\saadm\.wslconfig` with
   ```ini
   [wsl2]
   memory=12GB
   swap=8GB
   ```
   then run `wsl --shutdown` from PowerShell and reopen the terminal. This
   restarts WSL and ends any running session. Without it, use at most 3
   model replicas and a lightweight Prometheus (not the full
   kube-prometheus-stack). One replica uses only ~220 MiB RSS because the
   GGUF is memory-mapped, so RAM mainly goes to kind, Prometheus and Grafana.
2. **CPU, not RAM, limits the replica count.** At 4 threads per replica,
   about 4 replicas fit, with headroom left for Kubernetes, Prometheus and the
   replayer. The P-core/E-core split is a **noise source**: a replica running
   on E-cores is slower than one on P-cores. Stage 3 measures this and will
   probably pin CPUs. For stable numbers: keep the laptop plugged in, set
   Windows power mode to "Best performance", and close heavy apps during runs.
3. **Laptop cold start is about 1 s, against ~50 s for 7B models on GPUs.**
   Scale-up lateness, the phenomenon Liu & Hu's lookahead targets, barely
   exists here. Proposal (decided at Stage 3, not silently): an optional,
   clearly labeled *injected startup delay* per replica, drawn from the
   Phase 2 GPU measurements. Laptop results on scale-up lateness are only
   meaningful with it. Without it they show the laptop, not GPU serving.
4. **CPU prefill is slow (~275 prompt tok/s on 4 threads).** BurstGPT prompts
   (often hundreds to thousands of tokens) give multi-second TTFT even on an
   idle replica. Stage 4 therefore needs input-length capping or scaling, and
   laptop-specific SLOs set from the Stage 3 capacity sweep. The config has
   `trace.max_input_tokens` and `slo.*` for this.

## Stage 1 — skeleton, llama-server in Docker, one request, metrics (2026-10-04)

**Built:** repo skeleton, layered strict config (`configs/base.yaml`),
backend interface plus llama.cpp backend, control-plane interfaces (policy,
victim selection, routing, request action), `pas` CLI
(config/fetch-model/serve/smoke/stop), 9 unit tests.

**Pinned artifacts**
- Image `ghcr.io/ggml-org/llama.cpp:server-b11382` (build 11382, commit 11fe02151).
  Digest of `:server` at pull time: `sha256:559ac229adefe0f7e2d4e32f5222f26927b6bb8ba44b9db08e2544afebf41984`.
- Model `Qwen2.5-0.5B-Instruct` Q4_K_M GGUF, 491,400,032 bytes,
  sha256 `74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db` (matches HF).

**Server settings and why**
- `-np 4 --kv-unified -c 8192`: 4 concurrent slots sharing an 8192-token KV pool.
  Without `--kv-unified`, each slot gets a fixed 2048-token partition.
- `--no-cache-prompt --cache-ram 0`: no prefix reuse. Synthetic prompts would
  otherwise get artificial cache hits, and the default 8 GiB host-RAM prompt
  cache would break pod memory limits. Prefix caching becomes a deliberate
  experimental variable later (prefix/KV-aware scaling direction).

**Measurements** (single runs, `--cpus=4`, 4 threads, laptop on whatever power state it was in)
| Test | Result |
|---|---|
| Container start → `/health` 200 | 0.29 s start, 1.15 s ready (one run; 1.5 s in an earlier manual run) |
| 11-token prompt, 64 output tokens | TTFT 59 ms, TPOT 16.4 ms (61 tok/s), E2E 1.09 s |
| 401-token prompt, 256 output tokens | TTFT 1459 ms, TPOT 18.1 ms (55 tok/s), E2E 6.07 s |
| Replica memory (idle, after requests) | ~217 MiB |

**Learned / verified**
- `ignore_eos` + `max_tokens` on `/v1/completions` forces the exact output
  length (`finish_reason=length`). This is how traces' recorded output lengths
  will be reproduced.
- llama.cpp streams exactly one token per SSE chunk (64 chunks for 64 tokens).
  vLLM can batch several tokens per chunk, so TPOT is computed from the final
  token count, not the chunk count.
- Server token counters match the client exactly (checked automatically by `pas smoke`).
- TPOT rises slightly with context length (16.4 → 18.1 ms): each decode step
  attends over more KV entries.

**Surprises / limitations**
- llama.cpp b11382 `/metrics` has **no KV-cache usage gauge, no preemption
  counter, and no TTFT/TPOT histograms**. Available: requests_processing
  (running), requests_deferred (queue), prompt/predicted token counters,
  n_busy_slots_per_decode. So on the laptop:
  - TTFT/TPOT come from the replayer's client-side log, which is the source of
    truth anyway. For Grafana, the replayer will expose its own /metrics (Stage 2/4).
  - KV usage can be approximated from the `/slots` endpoint if needed. vLLM
    has the real gauge.
- Measured noise not yet characterized: these are single runs.

**Open questions**
- How much do P-core vs E-core placement and thermal state move TPOT? (Stage 3)
- Is `n_busy_slots_per_decode` usable as a batch-occupancy signal? (Stage 3)

### 2026-10-04: startup-time variance (first look)
Four `pas serve` runs, same config: ready after 1.15, 2.36, 3.77, 2.01 s. That is a 3x spread.
- The page-cache hypothesis (model file cold vs cached) is **refuted**: the 3.77 s run came right after a run that had already cached the file.
- Log-timestamp breakdown of the 2.01 s run: docker run 0.56 s, process start 0.27 s, model metadata + vocabulary
  parse 0.76 s, weights + threads + KV setup 0.36 s, warmup and slots 0.23 s. Startup is mostly CPU-bound, so the
  current hypothesis is CPU state (P/E-core placement, turbo/power, contention). Not confirmed, because the slow
  run's logs were deleted by `pas stop`.
- Lessons for the Stage 3 cold-start tool: repeat 10–20x and report median and spread; save container logs and
  docker timestamps to the results folder BEFORE removing containers.

### 2026-10-04: smoke test x5 on battery
11-token prompt, 64 output tokens, 5 runs: TTFT 168–212 ms, TPOT 24.6–27.3 ms (37–41 tok/s), E2E 1.73–1.91 s.
That is 3x worse TTFT and 1.5x worse TPOT than the earlier run (59 ms / 16.4 ms). The laptop was **on battery**
(Win32_Battery status 1 = discharging, 64%), and the system was otherwise idle (load avg 1.0).
Hypothesis: battery power throttles the CPU. Earlier run's power state is unknown. To confirm: rerun on AC with "Best performance".
Consequence: power state must be recorded per experiment, and the runner should refuse or warn on battery (Stage 5).
