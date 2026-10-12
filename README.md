# pas: elastic LLM serving testbed

Measures where GPU-hours are wasted and where latency-target (SLO) violations
come from when LLM servers are autoscaled. Every measurement uses a real model
server: llama.cpp on a laptop CPU now, vLLM on GPUs later.

**Read next:** [docs/GUIDE.md](docs/GUIDE.md) (goals, status, findings), then
[docs/ONBOARDING.md](docs/ONBOARDING.md) (how the code is organized, how to
change it), then [NOTES.md](NOTES.md) (lab notebook; key findings at the top).
Every line of code is explained in [docs/walkthrough/](docs/walkthrough/00-index.md).

## Commands

    uv sync && uv run pytest -q          # set up; unit tests (no Docker needed)
    uv run pas --help                    # every command, one line each
    uv run pas config                    # the resolved config (configs/base.yaml + overrides)

    uv run pas fetch-model               # model weights (~490 MB) into data/models/
    uv run pas serve && uv run pas smoke # one replica in Docker; one timed request
    uv run pas stop

    uv run pas cluster up                # kind + Prometheus + Grafana + model server
    uv run pas smoke --target cluster
    uv run pas cluster down

    uv run pas profile startup           # Stage 3 measurements (plugged in!)
    uv run pas profile capacity --target cluster
    uv run pas fetch-trace && uv run pas trace stats
    uv run pas replay --target cluster --set autoscaler.params.static.replicas=3
    uv run pas analyze results/*_replay_*

Any setting can be overridden without editing files: `--set key.path=value`
or `-c override.yaml`. Measurements refuse to run on battery. Grafana:
http://localhost:3000/d/pas-llm-serving · Prometheus: http://localhost:9090

## Layout

    configs/base.yaml   every setting and its default
    src/pas/            the code (map: docs/walkthrough/00-index.md)
    tests/              unit tests, one file per module, plus the docs coverage check
    scripts/stageN/     the measurement batches behind each stage's findings
    profiles/           measured startup and capacity profiles (committed)
    docs/               guide, onboarding, walkthrough, designs, figures
    data/, results/     models, traces / one folder per run (not in git)
