# Lab notebook

Newest entries at the bottom of each section. Record what was run, what was
learned, and what surprised us. Numbers are single runs unless a spread is given.

## Key findings so far (one line each; details in the stage sections below)

1. Kubernetes' default scale-down kills in-flight requests (llama.cpp hangs on SIGTERM until SIGKILL); a drain hook saves them, but draining pods keep holding CPUs while the Deployment no longer counts them (Stage 2).
2. A new laptop replica serves after ~2.3 s (container 0.6 s, model load 0.8 s, readiness probe ~0.6 s) vs ~50 s+ on GPUs; GPU-like startup is emulated with a configurable delay (Stage 3).
3. CPU batching is weak: 4 concurrent requests give 1.1-1.8x the throughput of one, and one long prompt's prefill stalls everyone's decode, so long prompts fail on TPOT (Stage 3).
4. p95 TTFT breaks at ~75-90% of a replica's maximum throughput under Poisson arrivals: queues build before a replica is "full" (Stage 3).
5. This laptop's speed varies ~30% between sessions, 2-5% within one: compare only within a session, with a session check (Stage 3).
6. BurstGPT is very bursty (inter-arrival CV 13 over the whole trace, 3-5.4 in the 20-minute windows used); its timestamps are whole seconds and must be spread within the second (Stage 4).
7. **On the laptop, more replicas barely add capacity: 4 replicas use 3.4x the CPU of 1 but generate only 1.26-1.34x the tokens** (server-side counters, all run pairs), measured under overload. Likely cause: replicas share memory bandwidth and the 6 performance cores (not separable from these data). The laptop can validate the machinery but cannot show autoscaling gains; those need GPUs or a calibrated simulator (Stage 4).
8. The default 20-minute window asks for ~1.7x what even 4 laptop replicas deliver, so every fixed count was overloaded: 5-11% SLO attainment; 41-57% of requests were given up after 300 s without data (Stage 4).
9. **The WSL Linux clock runs fast: monotonic time advanced 60.4 s while Windows' clock advanced 55.5 s (+9%, 2026-10-19, idle).** WSL steps the wall clock back by 1-2 s every ~32 s. Stage 4 replays show +1.2-2.3% over 20 min. Every duration measured in Linux (ours and Kubernetes' timers) is in this fast clock; not yet fixed (Stage 5).
10. The CPU HPA reacts ~6x slower than KEDA on requests in the system (first extra replica serving after p50 38 s vs ~6 s) and overshoots (4 replicas where KEDA chose 3); both keep extra replicas ~300 s after the load (the scale-down window) plus ~5 s of draining (Stage 5, laptop, 3 runs each; KEDA's decision delay is biased low, see there).
11. **SIMULATED: the predictive controller needs 14-19% fewer replica-hours than KEDA at the same SLO attainment** (615 vs 757 at 97%, 693 vs 807 at 98%, 914 vs 1102 at 99%; 14 held-out days of BurstGPT, replica speed as measured here, 50 s startup assumed). An oracle with a perfect forecast needs ~465: the forecaster recovers a third to a half of the gap. Most of the saving is on the way down (replicas released minutes sooner after a surge), not from anticipating bursts (Stage 6).
12. SIMULATED: the saving grows with replica startup time (9% at 10 s, 19% at 50 s, 28% at 120 s, at 97% attainment), and sequence-length features add little over request-rate features on this trace (6% fewer replica-hours at 99% attainment, 1% at 98%) (Stage 6).
13. The forecaster is calibrated on days it never saw: its 0.9-quantile forecast covers the true peak of the next minute 92% of the time; "the load stays as now", the reactive assumption, covers it 13% of the time (Stage 6).
14. With 2 threads per replica instead of 4, four laptop replicas give 2.1x one replica's throughput (1.3x with 4 threads; 2.5-2.8x with 1 thread, but then a replica is too slow to meet the TPOT target) (Stage 6, quick check).
15. **On the real laptop cluster the predictive controller works but does not save: 16% more replicas than KEDA (1.99 vs 1.72) for the same SLO attainment within run-to-run spread (78.9% vs 77.0%; 2 runs each).** It had a second replica ready 49 s earlier (87 s vs 136 s). Misses were mostly per-token speed, i.e. replicas contending for one CPU, which more replicas cannot fix (Stage 6).
16. `Win32_Battery.BatteryStatus` can report "on AC" while the battery drains; the power check now asks the battery driver (Stage 6).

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

**2026-10-05:** created `C:\Users\saadm\.wslconfig` (memory=12GB, swap=8GB) and restarted WSL.
WSL now sees 11 GiB RAM + 8 GiB swap; Docker reports 11.7 GiB / 20 CPUs. Laptop on AC power.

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

## Stage 2 — kind + Deployment + Service + Prometheus + Grafana (2026-10-05)

**Built:** `pas cluster up|down|status|render`. All Kubernetes YAML is generated from the config and the
backend's ContainerSpec (`src/pas/deploy/`). Components: single-node kind cluster (kindest/node:v1.37.0,
containerd 2.3.4), kube-prometheus-stack chart 91.9.0 (Prometheus, operator, kube-state-metrics, Grafana;
alertmanager/node-exporter/control-plane scraping disabled), Deployment `llm-server` (Guaranteed QoS,
4 CPU / 1 GiB, readiness on /health every 1 s), NodePort Service on localhost:8000, PodMonitor (5 s scrape),
Grafana dashboard "LLM serving (pas)" at localhost:3000/d/pas-llm-serving. Laptop on AC for all of this.

**Problems hit and fixed**
- `kind load docker-image` fails with Docker 29 (containerd image store): `docker save` lists every
  architecture in the image index, only amd64 is present, and kind imports `--all-platforms` →
  "content digest ... not found". Fix: `docker save --platform linux/amd64 | ctr -n k8s.io images import`.
- A new PodMonitor takes **~3 min** to become a live scrape target (operator → Secret → kubelet sync
  into the Prometheus pod → config reload). Traffic in that window is served but never recorded.
  `cluster up` now waits until every ready pod is a healthy target (step 7/7). New *pods* under an
  existing PodMonitor are discovered within seconds.

**Measurements** (single runs unless noted)
- Request through the Service, AC power: TTFT 68 ms, TPOT 17.6 ms. Matches the first Stage 1 run
  (59 / 16.4 ms) and not the battery runs (≈190 / 25 ms). This supports the battery-throttling hypothesis.
- Scale 1 → 3: new pods ready ≈3 s after `kubectl scale`. Kubernetes condition timestamps have only
  **1 s resolution**, too coarse for 2–3 s laptop startups. Stage 3 needs finer sources (server logs,
  our own watch timestamps).
- One pod, 64-token outputs, short prompts, N concurrent requests:
  | N | TPOT | total decode throughput |
  |---|---|---|
  | 1 | 16.6 ms | 60 tok/s |
  | 2 | 23.2 ms | 86 tok/s |
  | 4 | 33.5 ms | 119 tok/s |
  **CPU batching gives ~2x throughput at batch 4. GPU decode is memory-bound, so batch 4 there is almost
  free (~4x).** The laptop's per-replica capacity curve therefore has a different shape from a GPU's, and
  laptop conclusions about "how many replicas are needed" do not transfer directly. Stage 3 sweeps this properly.
