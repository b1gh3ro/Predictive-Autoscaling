# Project guide: elastic LLM serving testbed

This is the one document to read first. It explains what the project is for,
how far it has got, how the system is put together, how to run everything,
what has been learned so far, and how to extend it. Details live elsewhere and
are linked:

- `NOTES.md`: the lab notebook, with every measurement, its date and conditions.
- `docs/walkthrough/`: every line of code explained (start at `00-index.md`).
- `README.md`: short quickstart.
- `CLAUDE.md`: working rules for the AI assistant on this repo (also good rules for people).

---

## 1. What the project is for

**Long-term goal (one year):** serve LLMs on fewer GPU-hours than today's
autoscalers, while still meeting latency targets (TTFT and TPOT SLOs) under
bursty, real-world traffic, through an *architectural* change to the serving
system (months 5+).

**The question for months 1–4:** in real LLM serving under realistic traffic,
*where exactly* do GPU-hours get wasted and where do SLO violations come from,
broken down by cause, and which cause is the biggest recoverable opportunity?

The candidate causes, to be measured:

| Cause | What it means |
|---|---|
| Scale-up lateness | new replicas take tens of seconds to minutes to start, so requests queue meanwhile |
| Over-provisioning margin | GPUs kept as a safety buffer |
| Scale-down lag | replicas held after demand drops, because of stabilization windows, or because long-running requests "pin" them |
| Placement imbalance | some replicas queue while others sit idle |
| KV-cache pressure | memory pressure causes preemption and recomputation |

Candidate fixes for later, for which the code already has hooks: migration-based
scale-in, choosing *which* replica to remove by remaining work, faster scale-up
for large models, and prefix/KV-cache-aware scaling.

Background papers and systems: Liu & Hu 2026 (EWMA + lookahead + UCB margin
autoscaler; its remaining gap is a scale-down problem), ServerlessLLM /
BlitzScale / λScale (fast cold start), Llumnix (live request migration).

## 2. The plan and where we are

| Phase | Month | Content | Status |
|---|---|---|---|
| 1 | 1 | Real-LLM testbed on the laptop (llama.cpp, kind, Prometheus/Grafana, replayer, autoscalers) | **in progress** |
| 2 | 2 | Same on real GPUs with vLLM; cold-start and capacity profiling | not started |
| 3 | 3 | Workloads (BurstGPT, Azure, ServeGen…), baselines, calibrated simulator | not started |
| 4 | 4 | The waste decomposition study (the main deliverable) | not started |

Phase 1 stages:

| Stage | Content | Status |
|---|---|---|
| 1 | Repo skeleton, config, llama-server in Docker, one request, metrics | **done** |
| 2 | kind + Deployment + Service + Prometheus + Grafana | **done** (plus the drain/abort finding) |
| 3 | Cold-start breakdown and per-replica capacity (load sweep) | **done** (decided: length-scaled SLOs; experiments with and without emulated 50 s startup) |
| 4 | Trace replayer at fixed replica count | **code done**; measurement pending (needs AC power) |
| 5 | KEDA/HPA baselines + one-command experiment runner | |
| 6 | EWMA-UCB predictive controller | |
| 7 | First comparison: violations, TTFT percentiles, replica-seconds, plots | |

Working style: one stage at a time; each stage ends with what was built, how
to run it, what to check, and what to understand, and waits for confirmation.

## 3. The machine

A laptop: Windows 11 + WSL2 (Ubuntu 24.04), Intel i9-13900H (6 performance
cores + 8 efficiency cores = 20 threads), 16 GB RAM of which WSL gets 12 GB
(set in `C:\Users\saadm\.wslconfig`), no GPU. The repo lives on the WSL disk
(`~/predictive-autoscaling`), not on `D:`, because `/mnt/d` is a slow network
filesystem that would distort model-load times. Full details: `NOTES.md` →
Environment.

