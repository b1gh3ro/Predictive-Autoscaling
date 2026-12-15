# Predictive autoscaling for containerized LLM services

Project D12. A controller that orders model-server replicas for the load **forecast one
startup time ahead**, the forecaster behind it, and a benchmark against Kubernetes'
reactive autoscalers (CPU HPA and KEDA) on 14 days of real, bursty traffic.

**Start with [docs/EXPLAINED.md](docs/EXPLAINED.md):** the problem, the idea, how each piece
works, the results and their limits.

| File in `docs/` | What it is |
|---|---|
| `D12-Final-Presentation-v2.pptx` | **Final presentation (15 slides), latest results** |
| `D12-Poster-A3-v2.pptx` / `.pdf` | **A3 poster, latest results** |
| `D12-STUDY-NOTES.md` | **Everything to know for the talk and the questions, short** |
| `D12-Final-Presentation.pptx`, `D12-Poster-A3.*` | Earlier versions (before the extra experiments) |
| `Predictive-Autoscaling-D12.pptx` | Earlier final presentation |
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
| KEDA, best scale-down wait (60–600 s tried) | 730 | 807 | 1091 |
| Simple rule, no ML (recent max + margin, in our controller) | 655 | 711 | 802 |
| Predictive, first version (trained on an ideal history) | 615 | 693 | 914 |
| **Predictive, trained on live inputs (final)** | **587** | **656** | **850** |
| Predictive with an MLP instead of trees | 575 | 654 | 912 |
| Oracle (perfect forecast) | 461 | 463 | 465 |

19–23% fewer replica-hours than KEDA at the same latency (19–22% than KEDA at its best wait).
Most of it comes from the controller design: the no-ML rule inside it already saves 12–27%;
the trained model adds 8–10% at 97–98% and nothing at 99%. Details: `docs/D12-STUDY-NOTES.md`. On the real laptop cluster the
controller works but does not save, because laptop replicas share one CPU
([details](docs/EXPLAINED.md#8-the-real-cluster)).

## Run it

    uv sync
    uv run pytest -q                           # 24 tests
    uv run python -m autoscaler fetch-trace    # the BurstGPT trace, 52 MB
    uv run python -m autoscaler train          # fit and score the forecasters (~90 s)
    uv run python -m autoscaler benchmark      # SIMULATED: every policy, the table and the charts (~6 min)
    uv run python -m autoscaler sensitivity    # SIMULATED: replicas that start in 10 / 50 / 120 s (~15 min)
    uv run python -m autoscaler unseen         # SIMULATED: the trained model on two later traffic files (~20 min)
    uv run python -m autoscaler ablations      # SIMULATED: tuned KEDA waits, no-ML rule, model variants (results/ablations.json)
    uv run python -m autoscaler compare-models # forecast error of linear / MLP / LSTM / trees (needs: uv sync --extra deep)
    uv run python -m autoscaler train-live     # record what the controller sees on training days; retrain on it
    uv run python -m autoscaler train-mlp      # the same with an MLP (needs: uv sync --extra deep)
    uv run python -m autoscaler robustness     # SIMULATED: final contenders with seeds 1-2 and on later traffic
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
