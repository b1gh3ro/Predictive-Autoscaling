# Predictive autoscaling for containerized LLM services

Project D12. A controller that orders model-server replicas for the load **forecast one
startup time ahead**, the forecaster behind it, and a benchmark against Kubernetes'
reactive autoscalers (CPU HPA and KEDA) on 14 days of real, bursty traffic.

**Start with [docs/EXPLAINED.md](docs/EXPLAINED.md):** the problem, the idea, how each piece
works, the results and their limits.

| File in `docs/` | What it is |
|---|---|
| `Predictive-Autoscaling-D12.pptx` | Final presentation |
| `D12-Evaluation-Review.pptx` | Evaluation review: problem, objectives, solution, architecture, approach, technologies |
| `D12-Literature-Survey.pptx` | Literature survey (14 papers + HPA/KEDA) |
| `D12-Project-Report.pdf` / `.docx` | Project report |
| `D12-Abstract.pdf` / `.docx` | One-page abstract |
| `STUDY-GUIDE.pdf` | Study guide for the team |

## The result in one table

Replica-hours needed over 14 days of traffic so that a given share of requests meets its
latency targets (SIMULATED; replica speed measured on our real server, 50 s startup assumed):

| Policy | 97% | 98% | 99% |
|---|---|---|---|
| Static fleet | 1739 | 2738 | 3622 |
| CPU HPA | 718 | 879 | 1157 |
| KEDA | 757 | 807 | 1102 |
| **Predictive (ours)** | **615** | **693** | **914** |
| Oracle (perfect forecast) | 461 | 463 | 465 |

14–19% fewer replica-hours than KEDA at the same latency. On the real laptop cluster the
controller works but does not save, because laptop replicas share one CPU
([details](docs/EXPLAINED.md#8-the-real-cluster)).

## Run it

    uv sync
    uv run pytest -q                           # 21 tests
    uv run python -m autoscaler fetch-trace    # the BurstGPT trace, 52 MB
    uv run python -m autoscaler train          # fit and score the forecasters (~90 s)
    uv run python -m autoscaler benchmark      # SIMULATED: every policy, the table and the charts (~6 min)
    uv run python -m autoscaler sensitivity    # SIMULATED: replicas that start in 10 / 50 / 120 s (~15 min)
    uv run python -m autoscaler unseen         # SIMULATED: the trained model on two later traffic files (~20 min)
    uv run python -m autoscaler demo           # REAL: the controller on the Kubernetes cluster (kubernetes/README.md)

The same seed gives the same numbers on every run.

## The code

| File | What it does |
|---|---|
| `config.yaml` | Every setting, each with a comment |
| `autoscaler/trace.py` | Loads the recorded traffic |
| `autoscaler/simulator.py` | Replays traffic against simulated replicas |
| `autoscaler/policies.py` | The policies: KEDA, CPU HPA, our controller, the oracle |
| `autoscaler/forecaster.py` | The load forecaster: features, training, live prediction |
| `autoscaler/benchmark.py` | Runs every policy; the comparison table and charts |
| `autoscaler/cluster.py` | Runs a policy on the real Kubernetes cluster |

The measurements the simulator is calibrated on were made with
an earlier testbed, the `predictive-autoscaling` repository, which also creates the local
Kubernetes cluster the demo uses.
