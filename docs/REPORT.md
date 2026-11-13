# Predictive autoscaling for containerized LLM services: project report

Project D12. Written 2026-11-13. Every number below is either **measured** on a
real model server on this laptop's Kubernetes cluster or **simulated**; each
section says which. Raw data and conditions: `NOTES.md`. Slides:
https://claude.ai/artifact/Myd5nHzbfHKm9eLmLBRQjY.

## Summary

A reactive autoscaler (Kubernetes' HPA, KEDA) sizes the fleet for the load it
sees now, but a new replica only helps after it has started, so during a surge
capacity arrives about one startup time late. We built a controller that sizes
the fleet for the load **forecast one startup time ahead**, the forecaster
behind it, and a benchmark against CPU HPA and KEDA on 14 days of real, bursty
traffic.

- **Result (simulated):** at the same share of requests meeting their latency
  targets, the predictive controller needs **14–19% fewer replica-hours than
  KEDA** (19% at 97% attainment, 14% at 98%, 17% at 99%).
- **Where it comes from:** mostly from releasing replicas minutes sooner after
  a surge, which the forecast makes safe; less from anticipating surges.
- **How far from ideal:** a perfect forecast would need about 465
  replica-hours where we need 615–914. Sudden bursts are not predictable from
  load metrics.
- **The limit to state up front:** the benchmark is simulated. Replica speed
  and autoscaler rules come from our measurements and Kubernetes'
  documentation; the 50 s startup and the independence of replicas are
  assumptions. No GPU was used.

## The four deliverables

| Deliverable | What exists | Where |
|---|---|---|
| Predictive autoscaling controller | One policy object that runs in the simulator and scales a real Kubernetes Deployment | `src/pas/policies.py`, `src/pas/controller.py` |
| Forecasting module using request-rate and sequence-length features | Quantile regression (gradient-boosted trees), fitted on 40 days, tested on 14 unseen days | `src/pas/forecast.py` |
| Benchmark against reactive HPA / KEDA | Each policy swept across its tuning knob; an oracle as upper bound | `src/pas/sim/`, `configs/base.yaml` (`sim.benchmark`) |
| Cost–latency analysis under bursty production traffic | Replica-hours at equal SLO attainment on the BurstGPT trace; startup-time sensitivity; feature ablation | `docs/figures/sim/`, this report |

## Method

**Testbed (measured).** A kind cluster running llama.cpp (Qwen2.5-0.5B),
Prometheus, Grafana, KEDA and metrics-server; a load generator that replays a
trace and judges every request against its latency targets (SLO): time to first
token (TTFT) within 5× the unloaded time for that prompt length, and at most
100 ms per output token (TPOT). Earlier stages measured what the benchmark
needed:

- one replica's speed: 0.11 s + 4.5 ms per prompt token to the first token,
  22 ms per output token alone, about 46 ms with four requests running;
- how Kubernetes' autoscalers behave: KEDA has a first extra replica serving
  about 6 s after a load step, the CPU HPA about 38 s; both keep extra replicas
  for the 300 s scale-down window;
- that the laptop cannot show autoscaling savings: four replicas produce 1.3×
  the tokens of one, because they share one CPU. This is why the benchmark is
  simulated.

**Traffic.** BurstGPT: 61 days of an Azure OpenAI service, 1.4 million
requests, replayed as recorded (not scaled). Arrivals are far burstier than
random (inter-arrival coefficient of variation 13; random arrivals have 1).

**Forecaster.** Every 5 s it predicts the peak number of requests in the
system over the next 60 s (50 s startup plus decision delay), the same unit
KEDA scales on. Inputs are only what a controller can read from metrics:

- request-rate features: arrivals per second over seven windows from 5 s to
  15 min, requests in the system now and their recent maximum;
- sequence-length features: prompt tokens per second, mean prompt length, mean
  output length of recently finished requests, and the offered load these imply.

One model per quantile: the 0.9 model is trained to be at or above the true
peak 90% of the time. The quantile is the knob that trades cost for latency.

**Controller.** `replicas = ceil(max(forecast peak, load now) / target per
replica)`. The load now is a floor, so a wrong forecast cannot leave it below
what a reactive autoscaler would order. Scale-up is immediate; a replica is
removed only if no forecast of the last 60 s needed it. It decides every 5 s.

**Simulator.** Discrete-event: replicas with the measured speed, a queue per
replica, 50 s startup, draining on removal, metrics that are up to one scrape
old. Kubernetes' HPA is re-implemented from its documented algorithm (15 s
sync, 10% tolerance, rate limits, stabilization windows). Cost is every second
a replica exists, whether starting, serving or draining.

