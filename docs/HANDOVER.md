# Handover: where work stopped and how to continue

Last updated 2026-11-13. Read this first in a new session, then
`docs/REPORT.md` (what was built and found) and `docs/GUIDE.md` §2 (status).

## State in one paragraph

The four course deliverables (project D12) exist and are committed: a
predictive autoscaling controller, a load forecaster using request-rate and
sequence-length features, a benchmark against CPU HPA and KEDA, and a
cost-latency analysis. The benchmark is **simulated** (replica speed measured
on this laptop, 50 s startup assumed): 14–19% fewer replica-hours than KEDA at
the same SLO attainment. The controller also runs on the real kind cluster
(`pas replay --set autoscaler.policy=predictive`); there the numbers are
"machinery only", because laptop replicas share one CPU: measured there, it
used 16% more replicas than KEDA for the same SLO attainment. Slides:
https://claude.ai/artifact/Myd5nHzbfHKm9eLmLBRQjY (source in `data/deck/`,
not in git). 310 tests pass, lint clean, walkthrough in sync.

## Machine and cluster

- WSL2 Ubuntu on Windows 11, i9-13900H, 12 GB for WSL. Repo: `~/predictive-autoscaling`.
- Kind cluster `pas` (context `kind-pas`): model server, monitoring, KEDA, metrics-server.
- **Measurements need AC power** (enforced). The laptop went onto battery once mid-session
  (2026-11-12) and a 2-hour run had to wait: check before long runs.
- Data (gitignored): model in `data/models/`, trace in `data/traces/` (plus a `.npz` cache),
  fitted forecasters in `data/forecasters/h<horizon>/`, raw results in `results/`.
  The figures and numbers the report uses are copied to `docs/figures/sim/` and `docs/figures/real/`.

## Working agreements with the user (also in CLAUDE.md and memory)

- A systems beginner who is learning: explain plainly, be honest about weak results.
- The project is presented to a professor (and matters for a recommendation letter): keep every
  claim defensible, label simulated results, state limits. "Don't over-complicate for no reason."
- Commits as the repo-local `b1gh3ro` identity, no Claude co-author line. Nothing has been pushed
  since 8a39539: pushing to `origin main` is the user's call.

## How to reproduce the results

    uv run pytest -q                                   # 310 tests, no Docker needed
    uv run pas forecast train                          # fit on days 0-39, score on days 47-60 (~90 s)
    uv run pas sim benchmark                           # SIMULATED, 59 runs, ~6 min on 12 processes
    uv run pas report results/<..._sim_benchmark> --forecast results/<..._forecast_...>
    uv run python scripts/sim/startup_sensitivity.py   # SIMULATED, ~15 min
    uv run python scripts/stage6/compare_real.py       # real cluster, ~2 h, AC power
    uv run python scripts/stage6/summarize_real.py results/*_replay_stage6

## Open items, most valuable first

1. **GPU validation (Phase 2).** Measure startup and batching with vLLM, replace `sim.replica` in
   `configs/base.yaml`, rerun the benchmark. `docs/design/phase2-gpu-checklist.md`.
2. **Compare the simulated HPA with the real one, run for run.** `policies.py` follows Kubernetes'
   documented rules (unit-tested), but its timeline has not been checked against the Stage 5
   measurement (`results/20261019-101532_reaction_stage5`). Simulate that load step and compare.
3. **Validate the simulator against the laptop** for one replica: simulate the capacity profile's
   open-loop steps and compare TTFT/TPOT. Known gap: a long prompt stalling its neighbours is not modelled.
4. **Close the gap to the oracle** (693 vs 463 replica-hours at 98%): more signals, or a lower
   target per replica for attainment above 99%.
5. **Stage 5 leftovers:** repeat the reaction-time measurement with a random load-start phase; the
   WSL clock runs ~9% fast (NOTES.md, Stage 5).
6. **A second trace** (the forecaster is fitted and tested on one service).
7. `pas analyze` handles fixed-count replays only; autoscaled ones go through `scripts/stage6/summarize_real.py`.

## Gotchas learned the hard way

- **Walkthrough sync:** after code edits, `uv run python scripts/docs_sync.py` lists chunks to fix;
  fix the code block AND the prose. For many chunks, give each page to a separate agent.
- **`pkill -f` / `pgrep -f` match their own shell** (it killed a session's command once more on
  2026-11-12). List with `ps -eo pid,comm,args | awk ...` and `kill` the pids.
- **Long runs:** start them detached (`nohup setsid sh -c '...' &`) with a log under `data/logs/`:
  a run started as a session background task died when the session paused.
- **Don't keep work in the session scratch directory:** it was wiped during a pause. `data/` is safe.
- **Scaling a trace by copying requests** makes bursts predictable (copies follow the original
  within seconds). The benchmark replays the trace unscaled for that reason.
- **scikit-learn `predict` on one row takes ~2.5 ms;** `forecast.FastTrees` is the fast path and
  reads private attributes of the fitted model (tested against `predict`; recheck after upgrades).
- **Results provenance:** `results.code_state()` is cached per process; don't change code that a
  running measurement uses.
- **Prometheus lag:** wait 2 scrape intervals before reading counters; data older than 3 days is gone.
- **Draining pods** stay Ready ~13 s and still count in KEDA's signal.
- **"Timeouts"** in results are read timeouts (300 s without data), not total deadlines.
