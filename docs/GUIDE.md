# Project guide

What the project is for, where it stands, what has been learned, and what the
laptop testbed can and can't tell us. Commands are in `README.md`; how the code
is organized and how to change it, in `docs/ONBOARDING.md`; every measurement
with its conditions, in `NOTES.md`.

## 1. Goal

**The course deliverable (project D12, 2026-11):** a predictive autoscaling
framework for containerized model services: a predictive controller, a
forecasting module using request-rate and sequence-length features, a
benchmark against reactive HPA / KEDA, and a cost-latency analysis under
bursty production traffic. All four exist; `docs/REPORT.md` is the one-page
account. The longer research goal below is what the testbed was started for
and what continues after it.

**One year:** serve LLMs on fewer GPU-hours than today's autoscalers while still
meeting latency targets (TTFT and TPOT SLOs) under bursty real traffic, through
an architectural change to the serving system (months 5+).

**Months 1–4:** under realistic traffic, *where exactly* are GPU-hours wasted and
where do SLO violations come from, by cause, and which cause is the biggest
recoverable opportunity? Candidate causes:

| Cause | What it means |
|---|---|
| Scale-up lateness | new replicas take tens of seconds to minutes to start; requests queue meanwhile |
| Over-provisioning margin | capacity kept as a safety buffer |
| Scale-down lag | replicas held after demand drops: stabilization windows, or long requests "pinning" them |
| Placement imbalance | some replicas queue while others idle |
| KV-cache pressure | memory pressure causes preemption and recomputation |
| Work for abandoned requests | the server spends compute on requests whose clients gave up (seen in Stage 4) |

Candidate fixes later, with hooks already in the code (`interfaces.py`):
migration-based scale-in, choosing *which* replica to remove by remaining work,
faster scale-up, KV-cache-aware scaling. Background: Liu & Hu 2026 (EWMA +
lookahead + UCB autoscaler), ServerlessLLM / BlitzScale / λScale (fast cold
start), Llumnix (live request migration).

## 2. Plan and status

| Phase | Content | Status |
|---|---|---|
| 1 | Laptop testbed: llama.cpp, kind, Prometheus/Grafana, replayer, autoscalers | **in progress** |
| 1b | Discrete-event simulator running the same policy code (pulled forward from Phase 3; decided 2026-10-12). Replica speed from our measured llama.cpp server, not from published GPU profiles (decided 2026-11-12: fewer assumptions); startup time assumed | **done** (calibration against GPUs: Phase 2) |
| 2 | Real GPUs with vLLM: validate the simulator (a short, targeted run; cold start and capacity) | not started (GPU access to be arranged) |
| 3 | More workloads (Azure, ServeGen…), published baselines | not started |
| 4 | The waste decomposition study (main deliverable) | not started |

| Stage | Content | Status |
|---|---|---|
| 1 | Config, llama-server in Docker, one timed request, metrics | done |
| 2 | kind cluster, Deployment, Service, Prometheus, Grafana | done (drain vs abort finding) |
| 3 | Startup breakdown; per-replica capacity | done (decided: length-scaled SLO; runs with and without emulated 50 s startup) |
| 4 | Trace replay at fixed replica counts | done (laptop replicas barely add capacity) |
| 5 | Autoscaler reaction times on the laptop (KEDA, CPU HPA): `pas profile reaction`. Reduced 2026-10-19 from a full replay comparison, which would mostly measure laptop CPU contention | **measured once; repeat pending** (clock drift and a start-phase artifact found; NOTES.md) |
| 6 | Predictive controller (quantile load forecaster; EWMA-UCB as a baseline), in the simulator and on the cluster | done (2026-11-13) |
| 7 | Comparison: cost at equal SLO attainment against CPU HPA, KEDA and an oracle | done, simulated (2026-11-13); real cluster: machinery only |

Working style: one stage at a time; each ends with a report (what was built,
how to run it, what to check, what to understand) and waits for confirmation.

## 3. What we have learned (laptop; conditions and numbers in `NOTES.md`)

1. **Kubernetes' default scale-down kills in-flight requests.** llama.cpp hangs
   on SIGTERM until SIGKILL 30 s later: 4 of 6 running requests lost. With our
   drain hook, 6/6 completed. Every baseline must state its mode.
2. **Draining replicas still cost, and Kubernetes hides it:** the Deployment
   reported 1 replica while 3 held CPUs. The dashboard therefore counts
   scheduled pods ("holding resources"), and autoscaler experiments (Stage 5)
   compute cost the same way; with fixed replica counts (Stage 4) cost is
   simply N × replay duration. These pinned replica-seconds are central.
3. **A laptop replica serves after ~2.3 s** (p10–p90 2.2–2.6 s, 18 runs) against
   ~50 s+ on GPUs; a GPU-like delay can be emulated (`cluster.emulated_startup_delay_s`).
4. **CPU batching is weak.** 4 concurrent requests give 1.1–1.8× one request's
   throughput, and a long prompt's prefill stalls every other request's decode,
   so long prompts fail on TPOT. GPU batching is far more efficient.
5. **Latency breaks before capacity runs out:** p95 TTFT doubles between ~75%
   and 90% of a replica's maximum throughput under random arrivals.
6. **Service load balancing is uneven** (it picks a pod per connection): 3/3/6
   requests over 3 pods in one test; up to 1.3× between pods in the replays.