**Keeping the comparison fair.**

- The forecaster is fitted on days 0–39 and tested on days 47–60 (316,224
  requests). Controller settings were checked on days 40–46, not on the test days.
- Every policy has a knob that buys latency with replicas. Each is run across
  its knob and the policies are compared as curves, at equal SLO attainment.
- KEDA is run with Kubernetes' default 300 s scale-down window and with 60 s.
- An oracle (our controller given the true future) bounds what any forecaster
  could achieve.

## Results

### Forecast accuracy on unseen days (measured on the trace, not simulated)

| quantile | error if "the load stays as now" | request-rate features | + sequence-length features | coverage |
|---|---|---|---|---|
| 0.5 | 0.78 | 0.33 | 0.32 | 62% |
| 0.9 | 1.40 | 0.22 | 0.21 | 92% |
| 0.99 | 1.54 | 0.072 | 0.064 | 98.9% |

Error is the pinball loss in requests in the system (lower is better);
coverage is how often the forecast was at or above the true peak. The
forecasts are calibrated (92% where 90% was asked). The reactive assumption
covers the true peak 13% of the time.

![Forecast error per quantile](figures/sim/forecast.png)

### Cost at equal SLO attainment (simulated)

Replica-hours over the 14 test days needed to reach each attainment level:

| policy | 97% | 98% | 99% |
|---|---|---|---|
| static fleet | 1739 | 2738 | 3622 |
| CPU HPA | 718 | 879 | 1157 |
| KEDA, 300 s window | 757 | 807 | 1102 |
| KEDA, 60 s window | 797 | 901 | not reached |
| EWMA with confidence bound (no training) | 732 | 840 | 1554 |
| predictive, request-rate features | 622 | 702 | 968 |
| **predictive, + sequence-length features** | **615** | **693** | **914** |
| oracle (perfect forecast) | 461 | 463 | 465 |

![Cost against SLO violations](figures/sim/frontier.png)

- Against KEDA: 19%, 14% and 17% fewer replica-hours. Against the best
  reactive policy at each level: 14%, 14% and 17%.
- Every autoscaler needs 2.3–4× fewer replica-hours than a static fleet.
- KEDA with a 60 s window is worse than with 300 s. A short scale-down window
  alone is not the source of our saving: the forecast is what makes it safe.
- The oracle needs about 465 replica-hours. The gap that remains (693 against
  463 at 98%) is larger than the gap we closed (807 against 693).

### Where the saving comes from (simulated)

![Replicas held around the largest surge](figures/sim/timeline.png)

Around the largest surge of the test days, both KEDA and the predictive
controller are surprised: the surge starts from almost nothing, a queue builds,
and both order the fleet limit of 64 replicas where the oracle needs about 20.
The difference is afterwards: the predictive controller is back near 20 within
4 minutes; KEDA holds 64 for 8.

### Two checks (simulated)

**Slower startup, larger saving.** Replica-hours at 97% attainment, with the
forecaster refitted for each startup time:

| replica startup | KEDA | predictive | fewer |
|---|---|---|---|
| 10 s | 544 | 492 | 9% |
| 50 s | 757 | 615 | 19% |
| 120 s | 1202 | 862 | 28% |

