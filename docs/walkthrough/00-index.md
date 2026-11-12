# Code walkthrough: start here

Every line of code in the repository, in order, with what it does and why.
Read it next to the code, one file at a time; nobody needs to read it all.
For the project itself (goals, plan, findings) read `docs/GUIDE.md`; to start
changing code, `docs/ONBOARDING.md`.

## Pages

| # | Page | Files |
|---|---|---|
| 1 | [01-config.md](01-config.md) | `configs/base.yaml`, `pyproject.toml`, `config.py`, `plugins.py`, `util.py`, `stats.py` |
| 2 | [02-backends-and-clients.md](02-backends-and-clients.md) | `backends/*`, `client.py`, `metrics.py`, `prom.py`, `interfaces.py` |
| 3 | [03-cli-and-cluster.md](03-cli-and-cluster.md) | `cli.py`, `deploy/cluster.py`, `deploy/ops.py`, `deploy/kube.py` |
| 4 | [04-manifests-and-monitoring.md](04-manifests-and-monitoring.md) | `deploy/manifests.py`, `deploy/monitoring.py`, `deploy/autoscalers.py` |
| 5 | [05-measurement.md](05-measurement.md) | `results.py`, `prompts.py`, `loadgen.py`, `profiling/store.py`, `profiling/session.py` |
| 6 | [06-profilers.md](06-profilers.md) | `profiling/startup.py`, `profiling/capacity.py`, `scripts/stage3/`, `profiling/reaction.py` |
| 7 | [07-replay-and-analysis.md](07-replay-and-analysis.md) | `slo.py`, `trace.py`, `replay.py`, `analysis.py`, `scripts/stage4/` (replays, server-side view) |
| 8 | [08-scripts.md](08-scripts.md) | `scripts/stage2/`, `scripts/docs_sync.py` |
| 9 | [09-tests-setup-and-cluster.md](09-tests-setup-and-cluster.md) | tests of config, backend, manifests, ops, autoscalers and the reaction profiler, CLI, the drain hook, this walkthrough |
| 10 | [10-tests-measurement.md](10-tests-measurement.md) | tests of load generation, results, profilers, SLO, trace, replay, analysis |
| 11 | [11-simulator-and-policies.md](11-simulator-and-policies.md) | `sim/engine.py`, `policies.py`, `controller.py` |
| 12 | [12-forecast-and-benchmark.md](12-forecast-and-benchmark.md) | `forecast.py`, `sim/bench.py`, `sim/report.py`, `scripts/sim/`, `scripts/stage6/` |
| 13 | [13-tests-simulation.md](13-tests-simulation.md) | tests of the simulator, policies, forecaster, benchmark report, controller |

(`src/pas/` is left out of paths in the table.)

## How the pieces fit

    uv run pas <command>
     │
    cli.py ── load_config ──► config.py ◄── configs/base.yaml (+ -c files, --set overrides)
     │                          └── checks backend params (backends/) and policy params (plugins.py)
     ├─ serve / stop / smoke ──► docker run ContainerSpec; client.py sends one timed request
     ├─ cluster up|status|down ► deploy/cluster.py: kind node, Helm monitoring (monitoring.py),
     │                           KEDA + metrics-server, model-server objects (manifests.py)
     ├─ profile startup|capacity|reaction ► profiling/ ──► results/<run>/ and profiles/<hw>/<model>.yaml
     │                           (reaction applies KEDA/HPA objects from autoscalers.py via ops.py)
     ├─ trace / replay ────────► trace.py ─► replay.py ─► loadgen.py ─► model servers
     │                           (replay runs under autoscaler.policy: a fixed count, Kubernetes'
     │                           HPA objects from autoscalers.py, or our controller.py thread)
     ├─ analyze ───────────────► analysis.py: finished replays ─► table and charts
     ├─ forecast train ────────► forecast.py: fit on trace days, score on held-out days
     │                           ─► data/forecasters/ (models) and results/<run>/report.json
     ├─ sim run|benchmark ─────► sim/bench.py ─► sim/engine.py: the trace against SIMULATED replicas
     │                           ─► results/<run>/ (summary or runs.jsonl, replica timelines)
     └─ report ────────────────► sim/report.py: a benchmark folder ─► equal-SLO cost table and charts

    Experiments drive the cluster through deploy/ops.py (prepare_replicas, measurement_session).
    Prometheus scrapes every replica's /metrics; prom.py reads it back.

    One set of policy objects, two environments that call them:

    policies.py (build_policy) ─┬─► sim/engine.py   simulated replicas, simulated time (pas sim)
                                └─► controller.py   real pods via kubectl scale (pas replay)
    The predictive policy gets its forecast from forecast.py in both.

## One home per fact

