# pas — elastic LLM serving testbed

Measurement infrastructure for a year-long project on elastic LLM serving.
Months 1–4 answer one question: **in real LLM serving under realistic traffic,
where do GPU-hours get wasted and where do SLO violations come from, by cause?**

Every number comes from a real model server (llama.cpp on a laptop CPU now,
vLLM on GPUs from Phase 2). There are no mock servers.

## Layout

```
configs/base.yaml        every tunable in one place (model, backend, hardware, trace, SLOs, policies, seeds)
src/pas/
  config.py              layered YAML config + strict validation (typos are errors)
  backends/              model-server backends behind one interface
    base.py              ModelServerBackend, ContainerSpec, canonical Metric names
    llamacpp.py          llama.cpp llama-server
  interfaces.py          pluggable control plane: AutoscalingPolicy, VictimSelector,
                         Router, RequestAction (drain / replay / migrate)
  client.py              one streaming request with client-side TTFT/TPOT timing
  metrics.py             Prometheus text-format parser
  deploy/                local Kubernetes (Stage 2), all YAML generated from the config
    manifests.py         kind cluster config, Deployment, Service, PodMonitor
    monitoring.py        kube-prometheus-stack Helm values, Grafana dashboard
    cluster.py           `pas cluster up|down|status|render`
  stats.py               percentiles and summaries (never report one run)
  results.py             results folders: config + environment snapshot (git, power, CPU, model hash)
  prompts.py             unique prompts of an exact token length
  loadgen.py             closed-loop and open-loop (Poisson) load generation
  profiling/             `pas profile startup|capacity`, session check, and the profile file (profiling/store.py)
  slo.py                 when a request is "too slow" (length-scaled TTFT, TPOT)
  trace.py               load a window of a recorded trace (BurstGPT)
  replay.py              `pas replay`: replay a trace window against fixed replicas
  analysis.py            `pas analyze`: compare finished replays (table, charts)
  util.py                PasError, run() for shell commands, wait_until() polling
  prom.py                Prometheus HTTP API client
  cli.py                 `pas` command
tests/                   unit tests (no Docker needed), incl. docs coverage check
scripts/stage2/          experiment scripts behind the Stage 2 findings
scripts/stage3/          the Stage 3 measurement batch
scripts/stage4/          the Stage 4 measurement batch
profiles/                measured startup and capacity profiles (committed, machine-readable)
docs/walkthrough/        line-by-line code walkthrough
data/                    models, traces (gitignored, on the WSL ext4 disk)
results/                 one timestamped folder per experiment, never overwritten (gitignored)
NOTES.md                 lab notebook: environment, what was run, what was learned
```

## Quickstart (Stage 1)

```bash
cd ~/predictive-autoscaling
uv sync                    # create .venv and install dependencies
uv run pytest -q           # unit tests
uv run pas config          # show the fully resolved config
uv run pas fetch-model     # download Qwen2.5-0.5B-Instruct Q4_K_M GGUF (~490 MB)
uv run pas serve           # start llama-server in Docker on :18080, report startup time
uv run pas smoke           # one request: TTFT, TPOT, and metrics before/after
curl -s localhost:18080/metrics
uv run pas stop
```

Override anything without editing files:

```bash
uv run pas serve --set backend.params.threads=2 --set hardware.cpus_per_replica=2
uv run pas smoke -c configs/my-override.yaml --max-tokens 256
```

## Stage 2: local Kubernetes

```bash
uv run pas cluster render        # read the generated YAML
uv run pas cluster up            # kind + Prometheus + Grafana + model server (first run takes a few minutes)
uv run pas cluster status
uv run pas smoke --target cluster                           # request through the Kubernetes Service
kubectl --context kind-pas -n llm scale deployment/llm-server --replicas=3
uv run pas cluster down          # delete everything
```

Grafana: http://localhost:3000/d/pas-llm-serving · Prometheus: http://localhost:9090

Scale-down behavior is set by `request_action.policy`: `drain` (default) waits in a preStop hook until
the replica is idle; `abort` is the Kubernetes default, which cuts off running requests. Reproduce the
difference with `scripts/stage2/scaledown_inflight.py` (see NOTES.md, Stage 2).

## Stage 3: startup and capacity profiling

```bash
uv run pas profile startup                      # 10 replica startups, each split into phases
uv run pas profile capacity --target cluster    # load sweep on one replica (~2 h)
uv run python scripts/stage3/measure_all.py     # both, as used for the Stage 3 results
```

Each run writes `results/<timestamp>_<kind>_<name>/` (config, environment snapshot, per-request data) and
updates the machine-readable profile `profiles/<hardware>/<model>.yaml`. Measurements refuse to run on
battery. `--set cluster.emulated_startup_delay_s=50` emulates a GPU-like slow startup (off by default).

## Stage 4: trace replay

```bash
uv run pas fetch-trace                          # BurstGPT trace, 52 MB
uv run pas trace stats                          # describe the configured window
uv run pas replay --target cluster --set autoscaler.params.replicas=3
uv run python scripts/stage4/replay_fixed.py    # replays at 1,2,3,4,4,3,2,1 replicas, each with a session check (~3 h)
uv run pas analyze results/*_replay_stage4      # table + charts comparing the replays
```

Every request is judged against the SLO (`slo:` in the config; by default the TTFT limit scales with prompt
length) and logged with the pod that served it.

## Documentation

**New here? Read [docs/ONBOARDING.md](docs/ONBOARDING.md) first** (one page: mental model, map, rules,
recipes for common changes). Then [docs/GUIDE.md](docs/GUIDE.md): what the project is for, the plan and
progress, the architecture, how to run everything, and what has been learned.

`docs/walkthrough/` explains every line of code, file by file, starting at
[docs/walkthrough/00-index.md](docs/walkthrough/00-index.md). A test keeps it
in sync with the code.

## Design rules

1. **Backends are swappable.** Code outside `backends/` only uses canonical
   metric names and `ContainerSpec`. Moving to vLLM means writing one new module.
2. **Policies are pure functions of an `Observation`.** The real cluster and
   the simulator both build Observations, so the same policy code runs in both.
3. **Scale-down is decomposed into three choices:** how many replicas
   (`AutoscalingPolicy`), which ones (`VictimSelector`), and what happens to
   their in-flight requests (`RequestAction`). Only `drain` exists now. The
   later architectural change plugs into the last two.
4. **Reproducible.** The resolved config, image tag, model checksum and seed
   are saved with every result.