(At 10 s both policies' cheapest settings already exceed 97%, so that row is
an upper bound for each.)

**Sequence-length features help a little.** 6% fewer replica-hours at 99%
attainment (914 against 968), 1% at 98%. On this trace the request rate
carries most of the signal.

![Feature ablation](figures/sim/ablation.png)

### Real cluster (measured; machinery only)

The same controller code, driving a real Deployment of llama.cpp servers on
the kind cluster, against real KEDA: one 20-minute window of the trace (128
requests), two runs per policy in the order KEDA, predictive, predictive, KEDA,
on AC power. Replicas have 2 threads and a 50 s emulated startup; the load is
20% of the trace's rate with prompts up to 512 tokens.

| run | policy | completed | requests in SLO | TTFT p50 / p95 (s) | mean replicas | machine speed |
|---|---|---|---|---|---|---|
| 1 | KEDA | 128/128 | 79.7% | 3.9 / 7.1 | 1.64 | 76% |
| 2 | predictive | 128/128 | 79.7% | 3.8 / 6.7 | 1.93 | 76% |
| 3 | predictive | 128/128 | 78.1% | 4.0 / 9.5 | 2.04 | 74% |
| 4 | KEDA | 128/128 | 74.2% | 4.1 / 9.4 | 1.80 | 72% |

![Pods held during the replay](figures/real/replicas.png)

- **It works.** The controller scaled the real Deployment, had a second
  replica ready 87 s after the first request where KEDA needed 136 s (both
  runs of each), went up to 4 pods in the burst, and released capacity sooner
  at the end. Every request completed under both policies.
- **It did not pay on the laptop.** The predictive controller held 16% more
  replicas on average (1.99 against 1.72) for an attainment of 78.9% against
  77.0%, a difference smaller than the spread between KEDA's own two runs
  (5.5 points, with the machine slowing from 76% to 72% of its reference speed
  over the session).
- **Why.** Of the requests that missed, most missed the per-token target (22–30
  per run, against 3–8 missing the first-token target). Token speed on the
  laptop depends on how many replicas share the CPU, so extra replicas barely
  help: four replicas deliver 2.1× the throughput of one. Headroom that pays
  when each replica has its own hardware is only cost here. The forecaster was
  also used unchanged from the simulated benchmark (full traffic rate, 4-thread
  replica speed), so its load features do not describe this setup.

This run therefore validates the machinery end to end and nothing more. The
size of the saving is the simulated result; confirming it needs replicas that
do not share hardware.

## Limits

1. **The savings are simulated.** Replica speed is measured on a CPU server;
   the 50 s startup and independent replicas are assumed. GPU validation is the
   next step.
2. **A simple replica model.** Running requests share a replica evenly. A long
   prompt stalling its neighbours, which we measured on the CPU, is not modelled.
3. **The simulated HPA has not been compared run for run with the real one.**
   It follows Kubernetes' documented rules, each unit-tested.
4. **One trace, one service.** The forecaster is fitted on earlier days of the
   same service it is tested on.
5. **Above 99% attainment** the predictive controller's swept settings stop;
   stricter targets need a lower target per replica or a better forecast.
6. **Request counters on the real cluster** come from the load generator,
   standing in for an API gateway, because llama.cpp exports no request counter.

## Reproducing

    uv sync && uv run pytest -q
    uv run pas fetch-trace
    uv run pas forecast train
    uv run pas sim benchmark
    uv run pas report results/<..._sim_benchmark> --forecast results/<..._forecast_...>
    uv run python scripts/sim/startup_sensitivity.py
    uv run python scripts/stage6/compare_real.py      # needs the cluster (pas cluster up) and AC power

Every results folder holds its resolved configuration, the code version and
the machine state. The benchmark behind this report: commit `00cb737`,
`docs/figures/sim/benchmark_config.yaml`.
