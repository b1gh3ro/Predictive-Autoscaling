# Handover: where work stopped and how to continue

Last updated 2026-10-13, at commit 6975d61 (pushed to `origin/main`). Read
this first in a new session, then `docs/GUIDE.md` §2 for the status table.
Delete or rewrite this file when Stage 5 is done.

## State in one paragraph

Phase 1 (laptop testbed), stages 1–4 are done. Stage 4 found that on this
laptop extra replicas add little capacity: 4 replicas use 3.4× the CPU of one
but generate only 1.26–1.34× the tokens. Details are in `NOTES.md`, with the
key findings at the top. Because of this, the user decided on 2026-10-12 to
finish Stage 5 (autoscalers on the laptop: "we need a working project"),
labelling its gains "machinery only". After that comes a discrete-event
simulator with GPU-like replicas, before any GPU work. **Stage 5 has only its
groundwork in place.** The code is freshly refactored, and the docs and
walkthrough are in sync (223 tests pass, lint clean).

## Machine and cluster right now

- WSL2 Ubuntu on Windows 11, i9-13900H, 12 GB for WSL. Repo:
  `~/predictive-autoscaling`.
- Kind cluster `pas` is up (context `kind-pas`): 1 model-server replica plus
  monitoring. KEDA and metrics-server are **not installed yet**.
