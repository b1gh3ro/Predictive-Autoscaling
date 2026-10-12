# Code walkthrough: start here

For the project overview (goals, plan, findings), read `docs/GUIDE.md` first.
This folder explains **every line of code** in the repository: what each line
does, why it is there, and the concepts you need to read it. It is meant to be
read next to the code, one file at a time.

Line numbers in the headings refer to the code as committed together with this
walkthrough. If you change a file, `tests/test_docs_walkthrough.py` fails until
the matching section here is updated (see "Keeping this in sync" at the bottom).

## Reading order

| # | Page | Files | Read it to understand |
|---|---|---|---|
| 1 | [01-config-and-helpers.md](01-config-and-helpers.md) | `configs/base.yaml`, `pyproject.toml`, `src/pas/config.py`, `src/pas/util.py` | Where every setting comes from, how the project is packaged, the shared helpers |
| 2 | [02-backends-client-metrics.md](02-backends-client-metrics.md) | `src/pas/backends/*`, `client.py`, `metrics.py`, `prom.py`, `interfaces.py` | How we launch and talk to a model server, how latency is measured, how metrics are read, the plug-in points for autoscaling policies |
| 3 | [03-cli-and-cluster.md](03-cli-and-cluster.md) | `src/pas/cli.py`, `src/pas/deploy/cluster.py` | What each `pas` command does, step by step, including building the Kubernetes cluster |
| 4 | [04-manifests-and-monitoring.md](04-manifests-and-monitoring.md) | `src/pas/deploy/manifests.py`, `src/pas/deploy/monitoring.py` | The Kubernetes objects we generate, the drain hook, Prometheus/Grafana setup, every dashboard query |
| 5 | [05-tests-and-scripts.md](05-tests-and-scripts.md) | `tests/*.py`, `scripts/stage2/*.py`, `scripts/docs_sync.py` | What each test proves and which bug it would catch; the two experiment scripts behind the Stage 2 findings; the docs sync tool |
| 6 | [06-measurement-foundations.md](06-measurement-foundations.md) | `src/pas/stats.py`, `results.py`, `prompts.py`, `loadgen.py`, `profiling/store.py` | How measurements are summarized, saved and made reproducible; exact-length prompts; closed- and open-loop load; the profile file |
| 7 | [07-profilers.md](07-profilers.md) | `src/pas/profiling/startup.py`, `profiling/capacity.py`, `scripts/stage3/measure_all.py`, `tests/test_stage3.py` | The Stage 3 measurements: cold-start phase breakdown and per-replica capacity; re-judging a profile under a new SLO; the session check |
| 8 | [08-trace-replay.md](08-trace-replay.md) | `src/pas/slo.py`, `trace.py`, `replay.py`, `scripts/stage4/replay_fixed.py`, `tests/test_stage4.py` | SLOs, traces and replaying recorded traffic |
| 9 | [09-analysis.md](09-analysis.md) | `src/pas/analysis.py` | Comparing finished replays: recomputing from per-request records, failures in the TTFT tail, machine-adjusted SLO attainment, spread between runs, the three charts and the accessible table |

If you only have 20 minutes: read the "What this file is for" and "Design
notes" parts of each section, and skip the line-by-line bullets.

## The big picture

The project has one job so far: **run real LLM model servers, change how many
there are, and measure everything that happens.** The pieces, from the user
down to the hardware:

    you
     │  uv run pas <command>
     ▼
    cli.py ── loads ──► config.py ◄── configs/base.yaml (+ -c files, --set overrides)
     │                     │
     │                     └── validates backend.params via ──► backends/  (llama.cpp now, vLLM in Phase 2)
     │
     ├─ serve / stop ──► docker run <ContainerSpec>           (one local replica)
     ├─ smoke ─────────► client.py ──HTTP──► model server      (one timed request + metrics check)
     ├─ profile ───────► profiling/  (startup phases, capacity sweeps) ─► results/ + profiles/
     ├─ trace / replay ► trace.py (BurstGPT window) ─► replay.py ─► loadgen.py ─► model server(s)
     ├─ analyze ───────► analysis.py (finished replay folders ─► table + charts in results/)
     └─ cluster up ────► deploy/cluster.py
                            ├─ kind: a Kubernetes node inside a Docker container
                            ├─ deploy/monitoring.py ─► Helm: Prometheus, kube-state-metrics, Grafana (+ dashboard)
                            └─ deploy/manifests.py ──► Deployment (N replicas), Service, PodMonitor
                                                         │
                         Prometheus scrapes every replica's /metrics every 5 s
                                                         │
                         prom.py reads it back ◄─────────┘   (scripts, cluster.wait_for_scrape_targets)

**One source of truth per fact (DRY).**

