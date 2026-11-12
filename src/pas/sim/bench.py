"""`pas sim run` and `pas sim benchmark`: simulate policies on the held-out days of the trace.

The benchmark answers "which policy is better" the only fair way: every
policy has a knob that buys latency with replicas (KEDA's target per replica,
the forecaster's quantile, ...), so each policy family is run across its knob
(`sim.benchmark` in configs/base.yaml) and the families are compared as
CURVES of cost against SLO violations. One policy beats another when its
curve lies below and to the left: fewer replica-hours at the same violations.

All of it is simulated (sim/engine.py); the results folder kind is "sim".
"""

from __future__ import annotations

import itertools
from concurrent.futures import ProcessPoolExecutor

import numpy as np

from pas.config import Config, load_config
from pas.forecast import DAY_S
from pas.plugins import params
from pas.policies import build_policy
from pas.results import RunDir
from pas.sim.engine import SimResult, Simulation
from pas.trace import load_workload


def simulate(cfg: Config) -> SimResult:
    """The configured policy on forecast.test_days. A static policy starts with its replicas ready."""
    first, last = cfg.forecast.test_days
    workload = load_workload(cfg, first * DAY_S, (last - first) * DAY_S)
    initial = params(cfg, "autoscaler").replicas if cfg.autoscaler.policy == "static" else None
    return Simulation(cfg, build_policy(cfg), workload, initial).run()


def _line(label: str, s: dict) -> str:
    return (f"{label:55s} SLO {s['slo_attainment']:7.2%}  p99 TTFT {s['ttft_s']['p99']:6.1f} s  "
            f"{s['replica_hours']:7.1f} replica-h  (mean {s['mean_replicas']:.2f}, peak {s['peak_replicas']})")


def _timeline_arrays(result: SimResult) -> dict[str, np.ndarray]:
    """The replica timeline in compact types (a fortnight at 5 s is 240,000 samples per series)."""
    return {k: v.astype(np.float32 if k == "t" else np.int32) for k, v in result.timeline.items()}


def run(cfg: Config) -> RunDir:
    """`pas sim run`: one simulation of the configured policy."""
    out = RunDir(cfg, "sim")
    result = simulate(cfg)
    out.write_json("summary.json", result.summary)
    np.savez_compressed(out.path / "timeline.npz", **_timeline_arrays(result))
    print("SIMULATED (replica speed measured on the laptop; startup time and independent replicas assumed)")
    print(_line(cfg.autoscaler.policy, result.summary))
    print(f"results -> {out.path}")
    return out


def _one(job: tuple[list[str], list[str], str, str | None, str, dict]) -> tuple[dict, dict]:
    """One benchmark point, in a worker process: (row for runs.jsonl, timeline arrays)."""
    files, sets, family, role, policy, settings = job
    overrides = [f"autoscaler.policy={policy}"] + [f"autoscaler.params.{policy}.{k}={v}" for k, v in settings.items()]
    result = simulate(load_config(files, [*sets, *overrides]))
    return {"family": family, "role": role, "policy": policy, "settings": settings, **result.summary}, _timeline_arrays(result)


def benchmark(cfg: Config, files: list[str], sets: list[str]) -> RunDir:
    """`pas sim benchmark`: every family of sim.benchmark across its grid, in parallel."""
    out = RunDir(cfg, "sim")
    jobs = [(files, sets, fam.name, fam.role, fam.policy, dict(zip(fam.grid, values, strict=True)))
            for fam in cfg.sim.benchmark for values in itertools.product(*fam.grid.values())]
    print(f"SIMULATED benchmark: {len(jobs)} simulations of trace days {cfg.forecast.test_days} -> {out.path}")
    with ProcessPoolExecutor(cfg.sim.workers) as pool:
        for i, (row, timeline) in enumerate(pool.map(_one, jobs)):
            out.append_jsonl("runs.jsonl", {"run": i, **row})
            np.savez_compressed(out.path / f"timeline_{i:03d}.npz", **timeline)
            print(_line(f"{row['family']}  {row['settings']}", row), flush=True)
    return out