**Always run measurements plugged in** (Windows power mode "Best
performance"). On battery the CPU is throttled: TTFT was 3× and TPOT 1.5×
worse in our tests.

## 4. How the system fits together

    you ──► uv run pas <command>
              │
              ▼
           cli.py ── load_config ──► configs/base.yaml (+ -c files, --set a.b=c)
              │                       validated by config.py and the backend's Params schema
              │
              ├─ pas serve / stop   ─► docker run  (one local replica, from ContainerSpec)
              ├─ pas smoke          ─► client.py ─HTTP─► model server  (timed request + metrics check)
              └─ pas cluster up     ─► deploy/cluster.py
                                         ├─ kind: Kubernetes inside one Docker container
                                         ├─ Helm: Prometheus, kube-state-metrics, Grafana + our dashboard
                                         └─ kubectl apply: Deployment (N replicas), Service, PodMonitor
                                                │
                     Prometheus scrapes each replica's /metrics every 5 s; prom.py reads it back

**The components, in plain words:**

| Piece | What it is | Why we use it |
|---|---|---|
| Qwen2.5-0.5B-Instruct (Q4_K_M GGUF, 491 MB) | a small real LLM | runs on a CPU; real computation, not a mock |
| llama.cpp `llama-server` (image `server-b11382`, pinned) | the model server | CPU inference with continuous batching and Prometheus metrics |
| Docker | runs programs in sealed containers | Kubernetes runs containers; same setup everywhere |
| kind | a whole Kubernetes cluster inside a Docker container | real Kubernetes on a laptop |
| Deployment / Service | "keep N replicas running" / "one address that spreads load over them" | changing N *is* autoscaling |
| Prometheus | time-series database that scrapes `/metrics` | the data every autoscaler and every analysis uses |
| kube-state-metrics | turns Kubernetes state into metrics | replica counts, pod phases, readiness, i.e. cost accounting |
| Grafana | dashboards | watch it all live |
| uv | Python environment and dependency manager | exact, reproducible package versions (`uv.lock`) |

**Code map (`src/pas/`):**

| File | Role |
|---|---|
| `config.py` | the one config system: YAML layers + strict validation |
| `util.py` | `PasError` (clean user errors), `run()` (shell commands), `wait_until()` (polling) |
| `backends/base.py` | the backend interface: launch spec, request format, stream parsing, canonical metric names, drain hook |
| `backends/llamacpp.py` | the llama.cpp backend |
| `client.py` | one streaming request with client-side TTFT/TPOT timing |
| `metrics.py` | parse one server's `/metrics` page |
| `prom.py` | query Prometheus |
| `interfaces.py` | plug-in points for autoscaling, victim selection, routing, request actions |
| `stats.py` | percentiles and summaries (never report one run) |
| `results.py` | results folders: config + environment snapshot (git, power source, CPU, model hash) |
| `prompts.py` | unique prompts of an exact token length (via the server's tokenizer) |
| `loadgen.py` | closed-loop and open-loop (Poisson) load generation; the Stage 4 replayer will reuse it |
| `profiling/` | `pas profile startup` / `capacity`, the session check, and the profile file (`store.py`) |
| `slo.py` | when a request is "too slow": length-scaled TTFT limits, TPOT limit |
| `trace.py` | load a window of a recorded trace (BurstGPT): filters, clamping, compression, rate scaling |
| `replay.py` | `pas replay`: replay a trace window against a fixed replica count |
| `analysis.py` | `pas analyze`: compare finished replays (recomputed from per-request records; table + charts) |
| `deploy/manifests.py` | generate the kind config and Kubernetes objects |
| `deploy/monitoring.py` | Helm values and the Grafana dashboard |
| `deploy/cluster.py` | `pas cluster up/down/status/render` |
| `cli.py` | the `pas` command |

**Design rules that keep it maintainable:**

1. **One source of truth per fact (DRY).** Default values only in
   `configs/base.yaml`. Server-specific metric names only in
   `backend.metric_map`. Launch settings only in `container_spec()`.
   Everything else derives from these.
2. **Backends are swappable.** Code outside `backends/` never mentions
   llama.cpp. Moving to vLLM = one new module (see §8).
3. **Policies are pure functions of an `Observation`.** The same autoscaler
   code will drive both the real cluster and the simulator.
4. **Scale-down is three separate choices:** how many replicas, which ones,
   and what happens to their in-flight requests (drain / abort now; replay /
   migrate later). The month-5+ change plugs into the last two.
5. **Fail loudly.** Unknown config keys, typos in backend or drain settings,
   impossible replica bounds, a drain hook that can't read metrics: all are
   errors, never silent defaults.
6. **Reproducible.** Images and models are pinned; the resolved config is
   saved with every result (from Stage 5).

## 5. Running it

One-time setup (already done on this laptop):

    cd ~/predictive-autoscaling
    uv sync                      # Python environment
    uv run pas fetch-model       # model weights into data/models/

Single replica, no Kubernetes:

    uv run pas serve             # starts llama-server in Docker on localhost:18080
    uv run pas smoke             # one request: response, TTFT, TPOT, metric cross-check
    uv run pas stop

Local Kubernetes:

    uv run pas cluster up        # ~6 min the first time, seconds afterwards
    uv run pas cluster status
    uv run pas smoke --target cluster
    kubectl --context kind-pas -n llm scale deployment/llm-server --replicas=3
    uv run python scripts/stage2/load_spread.py 12        # how requests spread over pods
    uv run python scripts/stage2/scaledown_inflight.py    # what scale-down does to running requests
    uv run pas cluster down      # delete everything

Measurements (Stage 3; laptop plugged in, Windows power mode "Best performance"):

    uv run pas profile startup                      # replica startup, phase by phase, 10 runs
    uv run pas profile capacity --target cluster    # one replica under increasing load (~2 h)
    uv run python scripts/stage3/measure_all.py     # both, as used for the Stage 3 results

Raw data goes to `results/<timestamp>_<kind>_<name>/`; summaries to
`profiles/laptop-cpu/qwen2.5-0.5b-instruct.yaml`, which later stages read.

Trace replay (Stage 4):

    uv run pas fetch-trace                          # BurstGPT, 52 MB
    uv run pas trace stats                          # rate, burstiness, lengths of the configured window
    uv run pas replay --target cluster --set autoscaler.params.replicas=3
    uv run python scripts/stage4/replay_fixed.py    # replays at 1,2,3,4,4,3,2,1 replicas, each with a session check (~3 h)
    uv run pas analyze results/*_replay_stage4      # runs table, per-replica summary, charts

Each replay judges every request against the SLO (§6, item 11) and records which pod served it.

Web pages (from the Windows browser): Grafana http://localhost:3000/d/pas-llm-serving
(no login), Prometheus http://localhost:9090.

Change any setting without editing files: `--set backend.params.threads=2`,
`--set request_action.policy=abort`, or `-c my-override.yaml`.
`uv run pas cluster render` prints every generated Kubernetes object.

Tests: `uv run pytest -q` (unit tests need no Docker; includes the docs
coverage check). After changing code: `uv run python scripts/docs_sync.py`,
then update the walkthrough chunks it lists.

## 6. What we have learned so far

All numbers are on this laptop. See `NOTES.md` for conditions and dates.

1. **Kubernetes' default scale-down kills in-flight requests.** When a pod is
   removed, llama.cpp stops generating on SIGTERM and hangs until SIGKILL 30 s
   later: 4 of 6 running requests were lost after a 30 s freeze. With our
   `drain` preStop hook, 6/6 completed. Every baseline must state which mode it
   uses.
2. **Draining replicas still cost, and Kubernetes hides it.** While pods
   drained, the Deployment reported 1 replica while 3 held CPUs. The dashboard
   counts *scheduled pods* instead. These are the "pinned replica-seconds"
   central to the research question.
3. **CPU batching is not GPU batching.** 4 concurrent requests give 1.8× the
   throughput of one for short prompts, 1.4× for 512-token prompts, and 1.1× for
   1024-token prompts. A long prompt's processing (prefill, ~200 tokens/s here)
   stalls everyone else's generation. On a GPU, decode batching is nearly free.
   Laptop capacity numbers don't transfer to GPUs.
4. **Service load-balancing is uneven.** 12 requests over 3 pods split 3/3/6;
   one pod queued (TTFT up to 4.6 s) while others had free slots. Placement
   imbalance is visible even at 3 pods.
5. **A new replica serves after ~2.3 s on the laptop (p10–p90 2.2–2.6 s, 18
   runs)** against ~50 s+ on GPUs: container start 0.6 s, model load 0.8 s, and
   ~0.6 s waiting for the 1 s readiness probe. Scale-up lateness barely exists
   here unless a GPU-like startup delay is emulated (decision pending).
6. **Latency breaks before capacity runs out.** For short prompts, p95 TTFT
   meets a 2 s target up to ~75% of a replica's maximum throughput, then
   doubles by 90%. Bursty arrivals make queues long before a replica is "full",
   which limits how hot an autoscaler can run replicas.
7. **This laptop varies ~30% between sessions but only 2–5% within one.**
   Compare policies only within one session, interleaved, with a reference
   measurement first.
8. **WSL quirks matter for measurement:** the wall clock jumps by ~0.5 s now and
   then (runs with a jump are detected and excluded), the performance/efficiency
   core split is hidden (no pinning possible), and a "cold" disk read can't be
   produced (Windows caches the virtual disk).
9. **Measurement plumbing has delays:** a new PodMonitor takes about 3 min to
   start collecting; Prometheus data is up to one scrape interval (5 s) old;
   Kubernetes timestamps have 1 s resolution. Each one has caused or could
   cause a wrong number, and each is now handled or noted.
10. **Battery throttling** changes results by 1.5–3×. Always plug in
    (measurements now refuse to run on battery).
11. **SLOs scale with prompt length** (decided 2026-10-09): a request is too
    slow if its TTFT exceeds 5× the TTFT of the same prompt length on an idle
    replica (fitted: 0.19 s + 4.6 ms per prompt token), or its TPOT exceeds
    100 ms. Under this rule, long prompts fail on TPOT: one request's prefill
    stalls everyone else's token generation.
12. **Real traffic is extremely bursty.** BurstGPT's arrivals vary 13× more
    than random (Poisson) arrivals, and no 20-minute window has the whole
    trace's mix of request lengths, so every result must name its window.

## 7. Limits of the laptop testbed (be honest about these)

- CPU-only: different batching economics, and no real KV-cache pressure or
  preemption metrics (llama.cpp exposes neither).
- P-cores vs E-cores make replicas unequal, and WSL hides which is which, so
  replicas can't be pinned. Noise is handled with repeats and drift checks.
- Startup is about 2.3 s, not 50 s+ (an emulated delay can be switched on).
- Prompts are slow: ~200 prompt tokens/s per replica, so 512+ token prompts
  can't meet a 2 s TTFT even unloaded. Laptop SLOs must be set for the hardware.
- At most about 4 replicas (4 CPUs each).
- ~30% performance variation between sessions.

The laptop is for building and validating the machinery, and for *relative*
comparisons under clearly stated conditions. Absolute claims about GPU waste
need Phase 2 (real GPUs) and the calibrated simulator (Phase 3).

## 8. Extending it

**Add a backend (Phase 2: vLLM).** Create `src/pas/backends/vllm.py` with a
`Params` schema, `metric_map` (e.g. `Metric.WAITING: "vllm:num_requests_waiting"`),
`max_concurrency`, and `container_spec()`; register it in
`backends/__init__.py`. The dashboard, drain hook, smoke test and scripts then
work unchanged. Check whether vLLM drains on SIGTERM by itself; don't assume.

**Add an autoscaling policy (Stages 5–6).** Implement `AutoscalingPolicy` from
`interfaces.py` as a pure function of `Observation`, with its own `Params`
schema (as `DrainParams` does) so typos fail.

**Add a request action (months 5+).** `replay` and `migrate` plug into
`deploy/manifests.py::_scale_down_behavior` and the `RequestAction` interface.

**Change code:** keep the DRY rules, add tests, run `uv run pytest -q`, run
`scripts/docs_sync.py`, update the walkthrough, and log anything learned in
`NOTES.md`.

## 9. Where everything is

    configs/base.yaml        all settings and their defaults
    src/pas/                 the code (see §4)
    tests/                   unit tests + docs coverage check
    scripts/stage2/          experiments behind the Stage 2 findings
    scripts/stage3/          the Stage 3 measurement batch
    scripts/stage4/          the Stage 4 measurement batch (replays at 1-4 replicas)
    scripts/docs_sync.py     keeps walkthrough line numbers in sync
    profiles/                measured startup and capacity profiles (committed, machine-readable)
    docs/GUIDE.md            this document
    docs/walkthrough/        line-by-line explanations
    docs/design/             proposals: Stage 5 autoscalers + experiment runner; Phase 2 GPU checklist
    NOTES.md                 lab notebook
    data/                    model, logs, later traces (not in git)
    results/                 raw measurement data, one folder per run (not in git)
