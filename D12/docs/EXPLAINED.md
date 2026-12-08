# The project, explained

This document explains the whole project from the ground up: the problem, the idea, how each
piece works, what the results are, and what they do not show. Every number in it is either
**measured** on real model servers or **simulated**, and each section says which.

Contents

1. [The problem statement](#1-the-problem-statement)
2. [The idea in one minute](#2-the-idea-in-one-minute)
3. [Words you need](#3-words-you-need)
4. [How the project is organized](#4-how-the-project-is-organized)
5. [How each piece works](#5-how-each-piece-works)
6. [Where the numbers come from](#6-where-the-numbers-come-from)
7. [Results](#7-results)
8. [The real cluster](#8-the-real-cluster)
9. [Limits](#9-limits)
10. [Questions you may be asked](#10-questions-you-may-be-asked)
11. [Running everything](#11-running-everything)

## 1. The problem statement

> **D 12. Predictive Autoscaling for Containerized LLM and Vision Model Services**
>
> **Problem statement:** Design a predictive autoscaling framework for Docker and
> Kubernetes-based model services that anticipates workload surges and scales replicas
> proactively while minimizing cold-start and overprovisioning costs.
>
> **Key deliverables:**
> - A predictive autoscaling controller for model-serving deployments.
> - A forecasting module using request-rate and sequence-length features.
> - A benchmark against reactive HPA or KEDA baselines.
> - A cost-latency analysis under bursty production traffic.

How the project answers each deliverable:

| Deliverable | What we built | Where |
|---|---|---|
| Predictive autoscaling controller | One controller that runs in a simulator and on a real Kubernetes cluster | `autoscaler/policies.py`, `autoscaler/cluster.py` |
| Forecasting module using request-rate and sequence-length features | A model that predicts the peak load of the next minute, tested on days it never saw | `autoscaler/forecaster.py` |
| Benchmark against reactive HPA or KEDA | Both baselines (CPU HPA and KEDA), each tuned across its own setting, plus a perfect-forecast bound | `autoscaler/benchmark.py` |
| Cost-latency analysis under bursty production traffic | Replica-hours needed for the same latency, on 14 days of a real production trace | section 7 |

**Scope.** The work is on LLM services. The controller, the simulator and the benchmark do
not depend on what kind of model is served, but the sequence-length features are specific
to LLMs, and no vision model was tested.

## 2. The idea in one minute

A model server takes time to start: on a GPU, about 50 seconds to load the model. The
standard Kubernetes autoscalers are **reactive**: they look at the load right now and order
replicas for it. So when traffic surges, the new replicas arrive about a minute late, and
requests queue in the meantime. The usual defence is to keep spare replicas running all the
time, which costs money all the time.

Our controller is **predictive**: every 5 seconds it forecasts the highest load of the
*next* minute and orders replicas for that. When the forecast says the load is falling, it
also lets replicas go sooner than Kubernetes would.

The result, in a simulation of 14 days of real traffic: for the same share of requests
answered in time, our controller needs **14–19% fewer replica-hours than KEDA**.

## 3. Words you need

| Word | Meaning |
|---|---|
| Replica | One running copy of the model server. More replicas serve more requests and cost more. |
| Autoscaler | A program that decides how many replicas run. |
| HPA | Horizontal Pod Autoscaler: Kubernetes' built-in autoscaler. Every 15 s it computes `replicas = ceil(current replicas × metric ÷ target)`. "CPU HPA" uses CPU utilization as the metric. |
| KEDA | An add-on that feeds the HPA other metrics. Here: the number of requests in the system. |
| Reactive / predictive | Deciding from the load now / from the load expected soon. |
| Cold start, startup time | The time from ordering a replica until it can serve. |
| TTFT | Time to first token: how long until the answer starts. |
| TPOT | Time per output token: how fast the answer then streams. |
| SLO | Service-level objective: the latency targets. Here: TTFT within 5× what the same prompt takes on an idle replica, and TPOT at most 100 ms. "SLO attainment" is the share of requests that met both. |
| Replica-hours | The cost measure: one replica existing for one hour, whether it is starting, serving or finishing its last requests. |
| Trace | A recording of real traffic: when each request arrived and how long it was. |
| Quantile | The 0.9 quantile of something uncertain is the value it stays below 90% of the time. |
| Oracle | An imaginary controller that knows the future. It shows the best any forecaster could do. |

## 4. How the project is organized

    config.yaml               every setting, with a comment on each
    autoscaler/
      trace.py                loads the recorded traffic
      simulator.py            replays traffic against simulated replicas
      policies.py             the autoscaling policies: KEDA, CPU HPA, ours, the oracle
      forecaster.py           the load forecaster: features, training, live prediction
      benchmark.py            runs every policy, builds the comparison table and charts
      cluster.py              runs a policy on the real Kubernetes cluster (the live demo)
      settings.py             reads config.yaml
      __main__.py             the command line
    tests/                    21 small tests of the pieces above
    results/                  the numbers behind this document
    docs/figures/             the charts
    kubernetes/               what the real cluster consists of, and how to start it

The piece that makes the design work: **a policy only ever sees an `Observation`** (how many
replicas exist, how many requests are in the system, a few counters) **and returns a
number**. It does not know whether it is talking to the simulator or to Kubernetes. So the
controller that was benchmarked in simulation is the very same code that scales real pods.

    traffic ──► simulator.py ──┐                       ┌──► simulated replicas
                               ├─ Observation ─► policy ─ replica count ─┤
    traffic ──► cluster.py ────┘                       └──► kubectl scale (real pods)

## 5. How each piece works

### The traffic (`trace.py`)

BurstGPT is a public recording of a real Azure OpenAI service: 61 days, 1.4 million
requests, each with its arrival time, prompt length and response length. It is very
bursty: quiet nights, busy afternoons, and sudden surges within seconds. We replay it
exactly as recorded. We do not multiply the traffic: copying requests would make surges
artificially easy to predict.

### The simulator (`simulator.py`)

The simulator replays the trace against replicas that behave like our real server:

- a replica runs up to 4 requests at once; further requests wait in its queue;
- a request alone takes 0.11 s + 4.5 ms per prompt token until its first token, then 22 ms
  per output token;
- requests sharing a replica slow each other down (4 together run about twice as slow);
- a new replica needs 50 s to start, and costs money from the moment it is ordered;
- a removed replica finishes its running requests first, and costs money until it is done.

It jumps from event to event (a request arrives, a request finishes, a replica becomes
ready, the policy decides), so two weeks of traffic take under a minute to simulate. The
policy sees load metrics that are up to 5 seconds old, as a real controller would.

### The policies (`policies.py`)

**The baselines** follow Kubernetes' documented rules:

- every 15 s: `replicas = ceil(current × metric ÷ target)`;
- no change if the metric is within 10% of the target;
- at most double (or +4) per decision when scaling up;
- when scaling down, use the highest recommendation of the last 300 s, so a replica is
  removed only after 5 minutes without need.

KEDA's metric is the number of requests in the system; the CPU HPA's is CPU utilization,
which is a poor signal because it is already 62% with one request and 98% with four.

**Our controller** is one line:

    replicas = ceil( max(forecast peak of the next 60 s, load now) ÷ target per replica )

- The load now is a floor. A wrong forecast can cost extra replicas, but can never leave
  fewer replicas than a reactive autoscaler would order.
- Scale-up happens at once. Scale-down waits 60 s (not 300), because the forecast already
  covers the next minute.
- It decides every 5 s (not 15).

### The forecaster (`forecaster.py`)

**What it predicts:** the highest number of requests that will be in the system during the
next 60 seconds. That is the unit KEDA scales on, so the two are directly comparable: KEDA
divides the load *now* by a target per replica, we divide the *forecast*.

**From what:** only numbers a controller can read from metrics, each over trailing windows
from 5 seconds to 15 minutes.

| Request-rate features | Sequence-length features |
|---|---|
| requests arriving per second | prompt tokens arriving per second |
| requests in the system now | mean prompt length |
| their highest value in the last 30 s and 2 min | mean output length of requests that finished recently |
| | the load these imply (rate × time one such request takes) |

Why lengths matter: ten requests with 2000-token prompts load a replica far more than ten
with 50-token prompts. The output length of a running request is unknown until it ends,
so the forecaster uses the lengths of requests that just finished.

**How:** gradient-boosted regression trees (scikit-learn), trained with the *quantile
loss*. One model is trained per quantile: the 0.9 model learns to be at or above the true
peak 90% of the time. Forecasting too low means slow requests; too high means idle
replicas. The quantile is the setting that trades one against the other.

**Honest testing:** the models are fitted on trace days 0–39 and scored on days 47–60,
which they never saw. The controller's own settings were checked on days 40–46.

### The benchmark (`benchmark.py`)

Every policy has a setting that buys speed with replicas (KEDA: requests per replica; ours:
the quantile). Comparing two policies at one setting each would only compare the settings.
So each policy is run across its setting, which gives each a *curve* of cost against
latency, and the curves are compared at **equal SLO attainment**: how many replica-hours
does each policy need to answer 97%, 98% or 99% of requests in time?

The oracle is our controller given the true future instead of a forecast. Nothing real can
match it; it shows how much a better forecast could still gain.

## 6. Where the numbers come from

| Number | Source |
|---|---|
| Traffic | Real: the BurstGPT trace, replayed unscaled |
| Replica speed (first token, per-token time, slowdown when sharing) | **Measured** on our llama.cpp server (Qwen2.5-0.5B, 4 CPU cores), at 1, 2, 4 and 8 concurrent requests |
| CPU utilization with one request (62%) | **Measured** on the same server |
| Autoscaler rules (15 s, 10% tolerance, 300 s window) | Kubernetes' documentation |
| Replica startup, 50 s | **Assumed**: typical for loading a model onto a GPU. Our CPU server starts in about 2 s. |
| Replicas do not share hardware | **Assumed**: true for GPU replicas, not true on our laptop |
| Everything in section 7 | **Simulated** with the above |
| Everything in section 8 | **Measured** on the real cluster |

The measurements were made with a testbed built earlier in this project (a separate
repository, `predictive-autoscaling`: a local Kubernetes cluster, real model servers,
Prometheus, a trace replayer). Three of its findings shaped this work:

- KEDA has a first extra replica serving about 6 s after a load step; the CPU HPA about
  38 s. Both keep extra replicas for 300 s after the load ends.
- On the laptop, 4 replicas produce only 1.3 times the output of 1, because they share one
  CPU. This is why the benchmark is simulated.
- Removing a replica killed 4 of 6 running requests until a drain step was added.

## 7. Results

All simulated, on trace days 47–60: 316,224 requests over 14 days.

### The forecaster is accurate on days it never saw

| Quantile | Error if "the load stays as it is now" | Request-rate features | With sequence-length features | How often the forecast covered the true peak |
|---|---|---|---|---|
| 0.5 | 0.78 | 0.33 | 0.32 | 62% |
| 0.9 | 1.40 | 0.22 | 0.21 | 92% |
| 0.99 | 1.54 | 0.072 | 0.064 | 98.9% |

The error is the quantile loss, in requests in the system; lower is better. The 0.9 model
covers the true peak 92% of the time, so the quantile means what it says. "The load stays
as it is now", which is what a reactive autoscaler assumes, covers the peak 13% of the time.

![Forecast error](figures/forecast.png)

### Our controller needs 14–19% fewer replica-hours than KEDA

Replica-hours needed over the 14 days to answer a given share of requests within the SLO:

| Policy | 97% | 98% | 99% |
|---|---|---|---|
| Static fleet (no autoscaling) | 1739 | 2738 | 3622 |
| CPU HPA | 718 | 879 | 1157 |
| KEDA | 757 | 807 | 1102 |
| KEDA with a 60 s scale-down window | 797 | 901 | not reached |
| EWMA-UCB (a forecaster without training) | 732 | 840 | 1554 |
| Predictive, request-rate features only | 622 | 702 | 968 |
| **Predictive (ours)** | **615** | **693** | **914** |
| Oracle (perfect forecast) | 461 | 463 | 465 |

![Cost against SLO violations](figures/frontier.png)

- Against KEDA: 19%, 14% and 17% fewer replica-hours at 97%, 98% and 99%.
- Against the best reactive policy at each level: 14%, 14% and 17%.
- Any autoscaler needs 2.3 to 4 times fewer replica-hours than a fixed fleet.
- KEDA with a 60 s window is *worse* than with 300 s. So our saving does not come from the
  shorter window alone: the forecast is what makes a short window safe.
- The oracle needs about 465. We closed a third to a half of the gap between KEDA and a
  perfect forecast; the rest is surges that load metrics cannot predict.

### Where the saving comes from

![Replicas around the largest surge](figures/surge.png)

Around the largest surge of the 14 days, both KEDA and our controller are surprised: the
surge starts from almost nothing, requests queue, and both order the limit of 64 replicas
where the oracle needed about 20. The difference comes afterwards. Our controller is back
near 20 replicas within 4 minutes; KEDA holds 64 for 8.

Most of the saving is therefore on the way down: prediction pays mainly by releasing
replicas safely, less by anticipating surges.

### Two checks

**Slower startup, larger saving.** If the saving comes from buying back startup time, it
should grow when replicas start more slowly. It does (replica-hours at 97% attainment, the
forecaster refitted for each startup time):

| Replica startup | KEDA | Predictive | Fewer |
|---|---|---|---|
| 10 s | 544 | 492 | 9% |
| 50 s | 757 | 615 | 19% |
| 120 s | 1202 | 862 | 28% |

At 10 s the cheapest setting of each policy already exceeds 97%, so that row is an upper
bound for both.

**Sequence-length features help a little.** 6% fewer replica-hours at 99% attainment (914
against 968), 1% at 98%. On this trace, the request rate carries most of the signal.

![Feature comparison](figures/ablation.png)

### On traffic the project never looked at

The trace has two later files from the same service. The models trained on days 0–39 of file 1
were used **unchanged** on 14 days of each (`python -m autoscaler unseen`, SIMULATED, CPU HPA,
KEDA, ours and the oracle; `results/unseen.json`):

| | File 2, days 78–91 (~6 weeks later) | File 3, days 243–256 (~7 months later) |
|---|---|---|
| Requests | 1.58 million | 1.27 million |
| Forecast high enough (asked: 90%) | 90% | 78% |
| "Next minute = now" high enough | 6% | 8% |
| Replica-hours at 97% (KEDA / CPU HPA / ours / oracle) | 1525 / 1248 / 1303 / 1085 | 1957 / 2828 / 1902 / 1522 |
| at 98% | 1527 / 1350 / 1340 / 1085 | 1957 / 3539 / 2054 / 1523 |
| at 99% | 1665 / 1671 / 1478 / 1085 | 4811 / 6115 / not reached / 1523 |
| Ours against KEDA | **11–15% fewer** | 3% fewer to 5% more; 99% not reached |

- **Six weeks later the result holds.** The forecast stays calibrated (90%) and the saving
  against KEDA is 11–15%. The CPU HPA does better here than on file 1: it is 4% cheaper than
  ours at 97%, equal at 98%, and 12% dearer at 99%.
- **Seven months later the old model has gone stale.** The traffic is far burstier (its
  forecast error is about 6 times that on file 1), the forecast is high enough only 78% of the
  time, and the saving is gone.
- **Retrained on that period** (file 3, days 225–242; tested on the same days 243–256) the
  forecast is calibrated again (92%). It reaches 99% with 32% fewer replica-hours than KEDA
  (3255 against 4811), but at 97–98% it costs 10% more (2146 against 1957): on traffic this
  bursty a cautious forecast keeps more headroom than those targets need.
  (A one-off check, saved in `results/unseen/BurstGPT_3_retrained/`.)

So the forecaster must be retrained as traffic changes, and how much it saves depends on the
traffic. File 2 also contains repeated days (days 61–64 equal days 68–71) and outage days (77,
94–109); the window used avoids both.

## 8. The real cluster

Measured: the same controller code, scaling real llama.cpp servers on a local Kubernetes
cluster, against the real KEDA. One 20-minute stretch of the trace (128 requests), two runs
per policy in the order KEDA, ours, ours, KEDA, on mains power. For this comparison the
replicas had 2 CPU cores each and an added 50 s startup delay, and the traffic was thinned
to 20% with shorter requests, so that one replica could not carry the load but four could.
The per-token target was 150 ms for these runs, because 2-core replicas stream more slowly.

| Run | Policy | Completed | Within SLO | Replicas on average |
|---|---|---|---|---|
| 1 | KEDA | 128/128 | 79.7% | 1.64 |
| 2 | Predictive | 128/128 | 79.7% | 1.93 |
| 3 | Predictive | 128/128 | 78.1% | 2.04 |
| 4 | KEDA | 128/128 | 74.2% | 1.80 |

![Pods on the real cluster](figures/real_cluster.png)

- **It works.** Our code started and removed real pods. It had a second replica ready 87 s
  after the first request, where KEDA needed 136 s, and in the charted runs released its
  last extra replica about 3 minutes earlier. Every request completed.
- **It did not save on the laptop.** It used 16% more replicas on average (1.99 against
  1.72) for the same latency: 78.9% against 77.0% within SLO, a difference smaller than the
  one between KEDA's own two runs.
- **Why.** Most requests that missed their target missed on streaming speed (TPOT), not on
  waiting. On a laptop, streaming speed depends on how many replicas share the CPU, so
  extra replicas hardly help. The headroom our controller keeps pays off when each replica
  has its own hardware; here it is only cost.

So the real cluster proves that the controller works on Kubernetes. The size of the saving
is the simulated result, and confirming it needs replicas that do not share hardware.

`python -m autoscaler demo` runs a shorter version of this live (`kubernetes/README.md`).

## 9. Limits

1. **The savings are simulated.** Replica speed is measured on a CPU server; the 50 s
   startup and the independence of replicas are assumptions. No GPU was used.
2. **The replica model is simple.** Requests share a replica evenly. On the real CPU server
   a long prompt slows its neighbours more than that.
3. **The simulated Kubernetes autoscaler** follows the documented rules, each covered by a
   test, but was not compared step by step with a recording of the real one.
4. **One service, and the model ages.** Tested on later traffic of the same service, the
   saving held six weeks later (11–15% against KEDA) but was gone seven months later until the
   model was retrained, and even then it paid only at the strictest target (99%). The
   forecaster must be retrained as traffic changes; another service needs its own fit.
5. **Above 99% attainment** our controller's tested settings stop. Stricter targets need
   fewer requests per replica or a better forecast.
6. **On the real cluster** the request counters come from the load generator, standing in
   for an API gateway, because llama.cpp does not export a request counter.
7. **LLM services only.** Vision models were not tested.

## 10. Questions you may be asked

**Is the 14–19% a real measurement?** No, it is simulated. The simulator's replica speed is
measured on our real server and the autoscaler rules are Kubernetes' own, but the 50 s
startup is an assumption and no GPU was used. On the real laptop cluster the controller
works but does not save, for a reason we understand (replicas share one CPU).

**Why not just test on the laptop?** Because laptop replicas share one CPU: four of them
deliver 1.3 times the output of one. Autoscaling cannot show savings when adding replicas
adds almost no capacity.

**Is the comparison with KEDA fair?** Each policy is run across its own tuning setting and
compared at equal SLO attainment, so neither is judged at a badly chosen setting. KEDA is
also run with a 60 s scale-down window, and that makes it worse.

**How do you know the forecaster is not overfitted?** It is fitted on days 0–39 and scored
on days 47–60. On those unseen days its 0.9 quantile covers the true peak 92% of the time.

**What do the sequence-length features add?** Little on this trace: 1–6% fewer
replica-hours. Request rate carries most of the signal. We report it as it is.

**Why is the oracle so much better?** The big surges start from almost nothing within
seconds. No model can predict them from load metrics alone. The oracle knows them in
advance; we only react faster and recover faster.

**Where does the saving come from, then?** Mostly from scaling down sooner after a surge.
Kubernetes waits 300 s; our controller's forecast lets it wait 60 s safely.

**What happens if the forecast is wrong?** Too low: the controller falls back to the load
now, so it is never worse than a reactive autoscaler on the same signal. Too high: it
holds extra replicas for up to a minute.

**Why quantiles and not one best guess?** Being too low costs slow requests, being too
high costs replicas, and they are not equally bad. A quantile lets the operator choose the
balance: 0.5 is cheap and riskier, 0.99 is safe and dearer.

**Why gradient-boosted trees?** The features interact (rate × length), the data is a table,
and a single prediction has to be fast: 0.13 ms here.

**Does the same code really run in both places?** Yes. `policies.py` is used unchanged by
`simulator.py` and by `cluster.py`.

**What about vision models?** Not tested. The controller and simulator would apply
unchanged; the sequence-length features would have to be replaced, for example by image size.

## 11. Running everything

    uv sync                                    # install
    uv run pytest -q                           # 21 tests, a few seconds

    uv run python -m autoscaler fetch-trace    # the BurstGPT trace, 52 MB
    uv run python -m autoscaler train          # fit and score the forecasters, ~90 s
    uv run python -m autoscaler benchmark      # SIMULATED: every policy, table and charts, ~6 min
    uv run python -m autoscaler sensitivity    # SIMULATED: startup 10 / 50 / 120 s, ~15 min
    uv run python -m autoscaler unseen         # SIMULATED: the trained model on two later traffic files, ~20 min

    uv run python -m autoscaler simulate --set policy.name=keda            # one policy
    uv run python -m autoscaler simulate --set policy.predictive.quantile=0.99

    uv run python -m autoscaler demo           # REAL: our controller on the Kubernetes cluster

The same seed gives the same results: the tables above come out identical on every run.
Results are written to `results/` and charts to `docs/figures/`.