| Fact | Lives in | Used by |
|---|---|---|
| Default value of every setting | `configs/base.yaml` | `config.py` declares only types and limits |
| Which policies exist, and their settings | `plugins.py` (`POLICIES`) | config validation, manifests, replay |
| How to launch a replica | `backend.container_spec()` | `pas serve` (docker) and the Kubernetes Deployment |
| Server-specific metric names | `backend.metric_map` | dashboard, drain hook, smoke test, `ops.wait_idle` |
| Replica and cost queries (PromQL) | `monitoring.replica_queries` | dashboard, scripts |
| Getting replicas ready to measure | `ops.prepare_replicas` | profilers, replay, scripts |
| Kubernetes autoscaler objects (KEDA, CPU HPA) | `autoscalers.autoscaler_manifest`; applied/removed by `ops.apply_autoscaler` / `ops.remove_autoscalers` | reaction profiler, `cluster render`, `ops.restore_base_config` |
| Running a shell command / waiting | `util.run` / `util.wait_until` | everything |
| What "meets the SLO" means | `slo.SloModel.judge` (one request); `capacity._meets_slo` (one load step, by its p95) | replay and analysis; capacity verdicts |
| One step's throughput and latency | `loadgen.step_summary` | profilers, session check, replay |
| The autoscaling policies' logic | `policies.py` (`build_policy`) | the simulator (`sim/engine.py`) and the cluster controller (`controller.py`) |
| The forecaster's feature formulas | `forecast._columns` | training (`forecast.features`) and the running controller (`Forecaster.observe_and_predict`) |
| The simulated replica's speed | `sim.replica` in `configs/base.yaml` (formulas: `config.ReplicaModelCfg`) | the simulator, the forecaster's training data and features |
| The benchmark's families, grids and chart roles | `sim.benchmark` in `configs/base.yaml` (each family's `role` is saved in every row of `runs.jsonl`) | `pas sim benchmark`; `pas report` (reads the roles from the rows; role colors: `sim/report.COLORS`) |

## Concepts (explained once here; pages link back)

**Serving.**
- **Replica / pod:** one running copy of the model server. Here one pod = one replica = one container.
- **Slots / max concurrency:** how many requests one replica processes together (its batch). Extra requests wait in a queue.
- **Prefill / decode:** processing the prompt (one burst, cost grows with prompt length) / generating output tokens one at a time.
- **KV cache:** per-request memory holding attention state for every token so far. Its size limits how many tokens can be in flight on a replica.
- **TTFT / TPOT / E2E:** time to first token (queueing + prefill); time per output token after the first; end-to-end latency.
- **SLO:** the latency a request must meet. Here, TTFT ≤ 5 × the idle TTFT for its prompt length, and TPOT ≤ 100 ms (`slo.py`).
- **Goodput:** requests per second that met the SLO. Throughput counts every finished request; goodput only the good ones.

**Kubernetes.**
- **kind:** a whole Kubernetes cluster running as Docker containers on one machine.
- **Deployment / ReplicaSet:** keeps N identical pods running; changing N is what every autoscaler does.
- **Service:** one stable address that spreads *connections* over ready pods (kube-proxy picks a pod per connection, so load tests open a new connection per request).
- **Ready / readiness probe:** Kubernetes sends traffic to a pod only after its health check passes.
- **preStop hook / grace period:** a command run before a pod is stopped; Kubernetes kills the pod anyway after the grace period.
- **Drain / abort:** on scale-down, let in-flight requests finish (drain) or cut them off (abort).
- **HPA (Horizontal Pod Autoscaler):** Kubernetes' built-in controller that sets a Deployment's replica count from a metric, every 15 s: `desired = ceil(current × value / target)`, ignoring changes within 10%. Its **stabilization window** makes it act on the highest (scale-down) recommendation of the last N seconds, so replicas stay at least N seconds after the load is gone.
- **KEDA:** an add-on that feeds the HPA a metric from outside Kubernetes, here a Prometheus query. A **ScaledObject** is KEDA's object saying "scale this Deployment on this query"; KEDA creates the HPA for it. **metrics-server** supplies container CPU to a plain CPU-based HPA.
- **Helm chart / values / release:** a package of Kubernetes YAML templates / the settings filled into them / one installed copy.

**Monitoring.**
- **Prometheus / scrape / PromQL:** a time-series database that reads (scrapes) `/metrics` pages on a schedule; PromQL is its query language.
- **Counter vs gauge:** a counter only goes up (tokens generated so far); look at its `rate()`. A gauge is a current value (queue depth).
- **PodMonitor:** tells Prometheus which pods to scrape. **kube-state-metrics:** turns Kubernetes object state (desired replicas, pod phases) into metrics.
- **Holding resources:** pods that are scheduled, so they reserve CPUs, whether starting, serving or draining. Its area over time is replica-seconds, our cost measure.

**Measurement.**
- **Closed loop:** N clients, each sending its next request when the previous one finishes; load adapts to the server.
- **Open loop:** requests are sent at fixed times regardless of how the server keeps up, as real users do. Overload shows up as growing queues.
- **Poisson arrivals:** random arrival times with a given average rate; **common random numbers:** the same random schedule, rescaled, at every rate, so rates differ only in speed.
- **Percentiles (p50, p95, p99):** the value below which 50/95/99% of measurements fall. SLOs are written against the tail (p95), not the mean.
- **Session check:** re-measuring the profile's reference point at the start of an experiment; this laptop's speed varies ~30% between sessions.
- **Wall clock vs monotonic clock:** wall time lines up with logs and Prometheus but can jump (WSL re-syncs it); monotonic time never jumps, so durations use it (`util.Stamp`).
- **Trace / replay / window:** a log of real requests (arrival time, prompt and output length); replaying sends the same requests at the same relative times; a window is the slice of the trace we replay.

## Keeping this in sync

`tests/test_docs_walkthrough.py` checks that each file's `## \`path\`` section
reproduces the file's non-blank lines, in order, in its code blocks. After
changing code:

1. `uv run python scripts/docs_sync.py` renumbers `### Lines A–B` headings and
   lists each chunk whose code changed (`UPDATE BY HAND: ...`).
2. Update those code blocks and their explanations; repeat until it lists nothing.
3. `uv run pytest -q tests/test_docs_walkthrough.py`.

A new file gets a section on the page where it belongs (and a row above).
Fenced code blocks are only for verbatim code, so the test can tell code from prose.