| Fact | Lives in | Everything else gets it from there |
|---|---|---|
| Default values of every setting | `configs/base.yaml` | `config.py` declares only types and limits |
| How to launch a replica | `ModelServerBackend.container_spec()` | `pas serve` (docker) and the Kubernetes Deployment |
| Server-specific metric names | `backend.metric_map` | dashboard, drain hook, smoke test, scripts |
| Names and ports of cluster objects | constants in `deploy/manifests.py` and `deploy/monitoring.py` | cluster commands, scripts, tests |
| "Wait until X" | `util.wait_until` | `pas serve` health check, scrape-target wait |
| Downloading a file | `util.download` | `pas fetch-model`, `pas fetch-trace` |
| What "meets the SLO" means | `slo.SloModel` | capacity profile verdicts, replay results |
| Talking to Prometheus | `prom.Prometheus` | cluster status/wait, scripts |

## How one request flows (`pas smoke`)

1. `cli.main` parses arguments and calls `load_config` → a validated `Config`.
2. `cmd_smoke` → `get_backend(cfg)` → `LlamaCppBackend`.
3. It reads `/metrics` (before), then `client.stream_completion` sends
   `POST /v1/completions` with `stream: true`, `max_tokens` and `ignore_eos`.
4. The server streams Server-Sent Events: one `data: {...}` line per token.
   `backend.parse_sse_line` turns each one into a `StreamChunk`; the client
   records the arrival time of each token.
5. TTFT = time of the first token; TPOT = (last − first) / (tokens − 1).
6. It reads `/metrics` again (after) and checks that the server's token
   counter went up by exactly the number of tokens the client received.

## How a scale-down flows (Stage 2's key finding)

1. Something sets the Deployment's `replicas` lower (`kubectl scale`, later an autoscaler).
2. Kubernetes marks the chosen pods for deletion. The Service stops sending them new connections.
3. With `request_action: drain`, the pod's **preStop hook** (`backend.drain_script()`)
   polls `/metrics` until the server has no running and no queued requests.
4. Only then does Kubernetes send SIGTERM. If draining takes longer than
   `drain_timeout_s`, Kubernetes sends SIGKILL anyway.
5. Meanwhile the pod still holds its CPUs. The dashboard's "holding resources"
   line counts it, while Deployment status no longer does. That gap is the
   "pinned replica-seconds" the Phase 4 study measures.

## Glossary (terms used throughout)

- **Replica / pod**: one running copy of the model server. A pod is
  Kubernetes' unit; here one pod = one replica = one container.
- **Deployment**: a Kubernetes object that keeps N identical pods running.
- **Service**: a stable address that spreads connections over ready pods.
- **kind**: "Kubernetes in Docker", a whole Kubernetes cluster running as Docker containers on one machine.
- **Helm chart / values / release**: a package of Kubernetes YAML templates;
  the settings filled into them; one installed copy.
- **Prometheus / scrape / PromQL**: a time-series database that periodically
  reads ("scrapes") `/metrics` pages; PromQL is its query language.
- **Counter vs gauge**: a counter only goes up (total tokens); you look at its
  `rate()`. A gauge is a current value (queue depth).
- **TTFT / TPOT / E2E**: time to first token; time per output token; end-to-end latency.
- **Slots / max concurrency**: how many requests one replica processes
  together (its batch limit). Extra requests wait in a queue.
- **KV cache**: per-request memory of attention keys/values for every token so far.
- **Drain / abort**: on scale-down, wait for in-flight requests to finish /
  cut them off.
- **SSE (Server-Sent Events)**: a streaming HTTP response made of `data: ...` lines.
- **SLO (service-level objective)**: the latency target a request must meet
  (here: TTFT within 5 × its idle TTFT, TPOT within 100 ms).
- **Trace / replay**: a log of real requests (arrival time, prompt and output
  length); replaying it sends the same requests at the same relative times.

## Keeping this in sync

`tests/test_docs_walkthrough.py` reads every `## \`path\`` section in this
folder. Within a section, the fenced code blocks, read top to bottom and
ignoring blank lines, must reproduce that file's non-blank lines exactly and in
order. So:

- **Changed a file?** Run `uv run python scripts/docs_sync.py`. It fixes every
  `Lines A–B` heading automatically and lists each chunk whose code changed
  (`UPDATE BY HAND: ...`). Update those code blocks *and* their explanations,
  run it again until it lists nothing, then run
  `uv run pytest -q tests/test_docs_walkthrough.py`, which also checks that every
  heading's line numbers match its code.
- **Added a file?** Add a section for it on the page where it belongs (or a new
  numbered page), and add the page to the table above.
- Fenced code blocks (```) are only used for verbatim excerpts of the code, so
  the test can tell code apart from explanation.