- 12 concurrent requests via the Service across 3 pods split **3 / 3 / 6**. kube-proxy picks a pod at
  random per connection, so one pod got 6 requests for 4 slots, and 2 queued → max TTFT 4.6 s vs
  p50 0.5 s. That is placement imbalance (a Phase 4 waste category) already visible at 3 pods. TPOT
  p50 was 64 ms, worse than the single-pod numbers because the 3 pods (12 threads) share P/E cores.

**Key finding: Kubernetes scale-down aborts in-flight requests by default.**
- Test: 6 requests (400 tokens each) across 3 pods; at t = 4 s scale 3 → 1.
- Without a hook: **4/6 requests cut off** mid-stream (60–165 of 400 tokens received,
  "peer closed connection"), and the removed pods ended in `Error`.
  **Correction (rerun with abort mode, after fixing the client to record elapsed time on errors):**
  llama-server does *not* exit at once on SIGTERM. Tokens stopped right after the scale-down (≈100/400
  received at t ≈ 4 s), but the connections stayed open until **t = 34.3 s = 4 s + the 30 s grace period**,
  which is consistent with a SIGKILL at the grace limit. So clients see a ~30 s freeze, then an error. The
  replayer therefore needs a stall timeout to classify these, and "abort" costs 30 s of pinned replica time,
  not 0.
- With the new `drain` preStop hook (wait until running = queued = 0, then SIGTERM;
  terminationGracePeriodSeconds = drain_timeout_s): **6/6 completed**. The 2 removed pods stayed
  Terminating ≈13 s to finish, then exited cleanly. Those 2 × ≈13 s are the "pinned replica-seconds"
  the Phase 4 study will measure.
- Implications: (1) `request_action: drain` is now real, and `abort` reproduces the Kubernetes default;
  baselines must state which they use. (2) The drain hook is built from canonical metric names, so vLLM
  reuses it. Whether vLLM itself drains on SIGTERM must be checked in Phase 2; don't assume.
  (3) A client holding a keep-alive connection to a draining pod could still send it new requests; the
  replayer should use fresh connections.

**Other changes:** the client now records elapsed time and partial tokens for failed requests, and only
counts a request as OK if the server sent a finish_reason. `pas smoke` uses a single connection so all
three of its calls hit the same pod.

**Open questions**
- Exact replica capacity curve (prompt length × concurrency) → Stage 3.
- Does the drain settle period (3 s) fully cover kube-proxy propagation under load? Measure in Stage 5.

### 2026-10-05: independent code review of Stage 2 (subagent) and fixes
Seven findings; all fixed and tested (29 unit tests):
1. **Drain could end early, silently:** any curl failure was treated as "server gone". Now only exit 7
   (connection refused) ends it; timeouts and HTTP errors are retried (`curl -m 5`).
2. **Drain failed open:** a missing or labelled metric read as 0 = idle. Now labelled series are summed
   (vLLM style), and a missing metric counts as busy (the grace-period kill makes it visible).
   `tests/test_drain_script.py` runs the real script under `sh` with a fake curl replaying sequences.
   Also checked inside the image: it uses **mawk** (laptop: gawk) and parses correctly.
3. **Cost panel hid draining pods:** `kube_deployment_status_replicas` stops counting a pod once it
   terminates. Confirmed live: during a drain, Deployment status said 1 while 3 pods held CPUs.
   The panel now counts scheduled pods (`kube_pod_status_scheduled`), plus a "draining" series.
