# Working on this repo

## Orientation
- **New session? Read `docs/HANDOVER.md` first:** current state, Stage 5 next steps, gotchas.
- Research testbed for elastic LLM serving: measure where GPU-hours are wasted and where SLO violations come from when LLM servers are autoscaled. Read `docs/GUIDE.md` (goals, status, findings, laptop limits), then `docs/ONBOARDING.md` (code map, rules, recipes), then `NOTES.md` (lab notebook; key findings at the top, every measurement with conditions).
- Plan: Phase 1 (laptop testbed, stages 1–7) → simulator with GPU-like replicas (pulled forward, after Stage 5) → Phase 2 (GPUs, vLLM; calibrate the simulator) → Phase 3 (workloads, baselines) → Phase 4 (waste decomposition study). Current status is in `docs/GUIDE.md` §2; keep that table updated. Simulated results are always labelled as simulated.
- Every line of code is explained in `docs/walkthrough/` (start at `00-index.md`).

## How to work with the user
- The user is learning systems work. Explain concepts in code comments and in replies. Be honest about weak or noisy results, and say when a measurement contradicts a paper (that's a finding).
- Work one stage at a time. At the end of each stage, report what was built, how to run it, what to check, and what to understand, then stop until the user confirms.
- Flag design choices that matter for the later architectural change (scale-down: victim selection, drain/replay/migrate).

## Engineering rules
- Real model servers only, never mocks, for measurements. Pin images and models; save the resolved config with every result.
- DRY, one source of truth per fact (table in `docs/walkthrough/00-index.md`): every setting that can change a result lives only in `configs/base.yaml` (the pydantic schema has types and constraints only; purely operational waits, such as how long to wait for a rollout, are named defaults in `deploy/ops.py`); policies and their settings only in `pas.plugins` (`POLICIES`, read with `plugins.params`); server-specific metric names only in `backend.metric_map`; launch settings only in `container_spec()`; replica preparation through `pas.deploy.ops.prepare_replicas`, scripts that change the cluster wrapped in `ops.measurement_session`; shell commands through `pas.util.run`; polling through `pas.util.wait_until`; Prometheus access through `pas.prom.Prometheus`; user-facing errors are `PasError`.
- Fail loudly: every settings block gets a strict schema (`extra="forbid"`), like backend `Params` and the policy schemas in `plugins.py`.
- Measurement hygiene: laptop plugged in ("Best performance" power mode); wait 2 scrape intervals before reading Prometheus counters; repeat measurements and report spread.
- Never run state-changing kubectl/kind/helm commands against any context other than `kind-pas` (always pass `--context`).

## After changing code
1. `uv run pytest -q` (unit tests need no Docker).
2. `uv run python scripts/docs_sync.py`, then update the walkthrough chunks it lists (code block and explanation); repeat until it lists nothing. `tests/test_docs_walkthrough.py` enforces full, ordered, correctly numbered coverage.
3. Record findings in `NOTES.md`; update `docs/GUIDE.md` if status, architecture, or findings changed.
4. Lint: `uvx ruff check --select E,F,B,SIM,UP --ignore E501,UP007 src scripts tests`.

## Git
- Commit as the repo-local identity (`b1gh3ro`); do not add a Claude co-author line. Remote: `origin` = github.com/b1gh3ro/Predictive-Autoscaling, branch `main`.

## Commands
- `uv run pas --help`; `uv run pas cluster up|status|render|down`; `uv run pas serve|smoke|stop`.
