# Onboarding: the one page to read first

You're taking over a research testbed that runs real LLM servers on Kubernetes,
changes how many there are, and measures cost (replica-seconds) and latency
(TTFT/TPOT against an SLO). The goal of the research: find where GPU-hours are
wasted when LLM serving is autoscaled. ~3,700 lines of Python; everything else
is docs and tests.

Read this page, run the commands at the bottom, then pick a recipe. Go deeper
only when you need to: `docs/GUIDE.md` (the why and the findings), `NOTES.md`
(every measurement, in time order), `docs/walkthrough/` (every line explained).

## The mental model: three paths

    REQUEST PATH (what a user sees)
      trace.py --> replay.py --> loadgen.py --> client.py --HTTP--> Service --> llama.cpp pod(s)
      (when)        (orchestrate)  (open/closed loop)  (one timed stream)    (kube-proxy picks a pod)

    CONTROL PATH (what decides how many pods)
      config `autoscaler:` --> replay.replicas_for (only "static" so far) --> deploy/cluster.scale
      Stage 5+: AutoscalingPolicy / VictimSelector / RequestAction in interfaces.py

    MEASUREMENT PATH (what we record)
      per-request records --> results/<timestamp>_<kind>_<name>/requests.jsonl  (truth)
      pods' /metrics --> Prometheus (5 s scrape) --> prom.py, Grafana          (cluster state)
      profiling/* --> profiles/<hardware>/<model>.yaml                         (capacity, startup)
      analysis.py: results folders --> tables + charts

Everything is driven by **one config**: `configs/base.yaml`, overridden with
`-c file.yaml` or `--set a.b=c`, validated strictly by `config.py` (a typo is
an error). The resolved config is saved with every result.

## Repository map

| Where | What |
|---|---|
| `configs/base.yaml` | every setting and its default (the only place defaults live) |
| `src/pas/config.py` | config schema (types and limits only), `load_config`, `server_url` |
| `src/pas/cli.py` | the `pas` command: one `cmd_*` function per subcommand |
| `src/pas/backends/` | model-server adapters. `base.py` = the interface; `llamacpp.py` = the only one so far |
| `src/pas/client.py` | send one streaming request, time it (TTFT, TPOT, E2E) |
| `src/pas/loadgen.py` | many requests: closed loop (N clients) and open loop (scheduled arrivals) |
| `src/pas/trace.py` | load a window of a recorded trace (BurstGPT) |
| `src/pas/slo.py` | when a request is "too slow" |
| `src/pas/replay.py` | `pas replay`: deploy, settle, replay a trace window, judge, summarize |
| `src/pas/analysis.py` | `pas analyze`: compare finished replays |
| `src/pas/profiling/` | `pas profile startup|capacity`, session check, profile file |
| `src/pas/deploy/` | kind cluster, Kubernetes objects, Prometheus/Grafana, cluster commands |
| `src/pas/results.py` | results folders + environment snapshot (git, power, CPU, model hash) |
| `src/pas/{stats,prompts,prom,metrics,util}.py` | percentiles; exact-length prompts; Prometheus API; /metrics parser; shell/polling/errors |
| `src/pas/interfaces.py` | plug-in points for the autoscaling research (not wired in yet) |
| `scripts/stageN/` | the exact measurement batches behind each stage's results |
| `tests/` | unit tests (no Docker) + a test that the walkthrough covers every line |

## The rules (they keep the code small and the results trustworthy)

1. **One source of truth per fact.** Defaults only in `base.yaml`. Server-specific
   metric names only in `backend.metric_map`. How to launch a server only in
   `backend.container_spec()`. Shell commands via `util.run`; polling via
   `util.wait_until`; Prometheus via `prom.Prometheus`; the namespace matcher via
   `prom.namespace_selector`; user errors raise `util.PasError`.
2. **Fail loudly.** Every settings block has a strict schema (`extra="forbid"`).
   Missing data is "unknown", never "zero" or "idle".
3. **Measurements are honest.** Real servers only. Repeat runs and report spread.
   Run on AC power (enforced). Record the machine's speed with a session check;
   compare policies only within one session, in ABBA order.
4. **Every change keeps the docs in sync.** `uv run python scripts/docs_sync.py`
   lists the walkthrough chunks to update; the tests fail until you do.

## Recipes

**Add a config setting.** Add it with a comment to `configs/base.yaml`; add its
type (and limits, no default) to the matching class in `config.py`; read it as
`cfg.section.name`.

**Add a `pas` subcommand.** Write `cmd_<name>(cfg, args)` in `cli.py` (keep it
thin: call into a module), register its parser in `main()`, add a line to the
module docstring (it is the `--help` text).

**Add a backend (e.g. vLLM).** New `backends/<name>.py` subclassing
`ModelServerBackend`: a `Params` schema, `metric_map`, `max_concurrency`,
`kv_capacity_tokens`, `container_spec()`, `tokenize_request`/`token_count`,
`startup_log_markers`, optionally `served_by`. Register it in
`backends/__init__.py`. The dashboard, drain hook, profilers and replayer then
work unchanged. See `docs/design/phase2-gpu-checklist.md`.

**Add a trace format.** Teach `trace.load_trace` a new `trace.name` that
produces the same `TraceRequest` list; everything downstream is format-free.

**Add an autoscaling policy (Stage 5+).** See `docs/design/stage5-autoscalers.md`.
Policies are pure functions of an `Observation` (`interfaces.py`) so the same
code can drive the cluster and the future simulator. Give its params a strict
schema like `StaticParams`/`DrainParams`.

**Add a measurement.** Create a `RunDir(cfg, "<kind>")`, write per-item records
with `append_jsonl` as you go, a `summary.json` at the end, and (if other
stages should read it) a section of the profile file via `update_profile`.

**Change any code.** `uv run pytest -q` -> `uv run python scripts/docs_sync.py`
-> update the listed walkthrough chunks -> lint (command in `CLAUDE.md`) ->
record findings in `NOTES.md`.

## Commands you'll use

    uv sync && uv run pytest -q          # set up, test (no Docker needed)
    uv run pas --help                    # every command
    uv run pas cluster up                # local Kubernetes + monitoring + model server (~6 min first time)
    uv run pas smoke --target cluster    # one timed request through the Service
    uv run pas trace stats               # the traffic window that replays use
    uv run pas replay --target cluster --set autoscaler.params.replicas=2
    uv run pas analyze results/*_replay_*
    uv run pas cluster render            # every generated Kubernetes object

Grafana: http://localhost:3000/d/pas-llm-serving (no login).

## Where things stand

Phase 1 (laptop testbed), Stage 4 of 7: trace replay at fixed replica counts.
Next: Stage 5, KEDA/HPA baselines and a one-command experiment runner. The
status table is `docs/GUIDE.md` §2; the latest findings are at the end of `NOTES.md`.
