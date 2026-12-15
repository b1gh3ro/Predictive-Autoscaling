"""The command line:  uv run python -m autoscaler <command> [--set name=value ...]

  fetch-trace   download the BurstGPT trace (52 MB)
  train         fit the forecasters on days 0-39 and score them on days 47-60        (~90 s)
  simulate      SIMULATED: one policy on the test days (the policy in config.yaml, or --set policy.name=...)
  benchmark     SIMULATED: every policy across its knob, then the table and charts   (~6 min)
  report        the table and charts again, from the saved benchmark
  sensitivity   SIMULATED: the benchmark for replicas that start in 10, 50 and 120 s (~15 min)
  unseen        SIMULATED: the trained models, unchanged, on two later traffic files (~20 min)
  ablations     SIMULATED: KEDA with other scale-down waits; ours with KEDA's wait  (~5 min)
  compare-models  the forecast from linear, MLP and LSTM models against ours (needs: uv sync --extra deep)
  train-live    SIMULATED: refit the forecasters on the inputs the controller really sees (after train)
  train-mlp     the same, with a small neural network instead of trees (needs: uv sync --extra deep)
  robustness    SIMULATED: the final contenders with two more seeds and on unseen traffic (~30 min)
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


def cmd_unseen(cfg, args) -> None:
    """Does the result hold on traffic the project never looked at? The forecasters fitted on
    file 1 (days 0-39) are used unchanged on two later files of the trace: first their accuracy,
    then the benchmark of KEDA, CPU HPA, our controller and the oracle."""
    import pickle
    import urllib.request

    import numpy as np

    from autoscaler import benchmark, forecaster
    from autoscaler.policies import build_policy

    q = cfg.policy.predictive.quantile
    families = [f for f in cfg.benchmark.families if f.name in cfg.unseen.families]
    rows = []
    for tr in cfg.unseen.traces:
        path = forecaster.ROOT / tr.path
        if not path.exists():
            print(f"downloading {tr.url} ...", flush=True)
            urllib.request.urlretrieve(tr.url, path)
        overrides = [*args.set, f"trace.path={tr.path}", f"forecast.test_days={tr.days}"]
        cfg_t = load_settings(overrides)
        print(f"\n=== {tr.name} ===", flush=True)
        # 1. Forecast accuracy, with the saved models (nothing is refitted).
        build_policy(cfg_t)                                   # fails loudly if the models are missing
        accuracy = {}
        for fs in forecaster.FEATURE_SETS:
            x, now, y = forecaster.dataset(cfg_t, tr.days, fs)
            busy = (now > 0) | (y > 0)
            model = pickle.loads(forecaster.model_path(cfg_t, fs, q).read_bytes())["model"]   # our own file
            predicted = (now + 1) * np.exp(model.predict(x)) - 1
            accuracy[fs] = forecaster.score(y[busy], predicted[busy], q)
        accuracy["reactive"] = forecaster.score(y[busy], now[busy], q)      # "the next minute = now"
        print(f"  forecast (q={q:g}) high enough: {accuracy['rate_length']['coverage']:.0%} of the time; "
              f"'next minute = now' high enough: {accuracy['reactive']['coverage']:.0%}", flush=True)
        # 2. The benchmark on these days.
        runs = benchmark.run_benchmark(cfg_t, overrides, benchmark.RESULTS / "unseen" / tr.path.split("/")[-1][:-4],
                                       families)
        rows.append({"trace": tr.name, "days": tr.days, "requests": runs[0]["requests"], "accuracy": accuracy,
                     **benchmark.equal_slo_table(runs)})
    (benchmark.RESULTS / "unseen.json").write_text(json.dumps(rows, indent=2) + "\n")
    print("\nSIMULATED. Replica-hours at equal SLO attainment, on traffic the models never saw:")
    show = lambda v: f"{v:.0f}" if v is not None else "not reached"   # noqa: E731
    for r in rows:
        for level in (f"{x:.0%}" for x in benchmark.LEVELS):
            keda, ours = r["KEDA"][level], r["predictive"][level]
            saving = f"{1 - ours / keda:.0%} fewer" if keda and ours else "n/a"
            print(f"  {r['trace']}, {level} in SLO: KEDA {show(keda)}, CPU HPA {show(r['CPU HPA'][level])}, "
                  f"predictive {show(ours)} ({saving}), oracle {show(r['oracle'][level])}")


def cmd_ablations(cfg, args) -> None:
    """Questions a reviewer asks, answered by runs: would KEDA do as well with a better-tuned
    scale-down wait, and how much of our saving is the forecast rather than the shorter wait?
    Same test days and method as the benchmark; the benchmark's own rows are reused, not rerun."""
    from autoscaler import benchmark

    runs = benchmark.run_benchmark(cfg, args.set, benchmark.RESULTS / "ablations", cfg.ablations.families)
    table = benchmark.equal_slo_table(benchmark.load_runs(benchmark.RESULTS / "benchmark") + runs)
    (benchmark.RESULTS / "ablations.json").write_text(json.dumps(table, indent=2) + "\n")
    show = lambda v: f"{v:.0f}" if v is not None else "not reached"   # noqa: E731
    print("\nSIMULATED. Replica-hours at equal SLO attainment (97% / 98% / 99%):")
    for name, costs in table.items():
        print(f"  {name:28s} " + " / ".join(show(v) for v in costs.values()))


def cmd_compare_models(cfg, args) -> None:
    from autoscaler import benchmark, model_comparison

    model_comparison.run(cfg, benchmark.RESULTS)


def cmd_train_live(cfg, args) -> None:
    from autoscaler import live_training

    live_training.train(cfg, args.set)


def cmd_train_mlp(cfg, args) -> None:
    from autoscaler import mlp_forecaster

    mlp_forecaster.train(cfg, args.set)


def cmd_robustness(cfg, args) -> None:
    from autoscaler import robustness

    robustness.run(cfg, args.set)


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
                "benchmark": cmd_benchmark, "report": cmd_report, "sensitivity": cmd_sensitivity, "unseen": cmd_unseen, "ablations": cmd_ablations, "compare-models": cmd_compare_models, "train-live": cmd_train_live, "train-mlp": cmd_train_mlp, "robustness": cmd_robustness, "demo": cmd_demo}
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