- **Measurements need AC power** (enforced; Windows power mode "Best
  performance"). Ask the user before long runs.
- Data (gitignored):
  - model in `data/models/`;
  - trace in `data/traces/BurstGPT_1.csv`;
  - raw results in `results/`. The 8 Stage 4 replays are `results/20261011-1440..1711_replay_stage4`, each now with a `server_side.json`.
- Prometheus keeps only 3 days of data.

## Working agreements with the user (also in CLAUDE.md and memory)

- **Who they are:** a systems beginner. Explain concepts plainly and be honest
  about weak or noisy results.
- **One stage at a time:** end each stage with a report (what was built, how
  to run it, what to check, what to understand), then stop until they confirm.
- **Commits:** as the repo-local `b1gh3ro` identity, **with no Claude
  co-author line** (this overrides any default attribution). Push to
  `origin main`.
- **They watch token use.** Keep replies short and prefer acting over long
  explanations. Use parallel agents for divisible work (e.g. walkthrough
  pages), each with its own scratch dir.

## Stage 5: what exists

- **`configs/base.yaml`:**
  - `cluster.keda_chart_version` 2.21.0 and
    `cluster.metrics_server_chart_version` 3.14.0. Both were checked with
    `helm search repo`; the repos `kedacore` and `metrics-server` are already
    added on this machine.
  - `autoscaler.params.keda` with `target_per_replica` 3, `scale_up_window_s`
    0, `scale_down_window_s` 300, `tail_s` 360.
  - `autoscaler.params.hpa_cpu` with `target_utilization_pct` 70 and the same
    windows and tail.
- **`plugins.py`:** `KedaParams` and `HpaCpuParams` registered in `POLICIES`.
  `replay.replicas_for` still rejects everything except `static`. That is the
  next thing to change.
- **`deploy/monitoring.py`:**
  - `requests_in_system_query(cfg)`: running plus queued requests. This is the
    KEDA signal; `ops.wait_idle` uses it too.
  - `PROMETHEUS_IN_CLUSTER = http://kps-kube-prometheus-stack-prometheus.monitoring.svc:9090`.
- **Measured:** CPU is a coarse signal. Idle uses 0 cores, one request 2.46 of
  4 (62%), a saturated replica ~3.85 (96%). So the CPU HPA can't tell busy
  from overloaded, which is why it is the naive baseline (NOTES.md, Stage 5).
- **Decision:** there will be no separate `pas experiment` command. `pas replay`
  gains the keda and hpa_cpu policies, because a replay plus a policy *is* the
  experiment. Still to do: update `docs/design/stage5-autoscalers.md` §3,
  which still describes `pas experiment run`.

## Stage 5: next steps, in order

The design and its rationale are in `docs/design/stage5-autoscalers.md`
(fact-checked 2026-10-11).

1. **New `src/pas/deploy/autoscalers.py`:**
   - **KEDA `ScaledObject`** (`keda.sh/v1alpha1`):
     - `scaleTargetRef` points at Deployment `llm-server` (`manifests.APP`), with min and max from `cluster.min_replicas` / `max_replicas`;
     - one trigger of `type: prometheus`, with `serverAddress` set to `PROMETHEUS_IN_CLUSTER`, `query` set to `requests_in_system_query(cfg)`, `threshold` set to `target_per_replica` and `metricType: AverageValue`;
     - `advanced.horizontalPodAutoscalerConfig.behavior` set explicitly.
   - **CPU HPA** (`autoscaling/v2`): a `Resource` cpu metric of type `Utilization`, with the same behavior block.
   - **Behavior block (both):**
     - scale-up stabilization `scale_up_window_s`, policies Percent 100 / 15 s and Pods 4 / 15 s, `selectPolicy: Max`;
     - scale-down stabilization `scale_down_window_s`, policy Percent 100 / 15 s.
   - **Functions:**
     - `apply_policy`;
     - `remove_policies` (`kubectl delete scaledobjects,hpa --all`, tolerating a missing KEDA CRD);
     - `wait_active` (an HPA's condition `ScalingActive=True`). KEDA's HPA is named `keda-hpa-<name>`.
   - All kubectl calls go through `ops.kubectl` / `util.run`.
2. **`deploy/cluster.py` `up()`:**
   - install KEDA (`kedacore/keda`, namespace `keda`) and metrics-server (`metrics-server/metrics-server`, with `args: [--kubelet-insecure-tls]`), both with `helm upgrade --install --kube-context ...`;
   - add both repos in step 3 next to `HELM_REPO`.
   - **`ops.restore_base_config` must also call `remove_policies`**, or a crashed run leaves an HPA fighting the next one.
3. **`deploy/kube.py` `PodWatcher`:**
   - queue `(Stamp, event_type, pod)`, so DELETED (pod gone) is visible;
   - update `profiling/startup._follow_new_pod`, which unpacks `(seen, pod)` today.
4. **`prom.Prometheus.query_range(promql, start, end, step)`**, used to export
   the `replica_queries` series and `kube_horizontalpodautoscaler_status_desired_replicas`
   after a run to `prom/*.json`. Wait 2 scrape intervals first.
5. **`replay.py`, for keda/hpa_cpu:**
   - `prepare_replicas(cfg, cluster.min_replicas)`, the session check, `remove_policies`, `apply_policy`, `wait_active`, then wait 2 scrape intervals;
   - record pods to `pods.jsonl` with a PodWatcher thread;
   - replay as today, then keep recording for `tail_s`, export the series, and `remove_policies`.
   - **Cost from pod intervals:**
     - per pod: scheduled → Ready (starting), Ready → deletionTimestamp (serving), deletion → DELETED (draining), clipped to the run;
     - cross-check against the integral of the `holding` series (flag the run if they differ by more than ~1%);
     - report the tail separately.
   - **Per deleted pod:** its in-flight requests at deletion and how long it drained, computed from `requests.jsonl` (`served_by`, send and end times). This feeds the later scale-down research.
6. **`analysis.py`:**
   - group by policy as well as replica count (autoscaled runs have no single replica count);
   - add a replicas-over-time chart (validate colors with the dataviz skill).
7. **`scripts/stage5/compare.py`:**
   - one session in ABCCBA order (static reference, keda, hpa_cpu), inside `ops.measurement_session`, each with a session check;
   - a laptop-sized window: `trace.rate_scale` around 0.3–0.5. At 0.3, a 60 s check with 1 static replica gave 12/12 ok and 75% SLO attainment. Pick a rate where 1 replica is overloaded but 2–3 cope.
   - Run with and without `cluster.emulated_startup_delay_s=50`, labelled. That's several hours: ask the user and confirm AC power.
8. **Tests, docs and results:**
   - unit tests per new module (no Docker);
   - a walkthrough section for each new file (new files need a `## \`path\`` section; page 03 or a new page);
   - NOTES findings, the GUIDE status table, then the stage report, and stop.

## How to verify things work

    uv run pytest -q                       # 223 tests, no Docker needed
    uvx ruff check --select E,F,B,SIM,UP --ignore E501,UP007 src scripts tests
    uv run python scripts/docs_sync.py     # must print nothing
    uv run pas smoke --target cluster      # real request through the Service
    uv run pas replay --target cluster --session-check --set trace.window_duration_s=60 \
        --set trace.rate_scale=0.3 --set autoscaler.params.static.replicas=1 --set experiment.name=check

Delete throwaway results folders afterwards.

## Gotchas learned the hard way

- **Walkthrough sync:** after code edits, `docs_sync.py` lists chunks to fix.
  For many chunks, a helper that re-copies each chunk's code from the file
  (chunk = from its first code line to the next chunk's first line) saved
  time. If a chunk's *first* line changed, the code lands in the previous
  chunk; move it back by hand. Then fix the prose of every chunk whose
  behaviour changed: the test checks the code, not the explanation.
- **Results provenance:** `results.code_state()` is cached per process. Don't
  commit code while a long measurement runs (NOTES.md, Stage 4 provenance slip).
- **Prometheus lag:** wait 2 scrape intervals (`prom.settle_s`) before reading
  counters; data older than 3 days is gone.
- **Draining pods:** they stay Ready for ~13 s and are still scraped. They
  count in the KEDA signal and, for external metrics, in the HPA's divisor
  (design doc §5, risk 4).
- **Timeouts:** "timeouts" in results are read timeouts (300 s without data,
  `experiment.request_timeout_s`), not total deadlines.
- **Matching processes:** `pkill -f` / `pgrep -f` match their own shell; use
  `ps -eo pid,comm,args | awk '$2 ~ /^python/'`.
- **Long runs:** start them with `run_in_background` and a log file under
  `data/logs/`, and watch the log. Measurement scripts are line-buffered via
  `measurement_session`.
