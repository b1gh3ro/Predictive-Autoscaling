"""The command line:  uv run python -m autoscaler <command> [--set name=value ...]

  fetch-trace   download the BurstGPT trace (52 MB)
  train         fit the forecasters on days 0-39 and score them on days 47-60        (~90 s)
  simulate      SIMULATED: one policy on the test days (the policy in config.yaml, or --set policy.name=...)
  benchmark     SIMULATED: every policy across its knob, then the table and charts   (~6 min)
  report        the table and charts again, from the saved benchmark
  sensitivity   SIMULATED: the benchmark for replicas that start in 10, 50 and 120 s (~15 min)
  demo          REAL: run a policy on the Kubernetes cluster for a few minutes       (see kubernetes/README.md)
"""

from __future__ import annotations

import argparse
import json

from autoscaler.settings import load_settings

SENSITIVITY_STARTUPS_S = [10, 50, 120]


def cmd_train(cfg, args) -> None:
    from autoscaler import benchmark, forecaster

    print(f"fitting on trace days {cfg.forecast.train_days}, scoring on days {cfg.forecast.test_days} ...")
    report = forecaster.train(cfg)
    benchmark.RESULTS.mkdir(exist_ok=True)
    (benchmark.RESULTS / "forecast_report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(f"report -> {benchmark.RESULTS / 'forecast_report.json'}")


def cmd_simulate(cfg, args) -> None:
    from autoscaler import benchmark

    result = benchmark.simulate(cfg)
    print("SIMULATED (replica speed measured on our server; startup time assumed)")
    print(benchmark.summary_line(cfg.policy.name, result.summary))


def cmd_benchmark(cfg, args) -> None:
    from autoscaler import benchmark

    benchmark.run_benchmark(cfg, args.set, benchmark.RESULTS / "benchmark")
    benchmark.write_report()


def cmd_report(cfg, args) -> None:
    from autoscaler import benchmark

    benchmark.write_report()


def cmd_sensitivity(cfg, args) -> None:
    """Does forecasting matter more when replicas start more slowly? For each startup time:
    refit the forecasters for a horizon of startup + 10 s, then benchmark KEDA, our controller
    and the oracle."""
    from autoscaler import benchmark, forecaster

    wanted = {"KEDA", "predictive", "oracle"}
    families = [f for f in cfg.benchmark.families if f.name in wanted]
    rows = []
    for startup in SENSITIVITY_STARTUPS_S:
        overrides = [*args.set, f"replica.startup_s={startup}", f"replica.startup_jitter_s={startup / 10}",
                     f"forecast.horizon_s={startup + 10}"]
        cfg_s = load_settings(overrides)
        print(f"\n=== replicas that start in {startup} s (forecast horizon {cfg_s.forecast.horizon_s} s) ===", flush=True)
        forecaster.train(cfg_s)
        runs = benchmark.run_benchmark(cfg_s, overrides, benchmark.RESULTS / "sensitivity" / f"startup{startup}", families)
        rows.append({"startup_s": startup, **benchmark.equal_slo_table(runs)})
    (benchmark.RESULTS / "sensitivity.json").write_text(json.dumps(rows, indent=2) + "\n")
    print("\nSIMULATED. Replica-hours at equal SLO attainment, by replica startup time:")
    show = lambda v: f"{v:.0f}" if v is not None else "not reached"   # noqa: E731
    for level in (f"{x:.0%}" for x in benchmark.LEVELS):
        for r in rows:
            keda, ours, oracle = (r[name][level] for name in ("KEDA", "predictive", "oracle"))
            saving = f"{1 - ours / keda:.0%} fewer" if keda and ours else "n/a"
            print(f"  {level} in SLO, startup {r['startup_s']:>3} s: KEDA {show(keda)}, predictive {show(ours)} "
                  f"({saving}), oracle {show(oracle)}")


def cmd_fetch_trace(cfg, args) -> None:
    from autoscaler.trace import fetch_trace

    fetch_trace(cfg)


def cmd_demo(cfg, args) -> None:
    from autoscaler import cluster

    cluster.demo(cfg, minutes=args.minutes, load=args.load)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m autoscaler", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    commands = {"fetch-trace": cmd_fetch_trace, "train": cmd_train, "simulate": cmd_simulate,
                "benchmark": cmd_benchmark, "report": cmd_report, "sensitivity": cmd_sensitivity, "demo": cmd_demo}
    for name, fn in commands.items():
        p = sub.add_parser(name)
        p.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                       help="change one setting of config.yaml for this run, e.g. --set policy.name=keda")
        p.set_defaults(fn=fn)
        if name == "demo":
            p.add_argument("--minutes", type=float, default=6, help="how long to send traffic")
            p.add_argument("--load", type=float, default=0.2, help="share of the trace's requests to send")
    args = parser.parse_args()
    args.fn(load_settings(args.set), args)


if __name__ == "__main__":
    # The guard matters: the benchmark starts worker processes, which import this file again.
    main()
