"""SIMULATED: how much does forecasting save as replica startup gets slower?

A forecast is worth the startup time it buys back: with replicas that start in
seconds a reactive autoscaler is barely late, with minutes it is very late. For
each startup time this fits forecasters for a horizon of startup + 10 s (the
metric and decision delay) and benchmarks KEDA, the predictive controller and
the oracle on the held-out days, then prints the cost at equal SLO attainment.

Usage:  uv run python scripts/sim/startup_sensitivity.py     (about 15 minutes)
"""

import json

from pas import forecast
from pas.config import REPO_ROOT, load_config
from pas.sim import bench
from pas.sim.report import LEVELS, equal_slo_table, load_runs

STARTUP_S = [10, 50, 120]


def main() -> None:
    families = ("[{name: KEDA, policy: keda, grid: {target_per_replica: [0.5, 0.75, 1, 1.25, 1.5, 2, 2.5, 3]}}, "
                "{name: predictive, policy: predictive, grid: {variant: [rate_length], "
                f"quantile: {load_config().forecast.quantiles}}}}}, "
                "{name: oracle, policy: oracle, grid: {target_per_replica: [1.5, 2, 3, 4]}}]")
    rows = []
    for startup in STARTUP_S:
        rows.append(one_startup(startup, families))
    print("\nSIMULATED. Replica-hours at equal SLO attainment, by replica startup time:")
    for level in (f"{x:.0%}" for x in LEVELS):
        for r in rows:
            keda, ours, oracle = (r[k][level] for k in ("KEDA", "predictive", "oracle"))
            saving = f"{1 - ours / keda:.0%} fewer" if keda and ours else "n/a"
            fmt = lambda v: f"{v:.0f}" if v else "not reached"   # noqa: E731
            print(f"  {level} SLO, startup {r['startup_s']:>3} s: KEDA {fmt(keda)}, predictive {fmt(ours)} "
                  f"({saving}), oracle {fmt(oracle)}")
    out = REPO_ROOT / "docs" / "figures" / "sim" / "startup_sensitivity.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, indent=2) + "\n")
    print(f"saved -> {out}")


def one_startup(startup: int, families: str) -> dict:
    """Fit the forecasters for this startup time, run the reduced benchmark, return its equal-SLO costs."""
    sets = [f"experiment.name=startup{startup}", f"sim.replica.startup_s={startup}",
            f"sim.replica.startup_jitter_s={startup / 10}", f"forecast.horizon_s={startup + 10}",
            f"sim.benchmark={families}"]
    cfg = load_config(sets=sets)
    print(f"\n=== startup {startup} s: fitting forecasters (horizon {cfg.forecast.horizon_s} s) ===", flush=True)
    forecast.train(cfg)
    table = equal_slo_table(load_runs(bench.benchmark(cfg, [], sets).path))
    return {"startup_s": startup, **table}


# The guard matters: the benchmark starts worker processes, which may import this file again.
if __name__ == "__main__":
    main()
