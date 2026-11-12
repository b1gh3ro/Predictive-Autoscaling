# Stage 5 design: KEDA/HPA baselines and a one-command experiment runner

Status: **partly implemented, scope reduced (2026-10-19).** Chart versions were checked with `helm search repo` on 2026-10-11.

**Decision 2026-10-19:** on the laptop, extra replicas add little capacity (Stage 4), so a full
trace-replay comparison of the policies here would mostly measure laptop CPU contention. Stage 5 was
reduced to what carries over to a GPU cluster: the control-plane reaction times of KEDA and the CPU
HPA (`pas profile reaction`, `src/pas/profiling/reaction.py`), which the simulator will use. Built as
designed: §1 (both baselines, settings, behavior) and the native-HPA choice of §2. Not built: the
experiment runner of §3 and the session methodology of §4; the policy comparison moves to the
simulator. §3's results layout and cost accounting remain the plan if a policy comparison on real
replicas (GPUs) is run later.

## 1. The baselines

### How a reactive autoscaler sees a burst

Kubernetes' Horizontal Pod Autoscaler (HPA) is the actual control loop. Every
**sync period (15 s by default)** it reads one metric and computes
`desired = ceil(current × metric / target)` (for a total-valued external metric:
`ceil(total / per-replica target)`). It does nothing while the ratio is within a
**10 % tolerance** (cluster-wide flag `--horizontal-pod-autoscaler-tolerance`;
newer Kubernetes versions add a per-HPA `tolerance` field behind the
`HPAConfigurableTolerance` feature gate, **verify** on kind's version). The
default `behavior` scales up immediately (per 15 s, whichever allows more:
+100 %, i.e. doubling, or +4 pods) and scales down to the **highest
recommendation of the last 300 s** (then at most −100 % per 15 s)
([HPA docs](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/)).
For external metrics with `AverageValue`, the divisor is the number of Running
and Ready pods, and **terminating pods that are still Ready count** (same docs).
KEDA does not replace this loop. It creates an HPA and serves it an *external
metric* through its own metrics server. For 1↔N scaling its `pollingInterval`
(30 s) and `cooldownPeriod` (300 s) do **not** apply. The HPA queries the KEDA
metrics server, which by default queries Prometheus on each request
([ScaledObject spec](https://keda.sh/docs/2.21/reference/scaledobject-spec/)).

Delay from the start of a burst until a new replica can serve:

| Stage | KEDA (queue) | HPA (CPU) |
|---|---|---|
| metric collected | Prometheus scrape, ≤5 s | cAdvisor → metrics-server, ≤15 s (`--metric-resolution`) |
| smoothing in the query | 0 s (instant gauge) | built into the CPU rate |
| HPA sync | ≤15 s | ≤15 s |
| new pod ready | ~2.3 s (laptop) or ~52 s (emulated delay) | same |
| **worst-case total** | **~22 s / ~72 s** | **~32 s / ~82 s** |

Our own Stage 6 controller sees data at least ~5 s late as well (NOTES.md, Prometheus lag).

### What each baseline measures, and the settings

| | KEDA-queue (main baseline) | HPA-CPU (naive baseline) |
|---|---|---|
| Signal | `sum(llamacpp:requests_processing + llamacpp:requests_deferred)` over the namespace, i.e. requests in the system | container CPU utilization vs request (4 CPUs) |
| Target | `AverageValue` 3 per replica (75 % of the 4 slots; Stage 3: tail latency breaks above ~75–90 % load) | 70 % utilization |
| Needs | KEDA chart `kedacore/keda` **2.21.0** | metrics-server chart **3.14.0** (app 0.9.0) with `--kubelet-insecure-tls` (kind's kubelet certificates are self-signed) |
| Bounds | min 1, max 4 (`cluster.min/max_replicas`) | same |

**Behavior (both): set it explicitly, using the defaults' values:** scale-up
window 0 s, scale-down window **300 s**, the default policies. Stage 6
(EWMA-UCB) also uses a 300 s scale-down window, so the comparison isolates
scale-up *prediction* from scale-down conservatism. A variant with a 60 s
scale-down window is worth one extra run (it shows how much cost is pure
stabilization). The values go in `configs/base.yaml` under `autoscaler.params.hpa` /
`autoscaler.params.keda`, with strict schemas registered in `plugins.POLICIES`. The 15 s sync period is a
kube-controller-manager flag, cluster-wide and fixed when kind creates the
cluster. Keep the default and record it. Don't tune it.

`metricType` is set explicitly (`AverageValue`) for readability; it is also
KEDA's documented default. The Prometheus trigger's query must return a single
element (hence `sum(...)`), `ignoreNullValues` defaults to `true` (an empty
result is not an error; **verify** it reads as 0), and `activationThreshold`
(default 0) only matters for 0↔1 scaling, so it is ignored with min 1
([Prometheus scaler](https://keda.sh/docs/2.21/scalers/prometheus/)). A plain `requests_deferred` trigger (the queue only) fires
only after all 4 slots are full, which is too late. The variant "in system,
target 3" is the reactive analogue of what we know.

A **token-rate KEDA variant** (QPS-like) is deferred. llama.cpp has no request
counter, and in the pinned build (b11382) `tokens_predicted_total` is only
incremented when a slot is released, i.e. when a request **finishes**
(`callback_on_reset` → `metrics_on_prediction` in `tools/server/server-context.cpp`),
so it lags by a whole request. `prompt_tokens_total` is updated per decode
batch, i.e. during prefill. See §5.

**HPA-CPU caveats on llama.cpp (why it is the "naive" baseline):**
- llama.cpp's worker threads spin. One active request probably drives a pod to
  ~4 CPUs, the same as four. CPU then means "busy or idle", not "how loaded".
  Check this in a 5-minute experiment (§5) before trusting any HPA-CPU number.
- Guaranteed QoS (limit = request) caps utilization at 100 %. The HPA can't see
  overload beyond "fully busy".
- When scaling on CPU, the HPA sets aside pods that are not Ready yet, or whose
  latest sample predates readiness. Within `--horizontal-pod-autoscaler-cpu-initialization-period`
  (5 min after start) a CPU sample only counts if the pod is Ready and the
  sample was taken entirely while Ready; `--horizontal-pod-autoscaler-initial-readiness-delay`
  (30 s) handles pods flapping Ready/Unready at start. On a scale-up, set-aside
  pods are counted as using **0 %**, which dampens further scale-up. With a
  ~52 s emulated startup, new pods contribute nothing for a while. Both flags
  are cluster-wide.
- P/E-core placement changes CPU time per token, so the same load reads as
  different utilizations.
- Prometheus-adapter (chart 5.3.0) is **not** needed. KEDA already provides
  Prometheus-based scaling. Only one server can back each metrics API group:
  KEDA registers `external.metrics.k8s.io`, the adapter by default
  `custom.metrics.k8s.io`, so they collide only if the adapter's external
  metrics are enabled.

### Resource cost (11 GiB WSL, 20 CPUs)

| Component | Requests (chart default) | Expected use |
|---|---|---|
| KEDA operator + metrics server + webhooks | 3 × 100 m / 100 Mi | ~200–300 MiB, near-zero CPU |
| metrics-server | 100 m / 200 Mi | ~50 MiB |
| existing: 4 replicas × 1 GiB, Prometheus ≤1.5 GiB, Grafana, kind control plane | | ~7–8 GiB peak |

This fits. **CPU is the scarce resource:** 4 × 4 CPUs leaves ~3–4 for
everything else. Two consequences: scale Grafana to 0 during measurements
(Stage 3: ~18 % of a CPU), and expect **draining pods to block scale-up**. A 5th
4-CPU pod doesn't fit while one drains, so it stays *Pending*. This is a real
cost of pinned replicas, so record it. Don't hide it.

## 2. Native, or through `AutoscalingPolicy`?

**Recommendation: run KEDA/HPA natively in the cluster, and record every
policy's decisions the same way.**

- A Python re-implementation would be a *model* of HPA, not HPA. Its delays
  (sync phase, metric API caching, tolerance, readiness handling) are exactly
  what we want to measure.
- In the cluster, Stage 6's EWMA-UCB runs as an `AutoscalingPolicy` inside the
  runner: on each tick (5 s, the scrape interval), build an `Observation` from
  Prometheus, call `desired_replicas`, and patch `deployment.spec.replicas`.
  The runner refuses to start if an HPA or ScaledObject exists, so there is only
  one actuator.
- For the Phase 3 simulator, write `HpaModel(AutoscalingPolicy)` (ratio,
  tolerance, stabilization windows, rate policies) and **validate it offline**:
  feed it the metric series recorded in native runs and compare its desired
  replicas with the recorded `kube_horizontalpodautoscaler_status_desired_replicas`.

Decisions are recorded comparably for every policy:

| Record | Source | Covers |
|---|---|---|
| desired replicas over time | kube-state-metrics `kube_horizontalpodautoscaler_status_desired_replicas`, `kube_deployment_spec_replicas` | all policies (`spec.replicas` is the actuated target for everyone) |
| why (policy inputs) | `decisions.jsonl` (Observation + output per tick) for our policies; the exported metric series for native ones | |
| scale events | HPA `SuccessfulRescale` events + pod watch | all |

## 3. The experiment runner

**CLI:** `uv run pas experiment run --set autoscaler.policy=keda [--set cluster.emulated_startup_delay_s=50]`,
plus `scripts/stage5/compare.py` for a session (the ABBA batch, like
`scripts/stage4/replay_fixed.py`). New module `src/pas/experiment.py`. It
reuses `replay.py` for sending requests and SLO judging, `RunDir`, `session_check`,
`PodWatcher` (`deploy/kube.py`) and `Prometheus`. Add
`Prometheus.query_range` (one source for Prometheus access).

**Steps:**
1. `require_ac_power`; cluster exists; no other HPA or ScaledObject in `llm`.
2. **Reset:** delete any ScaledObject/HPA (this also clears the HPA's 300 s
   recommendation history). Apply the Deployment (with or without the emulated
   delay) and get `min_replicas` ready, scraped and idle (`ops.prepare_replicas`).
3. Session check (the profile's reference point), saved.
4. **Apply the policy** (render the ScaledObject or HPA from config, `kubectl apply`, wait
   until the HPA reports `ScalingActive`), or start the in-process controller.
   Then wait 2 scrape intervals.
5. Start `PodWatcher` (pod transitions with monotonic and wall time) and an event watch.
6. Replay. Record `t_start`/`t_end` (wall and monotonic) and check for clock jumps.
7. **Tail:** keep recording for scale-down window + drain (≤ 300 s + drain), so
   scale-down lag after the burst is seen. Report it separately from in-window cost.
8. Wait 2 scrape intervals, then export with `query_range` (step = scrape
   interval; 240 points per 20 min, well under Prometheus' 11,000-points-per-series
   limit, enforced in [`web/api/v1/api.go`](https://github.com/prometheus/prometheus/blob/main/web/api/v1/api.go);
   the [API docs](https://prometheus.io/docs/prometheus/latest/querying/api/#range-queries) don't state it).
   Export events now: the API server keeps them only 1 h (`--event-ttl`).
9. Remove the policy and write the summary.

**Results folder** `results/<ts>_experiment_<name>/`:

    config.yaml, environment.json      resolved config, git, power, chart versions, controller flags
    policy.yaml                        exact ScaledObject/HPA applied (or controller params)
    session_check.json, trace_window.json, slo.json
    requests.jsonl                     per request: times, TTFT/TPOT, SLO verdicts, pod, errors
    pods.jsonl, events.jsonl           pod lifecycle transitions; k8s events (HPA, scheduler, kubelet)
    decisions.jsonl                    our policies only
    prom/*.json                        running/queued per pod, token counters, KSM pod and HPA series, CPU
    summary.json

**Cost from pods, not from the Deployment.** Per pod, from `pods.jsonl`:

| Interval | From → to | Meaning |
|---|---|---|
| starting | scheduled → Ready (includes the emulated sleep) | scale-up cost |
| serving | Ready → deletionTimestamp | useful capacity (may be idle) |
| pinned / draining | deletionTimestamp → gone | scale-down cost (drain) |

Replica-seconds = the sum of all intervals clipped to the window. Cross-check
it against the integral of `sum(kube_pod_status_scheduled{condition="true"})`
from kube-state-metrics (5 s resolution). The two should agree within ~1 %, or
the run is flagged. Pending pods hold nothing and are reported as
"blocked scale-up seconds".

## 4. Methodology

| Item | Choice |
|---|---|
| Policies per session | static-N reference (smallest N meeting SLO in Stage 4), KEDA-queue, HPA-CPU (later + EWMA-UCB) |
| Order | ABCCBA in one session, each run with its own session check |
| Startup | separate sessions for delay 0 and delay 50 s, labelled |
| Repeats | ≥2 per policy per session (from ABBA); ≥2 sessions per delay condition on different days; report per session, never pool raw numbers across sessions |
| Window | default (day 28) first; the burstier window (2,550,000) as a second condition |
| Hygiene | AC power, "Best performance", Grafana at 0, nothing else running |

Report per run, with spread across repeats: SLO attainment (overall, TTFT,
TPOT), TTFT/TPOT p50/p95/p99, replica-seconds split into starting, serving and
pinned (plus tail), goodput per replica-second, number of scale-up/down events,
reaction time (first sample where load exceeds target → new pod Ready),
blocked scale-up seconds, and the victim's in-flight requests at each
scale-down.

## 5. Open questions and risks

1. **Does llama.cpp keep working on a request whose client gave up?** The
   Stage 4 functional run had 12 timeouts. Quick test: one replica, 4
   long-output requests to fill the slots, plus 2 queued ones with a 10 s client
   timeout. Watch `requests_processing/deferred` and `tokens_predicted_total`
   after the timeouts. If work continues, that is wasted work (a Phase 4 category).
2. **When are token counters updated?** The b11382 source answers it:
   `tokens_predicted_total` at request end, `prompt_tokens_total` per prefill
   batch (§1). Still confirm once on the real server: read `/metrics` every 1 s
   during one 512-token request. A token-rate signal (KEDA variant, EWMA-UCB)
   therefore needs another source, such as the replayer's own metrics.
3. **Is HPA-CPU meaningful at all?** Read cAdvisor CPU at 1, 2 and 4 concurrent requests.
4. **Draining pods inflate the queue signal.** Terminating pods are still
   scraped, so their running requests count toward `desired`, and (for
   external metrics) the HPA also keeps counting them in the divisor while they
   are still Ready. Net effect unclear; measure it. Decide whether to exclude them (`kube_pod_deletion_timestamp`
   join), and record which one was used.
5. **4-replica ceiling.** Saturation is reached quickly, so policies may differ
   only at small N. Use time compression or rate scaling to keep peaks within 4.
6. **Prometheus lag (~5 s)** applies to every policy, ours included. Document
   it. Don't fix it for one side only.

## Flags for the months-5+ change (scale-down)

- **Victim choice is the ReplicaSet's,** not the HPA's: Pending/unscheduled and
  not-Ready pods first, then lower `controller.kubernetes.io/pod-deletion-cost`,
  then pods on nodes with more replicas, then the more recently ready/created
  (time bucketed on a log scale), else random. It is blind to in-flight work.
  The annotation (beta and on by default since v1.22, int32, default 0) lets our
  `VictimSelector` steer it even under a native HPA, but only **best effort**,
  and the docs warn against updating it often (each update is an API write)
  ([ReplicaSet docs](https://kubernetes.io/docs/concepts/workloads/controllers/replicaset/#pod-deletion-cost),
  [annotation](https://kubernetes.io/docs/reference/labels-annotations-taints/#pod-deletion-cost)).
  Stage 5 should log each victim's in-flight work, so "wrong victim" waste can be quantified.
- All baselines run with `request_action: drain`. Pinned time is measured, not
  hidden. Abort remains a labelled variant.
- Drain blocking scale-up (CPU full) is the laptop analogue of a GPU node held
  by a draining replica. Migrate/replay would free it, so keep it measurable.

## Fact-check (2026-10-11)

Checked against official docs, the pinned llama.cpp source and `helm search repo`.
Confirmed: 15 s sync period, 0.1 tolerance, default `behavior`, 300 s
stabilization, KEDA `pollingInterval` 30 s / `cooldownPeriod` 300 s (0↔1 only),
HPA queries KEDA's metrics server on each sync unless `useCachedMetrics`, chart
versions (keda 2.21.0, metrics-server 3.14.0 / app 0.9.0 with
`--metric-resolution=15s`, prometheus-adapter 5.3.0), chart resource requests,
kube-state-metrics names (`kube_pod_deletion_timestamp` is EXPERIMENTAL),
event TTL 1 h (`kube-apiserver --event-ttl`), Prometheus 11,000-point limit (in code, not in the API docs), repo names referenced.
Corrected or added:
- `metricType` default is documented (`AverageValue`); added query/`ignoreNullValues`/`activationThreshold` notes.
- Scale-up policy wording (max of doubling and +4 pods); scale-down rate policy.
- Exact CPU readiness rules (set-aside pods count as 0 % on scale-up).
- External-metric divisor includes terminating-but-Ready pods (risk 4).
- llama.cpp `tokens_predicted_total` updates at request end (was "believed").
- ReplicaSet victim order (deletion cost ranks before age); pod-deletion-cost beta since 1.22, best effort.
- Prometheus-adapter conflict is only on `external.metrics.k8s.io`.

Sources: https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/ ,
https://kubernetes.io/docs/concepts/workloads/controllers/replicaset/#pod-deletion-cost ,
https://keda.sh/docs/2.21/reference/scaledobject-spec/ ,
https://keda.sh/docs/2.21/concepts/scaling-deployments/ ,
https://keda.sh/docs/2.21/scalers/prometheus/ ,
https://github.com/kubernetes/kube-state-metrics/tree/v2.20.0/docs/metrics/workload ,
https://github.com/ggml-org/llama.cpp/blob/b11382/tools/server/server-context.cpp ,
https://github.com/prometheus/prometheus/blob/main/web/api/v1/api.go ,
https://kubernetes.io/docs/reference/command-line-tools-reference/kube-apiserver/
