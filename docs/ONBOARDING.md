# Onboarding: how the code works and how to change it

You're taking over a research testbed that runs real LLM servers on Kubernetes,
changes how many there are, and measures cost (replica-seconds) and latency
(TTFT/TPOT against an SLO). About 3,000 lines of Python plus tests. Read this
page, run `uv sync && uv run pytest -q`, then pick a recipe. The *why* and the
findings are in `docs/GUIDE.md`; every line is explained in `docs/walkthrough/`
(its index also has the concepts glossary and the "one home per fact" table).

## The mental model: three paths

    REQUEST PATH (what a user sees)
      trace.py ──► replay.py ──► loadgen.py ──► client.py ──HTTP──► Service ──► llama.cpp pod(s)
      (when)       (orchestrate)  (open/closed loop)  (one timed stream)   (kube-proxy picks a pod)

    CONTROL PATH (what decides how many pods)
      config `autoscaler:` ──► plugins.params (only "static" so far) ──► deploy/ops.prepare_replicas
      Stage 5+: AutoscalingPolicy / VictimSelector / RequestAction from interfaces.py

    MEASUREMENT PATH (what we record)
      per-request records ──► results/<time>_<kind>_<name>/requests.jsonl   (the truth)
      pods' /metrics ──► Prometheus (5 s scrape) ──► prom.py, Grafana         (cluster state, cost)
      profiling/* ──► profiles/<hardware>/<model>.yaml                        (startup, capacity)
      analysis.py: results folders ──► tables and charts

Everything is driven by **one config**, `configs/base.yaml`, overridden with
`-c file.yaml` or `--set a.b=c` and validated strictly when loaded (a typo is
an error). The resolved config, the code version and the machine state are
saved with every result.

## Where things live (`src/pas/`)

| Module | Job |
|---|---|
| `config.py`, `plugins.py` | config schema and loading; the policy registry and each policy's settings |
| `cli.py` | the `pas` command: one thin `cmd_*` per subcommand |
| `backends/` | model-server adapters: `base.py` is the interface, `llamacpp.py` the only one so far |
| `client.py`, `loadgen.py`, `prompts.py` | one timed request; many requests (closed/open loop); exact-length prompts |
| `trace.py`, `slo.py`, `replay.py`, `analysis.py` | traffic windows; "too slow"; replay at a replica count; compare runs |
| `profiling/` | startup and capacity profilers, the session check, the profile file |
| `deploy/cluster.py` | `pas cluster up/status/render/down` (create and delete) |
| `deploy/ops.py`, `deploy/kube.py` | operate the replicas: scale, wait, `prepare_replicas`, `measurement_session`; pod watch, port-forward |
| `deploy/manifests.py`, `deploy/monitoring.py` | generated Kubernetes objects; Helm values, dashboard, shared replica queries |
| `results.py`, `stats.py`, `prom.py`, `metrics.py`, `util.py` | results folders and provenance; percentiles; Prometheus API; /metrics parser; shell, polling, errors |
| `interfaces.py` | plug-in points for the autoscaling research (no implementations yet) |

## The rules

1. **One home per fact.** Every setting that can change a result lives in `base.yaml`
   (operational waits, like a rollout timeout, are named defaults in `deploy/ops.py`). Policies and their
   settings only in `plugins.py`. Server-specific metric names only in
   `backend.metric_map`; launch settings only in `backend.container_spec()`.
   Shell commands via `util.run`, polling via `util.wait_until`, Prometheus via
   `prom.Prometheus`, replica preparation via `ops.prepare_replicas`; user
   errors raise `util.PasError`.
2. **Fail loudly.** Every settings block has a strict schema (`extra="forbid"`).
   Missing data is "unknown", never "zero" or "idle".
3. **Measure honestly.** Real servers only. Repeat runs and report spread. AC
   power (enforced). Record the machine's speed with a session check; compare
   policies only within one session, in ABBA order.
4. **Keep the docs in sync.** `uv run python scripts/docs_sync.py` lists the
   walkthrough chunks to update; the tests fail until you do.

## Recipes

**Add a config setting.** Add it with a comment to `configs/base.yaml`, its type
and limits (no default) to the matching class in `config.py`, and read it as
`cfg.section.name`.

**Add a policy (autoscaler, victim selection, routing, request action).** Write
its settings schema in `plugins.py` and add one line to `POLICIES`; put its
defaults in `base.yaml` under `<section>.params.<policy>`; read them with
`plugins.params(cfg, "<section>")`. Autoscalers: see `docs/design/stage5-autoscalers.md`;
keep the decision a pure function of an `Observation` (`interfaces.py`) so the
same code runs on the cluster and in the simulator.

**Add a `pas` subcommand.** Write `cmd_<name>(cfg, args)` in `cli.py` (thin:
call into a module) and register it with one `command(...)` line in `_parser()`;
its help text is the `--help` line.

**Add a backend (e.g. vLLM).** New `backends/<name>.py` subclassing
`ModelServerBackend`: `Params` schema, `metric_map`, `max_concurrency`,
`kv_capacity_tokens`, `container_spec()`, `tokenize_request`/`token_count`,
`startup_log_markers`, optionally `served_by`. Register it in
`backends/__init__.py`. Dashboard, drain hook, profilers and replayer then work
unchanged. See `docs/design/phase2-gpu-checklist.md`.

**Add a trace format.** Teach `trace.load_trace` a new `trace.name` that
produces the same `TraceRequest` list; everything downstream is format-free.

**Add a measurement script.** Call `require_ac_power(cfg)`. If it changes the cluster, wrap it in
`with ops.measurement_session():` (restores the cluster even on a crash), call `ops.prepare_replicas(cfg, n)`,
create a `RunDir(cfg, "<kind>", power=...)`, append per-item records with
`append_jsonl` as you go, write `summary.json` at the end, and (if later stages
read it) a profile section via `update_profile`.

**Change any code.** `uv run pytest -q` → `uv run python scripts/docs_sync.py`
→ update the listed walkthrough chunks → lint (command in `CLAUDE.md`) → record
findings in `NOTES.md`.

## Where things stand

Phase 1 (laptop), Stage 4 of 7 done. Next: Stage 5, autoscalers on the laptop,
then a simulator running the same policy code with GPU-like replicas. Status
table: `docs/GUIDE.md` §2; key findings: top of `NOTES.md`.
