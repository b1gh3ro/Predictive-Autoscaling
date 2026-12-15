"""Robustness of the final comparison: more seeds, and traffic the models never saw.

  seeds    the main contenders again with random seeds 1 and 2 (seed 0 is the benchmark itself):
           the seed changes every replica's random startup time
  unseen   the same contenders on BurstGPT file 2 (days 78-91, about 6 weeks after the training
           days), with every model used unchanged

Everything here is SIMULATED.  uv run python -m autoscaler robustness   (~30 min)
"""

from __future__ import annotations

import json

from autoscaler import benchmark
from autoscaler.settings import load_settings

CONTENDERS = ["KEDA", "recent max + margin", "predictive", "predictive (live-trained)",
              "predictive MLP (live-trained)", "oracle"]


def _families(cfg):
    every = {f.name: f for f in [*cfg.benchmark.families, *cfg.ablations.families]}
    return [every[name] for name in CONTENDERS]


def run(cfg, overrides: list[str]) -> dict:
    out = {"seeds": {}, "unseen": {}}
    for seed in (1, 2):
        o = [*overrides, f"seed={seed}"]
        c = load_settings(o)
        print(f"\n=== seed {seed} ===", flush=True)
        runs = benchmark.run_benchmark(c, o, benchmark.RESULTS / "robustness" / f"seed{seed}", _families(c))
        out["seeds"][seed] = benchmark.equal_slo_table(runs)
    tr = cfg.unseen.traces[0]
    o = [*overrides, f"trace.path={tr.path}", f"forecast.test_days={tr.days}"]
    c = load_settings(o)
    print(f"\n=== {tr.name} ===", flush=True)
    runs = benchmark.run_benchmark(c, o, benchmark.RESULTS / "robustness" / "file2", _families(c))
    out["unseen"][tr.name] = benchmark.equal_slo_table(runs)
    (benchmark.RESULTS / "robustness.json").write_text(json.dumps(out, indent=2) + "\n")
    show = lambda v: f"{v:.0f}" if v is not None else "n/r"   # noqa: E731
    for group, tables in out.items():
        for key, table in tables.items():
            print(f"\n{group} {key}: replica-hours at 97 / 98 / 99%")
            for name, costs in table.items():
                print(f"  {name:32s} " + " / ".join(show(v) for v in costs.values()))
    return out