4. `scrape_interval_s` is now an integer >= 1 (Prometheus rejects "0.5s").
5. The CPU panel's rate window now covers >= 4 cAdvisor scrapes (10 s interval).
6. `cluster up` now refuses to continue if the existing cluster's ports, mounts or node image differ
   from the config (kind can't change them; previously silently ignored).
7. Exact image-tag match in the node; transient kubectl errors no longer crash the scrape wait; docker
   save errors are reported; terminating pods are excluded from "ready".

**End-to-end verification after the fixes** (cluster deleted and rebuilt from scratch: 354 s):
`pas cluster up` (fresh, then idempotent rerun), smoke test through the Service (TTFT 127 ms,
TPOT 15.5 ms, checks OK), all 15 dashboard queries return data, scale 1 → 3 → 1 with drain: 6/6 requests
completed, draining pods held 2 → 1 → 0 as their requests finished, no FailedPreStopHook events.
Abort mode via `--set request_action.policy=abort`: 4/6 broken (see the correction above).
Reproduction scripts: `scripts/stage2/load_spread.py`, `scripts/stage2/scaledown_inflight.py`.

### 2026-10-05: Prometheus lag (found while re-running scripts after the DRY refactor)
Prometheus answers from its last scrape, so its data is up to one scrape interval (5 s) old. Seen twice:
the drain test showed `draining=0` 3 s after the scale-down, and `load_spread.py`, run right after another
test, counted 800 tokens from the previous test as its own (+1056 tokens instead of +256). Fixed by
waiting 2 scrape intervals before the "before" snapshot. **Any controller that reads Prometheus inherits
this delay**: the EWMA-UCB controller (Stage 6) should read pods' /metrics directly or account for it.
Also seen: the first request after `cluster up` reconfigured things had TTFT 798 ms (normally 63–127 ms).
A single outlier; warm-up is measured properly in Stage 3.

### 2026-10-05: DRY refactor, documentation layer, bugs found while documenting
**Refactor (no behavior change for experiments):** default values now live only in `configs/base.yaml`;
backend params have a typed schema validated at config load; dashboard, drain hook and scripts read metric
names from `backend.metric_map`; one Prometheus client (`pas/prom.py`); shared `run()`, `wait_until()`,
`PasError` (`pas/util.py`); scripts take ports/namespace from the config. Re-verified live: cluster up
(idempotent), smoke via Service and locally, drain 6/6, load spread.

**Documentation:** `docs/GUIDE.md` (project overview) and `docs/walkthrough/` (every line of all 23 code
files explained, about 5,000 lines). `tests/test_docs_walkthrough.py` fails if any line is missing, out of
order, or under a wrong `Lines A–B` heading; `scripts/docs_sync.py` renumbers headings and lists the chunks
to update after a code change.

**Bugs found by writing the walkthrough** (all fixed, with tests):
1. A malformed `--set` printed a Python traceback; it is now a clean `error:` line.
2. A failing shell command (`CalledProcessError`) printed a traceback; it is now one line with the
   command, exit code and stderr.
3. A typo in `request_action.params` (e.g. `drain_timout_s`) was silently ignored; now `DrainParams` rejects
   it, and `cluster up` builds all manifests first so it fails before creating anything.
4. Nothing enforced `min_replicas <= initial_replicas <= max_replicas`; now a config error.
5. The `base.yaml` comment still said llama.cpp "exits on SIGTERM" (disproved earlier); corrected.

Lesson from the process: five parallel writers sharing one scratch folder overwrote each other's
template (same filename), which silently replaced one page's content. It was caught by the coverage
test ("documented twice"). Parallel workers need private working directories.

Still open: `autoscaler`, `victim_selection` and `routing` params have no schemas yet. Each policy gets
one when it is implemented (Stages 5–6), following the `DrainParams` pattern.

## Stage 3 — cold-start breakdown and per-replica capacity (2026-10-05 to 2026-10-08)

**Built:** `pas profile startup` (phase-by-phase replica startup, repeated runs) and `pas profile capacity`
(closed-loop concurrency sweep + open-loop Poisson rate sweep per request shape). Every run writes
`results/<timestamp>_<kind>_<name>/` (resolved config, environment snapshot incl. git commit, power source,
model sha256; per-request JSONL). Summaries go to `profiles/laptop-cpu/qwen2.5-0.5b-instruct.yaml`, the
machine-readable profile later stages read. Measurements refuse to run on battery. Exact-length, unique
prompts via the server's `/tokenize`. Batch: `scripts/stage3/measure_all.py`. Optional emulated GPU-like
startup delay (`cluster.emulated_startup_delay_s`, init container; off) verified: a 10 s setting measured 10.1 s.

### Method problems found and fixed during the stage (each would have produced wrong numbers)
1. **The WSL wall clock jumps.** WSL re-syncs its clock with Windows; it stepped back ~0.5–0.8 s mid-run in
   3 of 30 startup runs. One produced an impossible "0.88 s startup" (container running before the pod
   existed). Fix: every timestamp is paired with the monotonic clock; a run whose wall−monotonic offset moves
   by >20 ms is marked invalid and excluded (2 of 20 in the final run). Load-step durations now use the
   monotonic clock only.
2. **Tiny samples.** The first capacity run used fixed-length steps, so slow open-loop steps had 1–4 requests
   and their "p95" meant nothing. Fix: each step runs until ≥30 requests (within 20–360 s); shorter steps are
   flagged `low_count`. Capacity was re-measured.
   - Second round of the same problem: open-loop steps were still sized by *duration* (30 / rate seconds).
     With the same random seed in every step (deliberate: "common random numbers", so steps differ only in
     rate), that duration held exactly 23 arrivals every time. Now arrivals are generated by *count*, and the
     cap was raised to 360 s so the slowest shapes (~0.1 req/s at half load) can reach 30. Re-measured again.
3. **My own probe overhead was counted as server time.** "first_token" first included our port-forward setup
   (~0.3 s); now it is Ready + first-request TTFT, and our delay is reported separately (`probe_gap_s`).
4. Profilers now deploy their own config before measuring (the deployed replicas must match the saved config),
   and the load generator flags itself if it can't keep the open-loop schedule.

### Findings about this machine
- **WSL hides the CPU topology.** Inside WSL the i9-13900H appears as 10 identical 2-thread cores; which
  physical core (P or E) runs a vCPU is decided by Windows at runtime. Replicas can't be pinned to P-cores from
  WSL, so P/E noise can only be handled statistically (repeats, spread, drift checks). `hardware.cpuset` still
  works on ordinary Linux (e.g. GPU nodes).
- **"Cold page cache" isn't cold on WSL.** Dropping Linux's page cache changed nothing (weights_load 0.73 vs
  0.70 s, 10 runs each): the virtual disk is a file on Windows, and Windows caches it. A real cold read can't be
  produced from inside WSL, so the laptop batch no longer measures it. (On this small model, reading the file is
  not the bottleneck anyway: weights_load is mostly CPU work.)
- The first startup after the machine sat idle for 2 days took 6.8 s vs ~1.7 s afterwards (one observation).

### Startup breakdown (final: results/20261008-102034_startup_stage3, 18 valid runs, 2 excluded for clock jumps)
Warm page cache, image pre-loaded on the node, AC power. Milliseconds.

| phase | p50 | p10–p90 | min–max | what it is |
|---|---|---|---|---|
| api | 263 | 238–290 | 212–366 | `kubectl scale` → pod object exists (includes starting kubectl) |
| scheduling | 9 | 7–14 | 5–16 | pod assigned to the node |
| container_start | 621 | 589–694 | 582–713 | containerd creates and starts the container |
| runtime_init | 17 | 15–31 | 15–45 | llama-server starts, begins loading |
| weights_load | 776 | 715–857 | 708–2341 | mmap weights + parse the 150k-token vocabulary (CPU-bound) |
| context_init | 9 | 5–20 | 5–24 | threads, KV cache, warmup |
| ready_detection | 607 | 348–726 | 198–835 | waiting for the next 1 s readiness probe + propagation |
| first_token | 81 | 75–101 | 72–118 | TTFT of the first request (16-token prompt) |
| **total to ready** | **2259** | 2075–2562 | 1909–4105 | |
| **total to first token** | **2340** | 2154–2645 | 1982–4182 | |

First-request TTFT 81 ms (p10–p90 75–101) vs second 78 ms (73–86): a small warm-up penalty this time. The
755 ms first request seen in Stage 2 was not reproduced; it happened right after a Helm upgrade (CPU contention).

**What this means for the research.** On the laptop a new replica serves after ~2.3 s, and ~27% of that is
waiting for the readiness probe. On GPUs the published number is ~50 s for <10B models (Phase 2 will measure
it). At ~2 s, scale-up lateness almost doesn't exist on this testbed: a reactive autoscaler only pays for its
detection delay, not for startup. Studying scale-up lateness on the laptop therefore requires the emulated
startup delay (decision pending; see the Stage 3 report). Also, ~0.6 s of every startup is the readiness-probe
period, a knob worth remembering when startup matters (on GPUs it's a small fraction).

### Capacity of one replica (final: results/20261008-103611_capacity_stage3)
4 CPUs, 4 slots, via the Service, ≥30 requests per step (3 steps capped at 360 s with 22–29), AC power,
Windows power plan "Balanced". Drift between the start and end reference points: +2.2%.

| shape (in/out tokens) | idle TTFT p50 | idle TPOT p50 | max req/s | max out tok/s | batch gain C1→C4 | usable rate (TTFT ≤ 2 s, TPOT ≤ 200 ms) |
|---|---|---|---|---|---|---|
| 128 / 128 | 0.74 s | 21.7 ms | 0.52 | 66.6 | 1.81× | 0.39 req/s (75% of max) |
| 512 / 128 | 2.86 s | 21.8 ms | 0.26 | 32.8 | 1.40× | **none**: idle TTFT already > 2 s |
| 1024 / 64 | 4.72 s | 20.6 ms | 0.18 | 11.7 | 1.10× | **none** |
| 128 / 512 | 0.62 s | 23.6 ms | 0.15 | 78.9 | 1.82× | 0.12 req/s (75% of max) |

Open-loop p95 TTFT for 128/128 by load (fraction of max): 50% 0.69 s, 75% 1.15 s, 90% 2.19 s, 100% 4.71 s,
120% 6.64 s. For 128/512: 75% 0.85 s, then 90% 6.29 s (a cliff, not a slope).

**What it shows**
- **Prefill dominates on CPU:** ~200 prompt tokens/s per replica (1024 tokens → 4.7 s before the first output
  token, with no other load). Decode is ~21 ms/token for one stream.
- **Batching helps decode, not prefill.** 4 concurrent requests give 1.8× throughput for short prompts, 1.4× for
  512-token prompts, 1.1× for 1024-token prompts. A long prefill stalls every other request's decoding: with 4
  concurrent 1024-token requests, TPOT p50 rose from 21 ms to 198 ms (p95 274 ms). (GPUs: chunked prefill exists
  precisely to limit this; on GPUs, batched decode is close to free.)
- **The replica saturates at its slot count (4).** At 8 concurrent requests throughput is flat and TTFT is
  dominated by queueing (27 s p50 for 128/512).
- **Tail latency breaks well before full load,** and abruptly: p95 TTFT doubles from 75% to 90% load. This is
  queueing behaviour with bursty (Poisson) arrivals, and it bounds how hot an autoscaler can run replicas: on this
  testbed ~75% of the closed-loop maximum is the usable capacity for short prompts.
- **The current SLO (TTFT 2 s) is impossible for ≥512-token prompts on this CPU** even with zero load. Laptop
  SLOs must be set relative to the hardware (decision pending; see the Stage 3 report).

**Variation between sessions is much larger than within one.** The same sweep on 2026-10-05 (first version,
partly with too few requests per step) measured 128/128 at 0.46 s idle TTFT and 50 tok/s for one stream;
today 0.74 s and 34 tok/s, about 30% slower, while drift *within* each run was 2–5%. Candidate causes (not
separable from the data): Windows power plan "Balanced" rather than "Best performance" (not visible to our
battery check), Grafana using ~18% of a CPU in the background, a documentation agent briefly running at the
start of today's run, thermal state. **Consequences for Stage 5:** compare policies only within one session,
interleaved (A, B, A, B; Stage 4 used ABBA), with a reference step at the start of every experiment that is checked against the
profile; never compare numbers measured on different days.

### 2026-10-09: decisions after Stage 3 (made by the user)
1. **Laptop SLOs scale with prompt length.** A request violates the TTFT SLO if its TTFT exceeds
   5 × the unloaded TTFT for its prompt length (from the capacity profile); TPOT SLO 100 ms (≈5 × the
   unloaded ~21 ms). Same rule later on GPUs ("SLO scale", as in DistServe). Implemented in Stage 4.
2. **Experiments run both with and without an emulated GPU-like startup delay** (~50 s, replaced by the
   Phase 2 measured value), results labelled. Doubles experiment time; needed because laptop startup
   (~2.3 s) hides scale-up lateness.

## Stage 4 — trace replay at fixed replica counts (2026-10-09 to 2026-10-12)

**Built:** `pas fetch-trace` (BurstGPT_1.csv, 52 MB, v2.0 release), `pas trace stats`,
`pas replay [--session-check]`; `src/pas/slo.py` (length-scaled SLOs), `src/pas/trace.py` (window, filters,
clamping, compression, rate scaling), `src/pas/replay.py`; pod identity in every response; a session check
(`profiling.capacity.session_check`); `scripts/stage4/replay_fixed.py`: replays at 1, 2, 3, 4, 4, 3, 2, 1
replicas ("ABBA", so steady drift hits every count alike), each with its own session check (~3 h).

### BurstGPT_1, characterized (whole file)
- 1,429,737 requests over 61.0 days; ChatGPT 85%, GPT-4 15%; API log 89%, conversation log 11%.
- 1.8% failed (0 response tokens); skipped by default.
- Prompt tokens: mean 622, p10 76, p50 262, p90 1824, p99 3389, max 29,665.
  Output tokens: mean 126, p10 3, p50 36, p90 276, p99 1505.
- Mean rate 0.27 req/s, but **extremely bursty**: inter-arrival CV 13.3 (Poisson: 1); per-minute counts p50 2,
  p99 206, max 1250. Busiest 10 minutes: 11.2 req/s. Strong daily cycle (~10x between 7 am and midday).

### Choosing a replay window (a lesson)
- First pick, by *mean* prompt length matching the trace (618 vs 622), turned out to be a templated batch job:
  prompts p10/p50/p90 422/673/701 tokens, outputs p50 13. Matching a mean says little about a distribution.
- Re-selected by comparing p10/p50/p90 of prompt and output lengths with the whole trace, among the 165
  20-minute windows with 0.4–0.6 req/s. **No window is close** (best: percentiles ~1.5x off on average): the
  request mix shifts over the trace, so a 20-minute window is not a sample of the whole. Experiments must state
  their window; Phase 3 should use several.
- Default: start 2,406,000 s (day 28), 20 min, 603 requests, 0.50 req/s mean, 1.6 req/s peak (10 s), CV 3.0,
  prompts p10/p50/p90 163/527/1127, outputs 2/48/308. Burstier alternative: 2,550,000 (peak 3.1 req/s, CV 5.4).

### SLO model (user decision 2026-10-09) and what it changes
- Idle TTFT fitted from the capacity profile: **0.19 s + 4.56 ms per prompt token** (~220 prompt tokens/s).
  TTFT limit = 5x that: 3.9 s at 128 tokens, 6.9 s at 262 (trace median), 24 s at 1024, 47.6 s at 2048.
  TPOT limit 100 ms.
- The capacity profile keeps raw percentiles, so it was re-judged under the new SLO without re-measuring.
  Usable rate per replica: 128/128 0.47 req/s (90% of max), 512/128 0.26 (capped at max, see below),
  1024/64 **none**, 128/512 0.12 (75%).
- **Long prompts fail on TPOT, not TTFT:** with 1024-token prompts p95 TPOT is 211 ms already at 50% load.
  One request's prefill stalls every other request's decode on the same replica. llama.cpp's batch size
  (`-b`, how many prompt tokens are processed per step) is its knob for interleaving; worth testing as a
  backend parameter (cf. chunked prefill on GPUs).
- Usable rate is now capped at the closed-loop maximum: at 120% of max for 512-token prompts every step still
  "passed" (the queue grows without bound but too slowly for a ~30-request step under a 14 s TTFT limit).

### Functional replay (on battery; labelled `functional`, not a result)
2 replicas, first 2 minutes of the window (0.95 req/s, busier than the window's average): 114 requests,
**pod identity worked** (51/51 per pod), SLO attainment 1.8%, TTFT p50 146 s, 12 client timeouts (300 s,
0 tokens received). 2 replicas (~0.6 req/s at this mix) were overloaded, and the CPU was throttled.
Session check on battery: **78%** of the profile's reference throughput (flagged, as intended).

### Open questions this raised
- When a client times out, does llama.cpp stop working on the abandoned request? If not, that's wasted work
  (a waste category for Phase 4). Answered in the Stage 4 results below: generation stops, some prefill is wasted.
- Saved configs from older runs no longer validate against the current schema (fields were added); a run is
  reproduced from its config *plus* the git commit in `environment.json`, which is how it was designed. A
  config-upgrade step may be worth adding if this becomes common.

### 2026-10-09: review fixes before measuring (found by the walkthrough writers)
Failed requests were counted as passing TPOT (overstated TPOT attainment); cost stopped at the last
*successful* request (trailing timeouts uncounted; now `makespan_s` to the last end of any request);
the end-of-session check was only printed; the batch ran 1→4 once (drift would look like a replica-count
effect; now ABBA with a check per replay); a jitter edge case in `trace.describe`; `pas replay` couldn't
run a session check (`--session-check`); fixed-mode `idle_ttft_s` crashed; a capacity config check ran
minutes into the sweep; a misleading comment. Known limit kept: TTFT limits for prompts > 1024 tokens are
extrapolated from the 128–1024 token profile points.

### 2026-10-11: first Stage 4 measurement aborted; review fixes; re-run
A code review (agent) during the first real run found that **BurstGPT timestamps are whole seconds**: 293
of the default window's 603 requests share their second with 1–3 others, so the replayer sent them in perfect
sync. That's an artifact of the trace's rounding, not user behaviour, and inflates queueing at every replica
count. The run was stopped after ~25 min (its first session check had read 123% of the profile) and its partial
data deleted. Fixed before re-running (commit 1e06c41):
- `trace.spread_within_second: true` spreads each request uniformly within its second (seeded).
- Records are written as each request ends; one request's unexpected error no longer ends the replay.
- TTFT percentiles of successful requests hid timeouts; summaries now add `timeouts` and
  `ttft_incl_failures_s` (failures counted at their give-up time, a lower bound).
- Replays wait until replicas are idle before measuring (leftover work would slow the next run).
- KV cache too small for the trace's worst case: 4 slots × (2048 + 512) = 10240 > 8192 → ctx_size 10240,
  and replay refuses a config where it doesn't fit.
- One HTTP client per run with keep-alive off (still one connection per request): building a client per
  request cost ~20 ms of CPU and blocked the event loop; open-loop send lag fell from up to 150 ms to 4 ms.
- Crash cleanup restores the replica count too (`kubectl apply` leaves a scaled count alone).
- Startup profiler restarts an expired pod watch; DRY clean-ups (namespace selector, restore helper).
Functional check after the fixes (2 replicas, 60 s of trace, AC): 56/56 ok, 29/27 requests per pod, lag ≤ 4 ms.
Note: ctx_size changed after the capacity profile; the profile's shapes never exceeded 4,352 tokens of KV in
use (< 8192), so its numbers are unaffected.

Also produced by parallel agents: `docs/design/stage5-autoscalers.md` (KEDA on running+queued requests as the
main baseline, HPA-CPU as the naive one, both native; cost from pod lifecycle; `pas experiment run`) and
`docs/design/phase2-gpu-checklist.md` (cluster fact-finding script, vLLM metric names, vLLM likely aborts
in-flight requests on SIGTERM by default (`--shutdown-timeout` 0), startup markers, pod-identity options).

### 2026-10-11/12: Stage 4 results (8 replays, ABBA order 1,2,3,4,4,3,2,1, one session, AC)
Default window (BurstGPT_1 from 2406000 s, 1200 s, 603 requests, mean 0.50 req/s, peak 1.6 req/s over 10 s),
requests spread within their second, scaled SLO (TTFT ≤ 5 × idle TTFT, TPOT ≤ 100 ms). A request is given up
after 300 s **without data** (a read timeout, not a total deadline: successful requests reached TTFT 322 s and
end-to-end 650 s). Code: commit 1e06c41 (see "provenance" below).
Data: `results/20261011-1440..1711_replay_stage4`; `pas analyze` output and the server-side numbers
(`scripts/stage4/server_side.py`, averages over each replay) are copied to `docs/figures/stage4/`.
Session checks: 121-130% of the profile's reference throughput (a fast session; all runs alike).

| Replicas | SLO attainment (2 runs) | Given up (of 603) | Replica-seconds | CPU cores used (avg) | Generated tok/s (server) | Median TPOT (successful) |
|---|---|---|---|---|---|---|
| 1 | 5.3%, 5.0% | 341, 346 | 1,205 | 3.84, 3.89 | 20.6, 19.8 | 76, 72 ms |
| 2 | 8.8%, 8.6% | 280, 301 | 2,411 | 7.15, 6.99 | 25.9, 22.4 | 115, 93 ms |
| 3 | 8.6%, 10.6% | 270, 276 | 3,617 | 10.08, 10.11 | 25.6, 26.1 | 128, 117 ms |
| 4 | 9.5%, 10.3% | 250, 259 | 4,823 | 13.02, 13.11 | 26.2, 26.1 | 184, 145 ms |

- **More replicas added little capacity on this laptop.** 4 replicas used 3.4x the CPU of 1 but the servers
  generated only 1.26-1.34x the tokens (all four 1-vs-4 run pairs; server counters agree with the client within
  1%). Per-request TPOT got worse as replicas were added: the replicas slow each other down. Likely causes,
  which these data can't separate: shared memory bandwidth, and 16 busy threads exceeding the 6 performance
  cores (12 threads), spilling onto hyperthreads and efficiency cores. (Weak batching inside one replica,
  Stage 3, suggests compute matters too; a single-replica thread-count sweep would tell more.)
- **Every count was overloaded,** so these are capacity-under-overload numbers, with a caveat: the mix of
  requests that completed differs by replica count, and some work went to requests that were later given up.
  The window asks for ~302 prompt + 43 output tokens/s; 4 replicas delivered roughly 58% of it, 1 replica 40%.
  41-57% of requests were given up (mean 48%) and median TTFT including them is the 300 s limit at every
  count. A window where replica count matters on the laptop must sit between those levels
  (`trace.rate_scale` ≈ 0.4-0.5), a narrow band; an unsaturated rerun would confirm the capacity ratio.
- **What the replica count changed is small and mostly 1 → 2.** Attainment means: 5.1, 8.7, 9.6, 9.9%. The two
  passes per count differ by 0.2-2.0 points, so beyond 2 replicas the differences are within run-to-run spread
  (n = 2 per count).
- **Machine-adjusted attainment** (TTFT limits divided by the session ratio) moves results by ≤ 0.5 points:
  almost every failure is a give-up, far beyond any limit.
- **Work for abandoned requests:** server-side generated tokens exceed those received by clients by < 1%, so
  llama.cpp stops generating when a client gives up. But 8-20% of the prompt tokens the servers processed
  belonged to requests that were later given up (20% with 1 replica, 8-9% with 4). A waste category to
  measure properly on vLLM.
- **Placement:** busiest pod / even share up to 1.17 (connection-level balancing; `pas analyze`).
- **Provenance slip:** all 8 replays ran the code of commit 1e06c41 (Python loads code at start); the 7 later
  results folders record 1b2272d/clean because commits were made during the run and `environment.json` re-read
  git per folder. Fixed: git state is now read once per process, and only code paths count as dirty.

**Consequence (decided with the user 2026-10-12):** Stage 5 autoscalers still run on the laptop, to prove the
control loop, cost accounting and drain behaviour end to end, with windows sized for the laptop and gains
labelled "machinery only". Then a discrete-event simulator (pulled forward from Phase 3) runs the same policy
code with GPU-like replicas; it is first validated by predicting these laptop results.

### 2026-10-12: maintainability refactor (no behaviour change)
Branch `refactor`, merged after this entry. Policy settings moved to a registry (`plugins.py`; keys are now
`<section>.params.<policy>.*`, e.g. `autoscaler.params.static.replicas`, `request_action.params.drain.timeout_s`);
replica operations to `deploy/ops.py` (`prepare_replicas`, `measurement_session`) and `deploy/kube.py`; the
session check to `profiling/session.py`; leftover constants to `configs/base.yaml`; `SloModel` can be rebuilt
from a run's `slo.json`, so `pas analyze` judges every run against its own SLO; tests reorganized by module
(113 test functions, 221 test cases with the walkthrough check); walkthrough rewritten more compactly. Bugs found and fixed on the way: `pas analyze` crashed when
every request of a run failed; the provenance slip above; one `kubectl` call bypassed `util.run`. Checked on
the cluster after the refactor: smoke test OK; a 60 s replay ran end to end (results then deleted).
Older results folders' `config.yaml` use the old keys (reproduce them with the commit in `environment.json`).
An independent audit agent then checked every document against the code and data; fixed: committed analysis
output predated a code change (regenerated); the "300 s timeout" is a read timeout (no data for 300 s), not a
total deadline (now `experiment.request_timeout_s` in the config, saved with every result; the startup
clock-jump limit moved to `profiling.startup.max_clock_jump_s` too); server-side numbers that had been read by
hand are now computed and saved by `scripts/stage4/server_side.py` (averaged over each replay, which changed
"4x the CPU, 1.36x the tokens" from a mid-replay snapshot into 3.4x and 1.26-1.34x); the cause of the poor
scaling is stated as likely, not proven; `pod_imbalance` now divides by an even share (a pod that served
nothing used to be invisible); a git-status parsing bug could record code edits as clean; Stage 2 scripts
check for AC power. Checked on the cluster afterwards: smoke test, session check, 60 s replay (rate_scale 0.3,
1 replica: 12/12 ok, 75% SLO attainment).

## Stage 5 — autoscalers on the laptop (started 2026-10-12)

### CPU as a scaling signal (quick check, AC, 1 replica, cAdvisor rate)
Idle: 0.0 cores. One running request (2,000-token output): 2.46 of 4 cores (62%). Saturated (Stage 4): ~3.85 (96%).
So CPU rises with the first request but can't tell "2 running" from "4 running + 10 queued": the CPU HPA is
the naive baseline, as designed (docs/design/stage5-autoscalers.md).

### Groundwork done; next steps (handover)
Done: chart versions (`cluster.keda_chart_version` 2.21.0, `metrics_server_chart_version` 3.14.0, both verified
available); policies `keda` and `hpa_cpu` with strict settings in `plugins.py` and defaults in base.yaml;
`monitoring.requests_in_system_query` (the KEDA signal, also used by `ops.wait_idle`); `PROMETHEUS_IN_CLUSTER`.
Decision: no separate `pas experiment`; `pas replay` gains autoscaler policies (a replay plus a policy is the experiment).
Next, in order:
1. `deploy/autoscalers.py`: render the KEDA ScaledObject (Prometheus trigger, `AverageValue` target, explicit
   HPA behavior) and the CPU HPA; apply / remove all / wait for `ScalingActive`. `pas cluster up` installs KEDA
   and metrics-server (`--kubelet-insecure-tls`). `ops.restore_base_config` must also remove autoscaler objects.
2. `kube.PodWatcher` passes the event type too (DELETED = pod gone); record pods.jsonl during replays.
3. `prom.query_range`; export replica/HPA series after each run.
4. `replay.py`: for keda/hpa_cpu, start at `min_replicas`, apply the policy, record pods, replay, keep recording
   for `tail_s`, remove the policy; cost from pod intervals (starting / serving / draining), cross-checked
   against the `holding` series; per deleted pod, its in-flight requests at deletion (from requests.jsonl).
5. `analysis.py`: group by policy, not only replica count. `scripts/stage5/compare.py`: ABCCBA session.
6. Laptop-sized window: `trace.rate_scale` 0.3-0.5 (0.3 gave 75% attainment on 1 replica, 60 s check).

### 2026-10-19: scope reduced (user decision)
Laptop replicas barely add capacity (Stage 4), so a trace-replay comparison of autoscalers here would mostly
measure CPU contention. Stage 5 is reduced to what carries over to a GPU cluster: the control-plane reaction
times of KEDA and the CPU HPA, for the simulator. Stages 6-7 (EWMA-UCB, first comparison) move to the
simulator; GPU replica speed is to come from published profiles (e.g. Vidur; to be fact-checked), with a short
GPU run later to validate. Items 2-6 of the handover list above are dropped (kept in the design doc).

### Built: `pas profile reaction`
`deploy/autoscalers.py` (ScaledObject, CPU HPA, explicit behavior), `ops.apply_autoscaler / remove_autoscalers /
wait_autoscaler_active` (restore also removes autoscalers), `cluster up` installs KEDA 2.21.0 and metrics-server
3.14.0, `Prometheus.query_range`, `profiling/reaction.py`. One run = remove autoscalers, 1 ready idle replica,
apply the policy, wait for ScalingActive + 2 scrapes, closed loop of 8 requests (128 in / 256 out) for 120 s,
then wait until back at 1 replica. A thread snapshots HPA + Deployment + pods every 1 s (kubectl call ~0.25-0.3 s;
0 failed calls). Kubernetes v1.37.0 (kind), sync period 15 s and tolerance 0.1 at their defaults.

Pilot (30 s scale-down window, 1 run each, discarded) found an analysis bug: the CPU HPA wanted its 3rd replica
6 s *after* the load had ended (CPU reaches it late), so "first drop below the overall peak" fired at once.
Fixed: the scale-down decision is the first drop below the highest count wanted so far; `last_up` is recorded.

### 2026-10-19: reaction times (results/20261019-101532_reaction_stage5, AC, ABBA x3, 300 s window, laptop startup)
Seconds in the (fast) Linux clock; median [min-max] over 3 runs.

| | KEDA (in-system, target 3) | CPU HPA (70%) |
|---|---|---|
| peak replicas wanted | 3, 3, 3 | 3, 4, 4 |
| load -> visible in Prometheus | 1.0 [1.0-5.0] | (not via Prometheus) |
| load -> HPA decides | **2.9 [1.9-6.8], biased low (below)** | 34.9 [17.8-48.0] |
| decision -> pod exists | 0 (within one poll) | 0 |
| pod -> Ready | 3.0 [2.0-3.1] | 3.1 [3.0-4.1] |
| load -> first extra replica serving | 5.9 [5.0-8.8] | 38.0 [21.8-51.0] |
| load -> all wanted replicas ready | 5.9 [5.0-8.8] (one step) | 96.9 [69.0-113.2] (1->2->3->4, a sync each) |
| load ended -> HPA wants fewer | 286 [266-291] | 309 [300-313] |
| load ended -> back at 1 replica | 298 [291-302] | 315 [305-333] |
| drain of a removed pod (idle) | 5.0 (6 pods) | 5.5 (8 pods) |

All 263 requests ok. What it shows:
- The CPU HPA is slow and climbs one step per sync: CPU is averaged by metrics-server (15 s resolution) and
  each sync only adds what the current utilization justifies (110% of request -> 2 pods, then 3, then 4).
  It ended at 4 replicas for a load KEDA served with 3 (CPU stays ~90%+ with 2-3 requests per pod).
- Scale-down is the window: both hold the extra replicas ~300 s after the load. KEDA's drop comes 9-34 s
  *before* 300 s after the last request ended, because the in-system count falls as the final requests
  finish (the load tapers over 8-18 s after clients stop); the 266 s run is not fully explained by that.
- **Artifact: KEDA's decision delay is biased low.** `wait_autoscaler_active` returns just after an HPA sync,
  then the run waits 2 scrapes (12 s) and starts the load, so the load starts ~13-14 s into a 15 s sync
  period and the next sync comes ~1-2 s later. The expected wait for a sync is uniform over 0-15 s (pilot:
  10.8 s). Fix: start the load at a random phase. The CPU HPA's longer, variable pipeline hides it.
- **Clock: Linux runs fast vs Windows (+9% over 60 s, idle; wall clock stepped back 1-2 s every ~32 s,
  28-37 s per run).** All durations above, and Kubernetes' own timers (sync, windows, probes), run on this
  clock, so their ratios are consistent, but in real time they are ~6-9% shorter. Stage 4 replays drifted
  +1.2-2.3% (computed afterwards from sent_at vs sent_mono). Clocksource is `tsc`; on WSL2 with a hybrid
  (P/E-core) CPU it is known to be unreliable; `hyperv_clocksource_tsc_page` is available. Not changed yet.
- The profile file was NOT updated with these numbers (reverted) until the two issues above are fixed and
  the measurement is repeated.



## Stage 6 — predictive controller, forecaster, simulated benchmark (2026-11-12 to 2026-11-13)

The course deliverables (project D12): a predictive autoscaling controller, a forecasting module using
request-rate and sequence-length features, a benchmark against reactive HPA / KEDA, and a cost-latency
analysis under bursty production traffic. Decided 2026-11-12 (the user gave full autonomy): stay in this
repo; benchmark in a simulator, because laptop replicas barely add capacity (Stage 4); run the same
controller on the real cluster to validate the machinery.

### What was built
- `sim/engine.py`: discrete-event simulator. A replica has `slots` running requests; with b running, each
  progresses 1/slowdown(b) as fast (one "virtual clock" per replica). Policies see metrics as of the last
  5 s scrape. Cost = every second a replica exists (starting, serving, draining).
- `policies.py`: static; Kubernetes' HPA re-implemented from its documented algorithm (15 s sync, 10%
  tolerance, double-or-+4 scale-up limit, scale-down stabilization window) with the KEDA and the CPU
  metric; our controller (predictive, EWMA-UCB, oracle): replicas = ceil(max(forecast peak, load now) /
  target per replica), up at once, down after a 60 s window, a decision every 5 s.
- `forecast.py`: target = the peak, over the next 60 s, of the ideal concurrency (requests that would be in
  the system if each were served at once). Features over 7 trailing windows (5 s to 15 min): arrival rate,
  in-system count and its recent maximum ("rate"); plus prompt-token rate, mean prompt length, mean output
  length of recently finished requests and the implied offered load ("rate_length"). Gradient-boosted
  trees with the quantile loss, one model per quantile, predicting the ratio (peak + 1) / (load now + 1).
- `controller.py` + `replay.py`: the same policy objects on the real cluster (`kubectl scale`), fed by
  request counters from the load generator (standing in for a gateway: llama.cpp exports no request
  counter). `pas replay` now runs any policy; cost of an autoscaled run = pod-seconds, including a tail
  after the traffic.
- `sim/bench.py`, `sim/report.py`: every policy family across its knob; cost at equal SLO attainment.

### Choices that matter for trusting the numbers
- **The trace is replayed unscaled.** First attempt: 5x the traffic by copying each request (to load a
  fleet of fast GPU-like replicas). Dropped: the copies arrive within seconds of the original, which makes
  bursts artificially predictable and would flatter the forecaster. Instead the simulated replica has the
  speed of our measured llama.cpp server (so the real trace needs 1 to ~60 of them), and the only assumed
  numbers are the 50 s startup and that replicas do not share hardware.
- **Held-out data.** Forecasters are fitted on trace days 0-39 and judged on days 47-60 (316,224 requests).
  The controller's scale-down window and target were checked on days 40-46 (validation), not on the test
  days; the defaults (60 s, target 3) were on the best curve there and were kept.
- **Every policy is swept across its knob** and families are compared as curves; costs are read off each
  family's frontier at 97 / 98 / 99% attainment by interpolation (no extrapolation).
- **The HPA baseline** follows Kubernetes' documented rules, each covered by a unit test with hand-computed
  cases (tests/test_policies.py). It has not been compared run-for-run with the real HPA's timeline
  measured in Stage 5; that comparison is still to do.

### Bugs found on the way (each would have changed results)
- The simulated HPA forgot scale-up recommendations when computing its scale-down window (found by a unit
  test); fixed before the final runs.
- CPU utilization was averaged over replicas that were still starting during part of the window (biased
  the CPU HPA low); fixed.
- The two forecaster variants were fitted on different random samples of idle moments; now the same.
- Autoscaled replays on the cluster counted cost only until the last request ended, which hides replicas
  an autoscaler holds afterwards (KEDA: 300 s); cost now includes a `tail_s` (360 s for every policy).
- scikit-learn's `predict` takes ~2.5 ms for one row; a fortnight has 240,000 decisions. `FastTrees` walks
  all trees at once with numpy (0.13 ms, identical output, tested).

### Forecast accuracy on the held-out days (docs/figures/sim/forecast_report.json; 167,312 moments with load)
Pinball loss in requests in the system (lower is better); coverage = share of moments with forecast >= true peak.

| quantile | "load stays as now" | rate features | rate + length features | coverage (rate + length) |
|---|---|---|---|---|
| 0.5 | 0.782 | 0.330 | 0.322 | 62% |
| 0.9 | 1.402 | 0.217 | 0.211 | 92% |
| 0.99 | 1.541 | 0.072 | 0.064 | 98.9% |

"Load stays as now" covers the true peak 13% of the time. Length features lower the loss by 3% (q 0.9) to
11% (q 0.99). Fitting stops early (scikit-learn's early stopping), e.g. 136 trees for one model.

### SIMULATED benchmark (docs/figures/sim/; results/20261112-045953_sim_benchmark, commit 00cb737, clean)
14 held-out days, 316,224 requests, fleet limit 64, SLO: TTFT <= 5x idle TTFT of the prompt, TPOT <= 100 ms.
Replica-hours needed for the same SLO attainment (the always-on minimum of 1 replica is 336 h):

| policy family | 97% | 98% | 99% | best point |
|---|---|---|---|---|
| static | 1739 | 2738 | 3622 | 99.46% at 4032 h |
| CPU HPA | 718 | 879 | 1157 | 99.46% at 1917 h |
| KEDA (300 s scale-down window) | 757 | 807 | 1102 | 99.42% at 1552 h |
| KEDA (60 s scale-down window) | 797 | 901 | not reached | 98.41% at 1139 h |
| EWMA-UCB | 732 | 840 | 1554 | 99.06% at 1679 h |
| predictive (rate) | 622 | 702 | 968 | 99.08% at 1061 h |
| predictive (rate + length) | 615 | 693 | 914 | 99.00% at 915 h |
| oracle | 461 | 463 | 465 | 100.00% at 670 h |

What it shows:
- Predictive vs KEDA (300 s): 19%, 14%, 17% fewer replica-hours at 97 / 98 / 99%. Against the best reactive
  family at each level (CPU HPA at 97%, KEDA at 98% and 99%): 14%, 14%, 17%.
- Every autoscaler needs 2.3-4x fewer replica-hours than a static fleet at the same attainment.
- The oracle needs ~465 h: bursts that start from nothing are not predictable from load metrics, and the
  gap that remains (693 vs 463 at 98%) is larger than the gap we closed (807 vs 693).
- KEDA with a 60 s window is worse than with 300 s: a short window alone does not explain our saving; the
  forecast is what makes a short window safe.
- EWMA-UCB (no training) is about as good as KEDA: smoothing plus a spread margin is not a forecast.
- Surge close-up (timeline.png): both KEDA and the predictive controller are surprised by the largest
  surge and order the 64-replica limit (a queue builds, and the in-system count includes it); the
  predictive controller is back near the needed ~20 within 4 minutes, KEDA holds 64 for 8.
- The predictive controller's best point is 99.0%: for stricter targets it needs a lower target per
  replica (not swept) or a better forecast.
- p99 TTFT is 9-30 s for every policy: long prompts are slow on this replica even when idle (2048 tokens:
  9.3 s), which is why the SLO is relative to the idle TTFT.

### SIMULATED: startup-time sensitivity (scripts/sim/startup_sensitivity.py; docs/figures/sim/startup_sensitivity.json)
Forecast horizon = startup + 10 s; forecasters refitted per startup time. Replica-hours at 97% / 98%:

| startup | KEDA | predictive | saving | oracle |
|---|---|---|---|---|
| 10 s | 544 / 544 | 492 / 492 | 9% / 9% | 431 |
| 50 s | 757 / 807 | 615 / 693 | 19% / 14% | 461 / 463 |
| 120 s | 1202 / 1275 | 862 / 1057 | 28% / 17% | 485 |

At 10 s the cheapest setting of both already exceeds 98%, so those cells are upper bounds. At 120 s neither
reaches 99% within the swept settings.

### Real cluster
Quick check (AC, closed loop of 3 requests per replica, 128 in / 128 out, 60 s, 2 runs each): with 2
threads per replica, 1 replica 35.2 / 35.7 tok/s and 4 replicas 73.6 / 74.0 tok/s (2.1x); with 1 thread,
20.6 / 19.3 and 57.3 / 48.2 tok/s (2.5-2.8x) but TPOT 100-150 ms. So real-cluster autoscaling runs use 2
threads per replica, and their numbers are "machinery only".

Calibration (not results): at 35% of the default window's rate with prompts up to 1024 tokens, and at 40%
with prompts up to 512 (on battery), four replicas were overloaded for the whole run (10-22% attainment),
so both policies sat at the maximum. The comparison uses 20% of the rate, prompts <= 512, outputs <= 256.
In the 35% calibration run (AC) the controller scaled the real Deployment from 1 to 4 pods within about a
minute of the first requests and all 106 requests completed.

**2026-11-13: a power check that lied.** `Win32_Battery.BatteryStatus` reported 2 ("on AC") while the
laptop was unplugged: the charge fell from 48% to 40% in the 30 minutes of the first comparison run. That
run (KEDA; 46% attainment, 68% of the reference throughput in its session check) was discarded and the
batch restarted. `results.power_source` now asks the battery driver (`root\wmi` `BatteryStatus.PowerOnline`),
which matched reality when checked (charging, 5 W charge rate).

### 2026-11-13: real cluster, KEDA vs predictive (results/20261113-02..03_replay_stage6; docs/figures/real/)
`scripts/stage6/compare_real.py`: AC (checked with the new power check), ABBA order, session check each,
default trace window at 20% rate (128 requests, 0.11 req/s mean, peak 0.5), prompts <= 512, outputs <= 256,
2 threads per replica, emulated 50 s startup, TPOT limit 150 ms, cost over makespan + 360 s tail.

| run | policy | ok | SLO attainment | TTFT p50 / p95 / p99 (s) | replica-seconds | mean replicas | machine |
|---|---|---|---|---|---|---|---|
| 1 | keda | 128/128 | 79.7% | 3.9 / 7.1 / 9.9 | 2523 | 1.64 | 76% |
| 2 | predictive | 128/128 | 79.7% | 3.8 / 6.7 / 11.1 | 2973 | 1.93 | 76% |
| 3 | predictive | 128/128 | 78.1% | 4.0 / 9.5 / 14.9 | 3146 | 2.04 | 74% |
| 4 | keda | 128/128 | 74.2% | 4.1 / 9.4 / 13.8 | 2768 | 1.80 | 72% |

- **No saving on the laptop: the predictive controller held 16% more replicas (1.99 vs 1.72) for an
  attainment difference (78.9% vs 77.0%) inside the spread of KEDA's own two runs (5.5 points).** The
  machine slowed 76% -> 72% over the session, which the ABBA order spreads over both policies.
- Misses are mostly TPOT (22, 23, 24, 30 requests) not TTFT (4, 3, 5, 8): contention between replicas
  sharing the CPU, which more replicas do not relieve (4 replicas = 2.1x one).
- The machinery behaves as designed: second replica ready 87 s after the first request (both predictive
  runs) vs 136 s (both KEDA runs); peak 4 pods (predictive) vs 2 and 3 (KEDA); at the end of the window
  KEDA holds its second pod ~3 minutes longer.
- This contradicts the simulated saving only in appearance: the simulator's replicas do not share
  hardware. It does show that the saving depends on extra replicas actually adding capacity, and that a
  forecaster fitted for one setup (full rate, 4-thread speed) should not be expected to transfer.
- The "machine" column is the session check against the 4-thread profile; 2-thread replicas are expected
  below 100%. Only its drift within the session matters here.