7. **The laptop varies ~30% between sessions, 2–5% within one.** Compare
   policies within one session, interleaved (e.g. ABBA), with a session check.
8. **Real traffic is very bursty** (BurstGPT inter-arrival CV 13 over the whole
   trace, 3–5.4 in the 20-minute windows used). Its timestamps are whole seconds
   and must be spread within the second, or requests arrive in artificial sync.
9. **On the laptop, more replicas barely add capacity.** 4 replicas use 3.4×
   the CPU of one but generate only 1.26–1.34× the tokens (server-side
   counters, all run pairs), and each request gets slower as replicas are
   added. Likely cause, not separable from these data: they share memory
   bandwidth and the 6 performance cores. Measured under overload: the default
   trace window overloaded every replica count (5–11% SLO attainment; 41–57%
   of requests given up after 300 s without data). Beyond 2 replicas the
   differences are within run-to-run spread (2 runs per count).
10. **Some work goes to abandoned requests:** llama.cpp stops generating for a
    client that gave up, but 8–20% of the prompt processing was for requests
    that were later given up.
11. **Measurement plumbing has traps:** a new PodMonitor takes ~3 min to start
    scraping, Prometheus data is up to one scrape old, Kubernetes timestamps
    have 1 s resolution, the WSL wall clock jumps, and battery throttling
    changes results 1.5–3×. Each is handled in code and noted.
12. **The WSL Linux clock runs ~9% fast against Windows** (2026-10-19; Stage 4
    replays +1.2–2.3%). Every duration measured in Linux, and Kubernetes' own
    timers, run on it. Not fixed yet (NOTES.md, Stage 5).
13. **Kubernetes' reactive autoscalers (laptop, in the fast clock):** KEDA on
    requests in the system has a first extra replica serving ~6 s after a load
    step; the CPU HPA ~38 s, climbing one replica per 15 s sync and overshooting.
    Both keep extra replicas ~300 s after the load (the scale-down window).

14. **SIMULATED: forecasting saves 14–19% of the replica-hours KEDA needs at
    the same SLO attainment** (14 held-out days of BurstGPT; replica speed as
    measured, 50 s startup assumed). The saving grows with startup time (9% at
    10 s, 28% at 120 s). A perfect forecast would save about 40–58%: sudden
    bursts are not predictable from load metrics.
15. **SIMULATED: most of the saving is on the way down.** After a surge the
    predictive controller releases replicas within minutes; Kubernetes' HPA
    holds them for its 300 s window. Shortening that window without a forecast
    makes KEDA worse, not better.
16. **Sequence-length features add little on this trace** (1–6% fewer
    replica-hours); the request rate carries most of the signal.

17. **Measured on the laptop cluster: the controller works on real Kubernetes
    but does not save there.** Second replica ready 49 s earlier than under
    KEDA; 16% more replicas; SLO attainment equal within run-to-run spread.
    Laptop replicas share one CPU, so headroom has no payoff (finding 9).

## 4. What the laptop can and can't tell us

It can validate the machinery end to end (deployment, monitoring, replay, SLO
judging, cost accounting, scale-down behaviour, autoscaler control loops) and
give *relative* comparisons under stated conditions.

It can't show how much autoscaling saves. Replicas share one CPU and memory
system, so adding one adds little capacity (finding 9), unlike GPUs, where each
replica brings its own. Startup is 2.3 s, not 50 s+; there is no real KV-cache
pressure or preemption; at most 4 replicas fit; prompts are slow (~220 prompt
tokens/s per replica). Therefore:

- Laptop autoscaler experiments use trace windows sized for the laptop
  (`trace.rate_scale`), and their gains are labelled "machinery only".
- Claims about GPU waste come from the simulator, calibrated and validated
  against real GPU runs (Phase 2), and from targeted GPU measurements.

## 5. The machine

Windows 11 + WSL2 (Ubuntu 24.04), Intel i9-13900H (6 performance + 8
efficiency cores, 20 threads), 16 GB RAM (12 GB for WSL via `.wslconfig`), no
GPU. The repo lives on the WSL disk, not `/mnt/d` (a slow network filesystem
that would distort model-load times). **Measure plugged in**, Windows power
mode "Best performance"; measurements refuse to run on battery.

## 6. Design rules (why the code looks the way it does)

1. **One home per fact:** defaults in `configs/base.yaml`; policies and their
   settings in `plugins.py`; server specifics in the backend (`metric_map`,
   `container_spec()`); replica operations in `deploy/ops.py`. Full table in
   `docs/walkthrough/00-index.md`.
2. **Backends are swappable:** code outside `backends/` never mentions
   llama.cpp; vLLM is one new module.
3. **Policies decide from `Observation`s only,** so the same policy code
   drives the real cluster (`controller.py`) and the simulator (`sim/engine.py`).
   They may remember earlier observations, but read nothing else.
4. **Scale-down is three choices:** how many replicas, which ones, and what
   happens to their in-flight requests (drain / abort now; replay / migrate
   later). The month-5+ change plugs into the last two.
5. **Fail loudly:** strict schemas everywhere; missing data is "unknown", never zero.
6. **Reproducible:** pinned image and model; every results folder holds the
   resolved config, the code version and the machine state (and a session
   check, for runs that request one).
