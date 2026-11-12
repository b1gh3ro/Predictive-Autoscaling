"""`pas`: the command line for the elastic LLM serving testbed.

Every command takes `-c FILE` (override files, repeatable) and
`--set key.path=value` (repeatable): the same config system as experiments.
`--target local` (default) talks to the `pas serve` container; `--target
cluster` talks to the Kubernetes Service. `pas <command> --help` for details.
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pydantic

from pas.backends import get_backend
from pas.backends.base import POD_NAME_VAR, Metric
from pas.client import single_connection_client, stream_completion
from pas.config import REPO_ROOT, Config, dump_config, load_config, server_url
from pas.metrics import parse_prometheus_text
from pas.stats import fmt_summary
from pas.util import PasError, download, run, wait_until

CONTAINER = "pas-local"   # name of the single local `pas serve` container


# ---------------------------------------------------------------- config and downloads

def cmd_config(cfg: Config, args) -> None:
    print(dump_config(cfg), end="")


def _fetch(url: str, path: Path) -> None:
    if path.exists():
        print(f"already present: {path} ({path.stat().st_size / 1e6:.0f} MB)")
    else:
        download(url, path)


def cmd_fetch_model(cfg: Config, args) -> None:
    _fetch(f"https://huggingface.co/{cfg.model.hf_repo}/resolve/main/{cfg.model.file}", cfg.model.local_path)


def cmd_fetch_trace(cfg: Config, args) -> None:
    _fetch(cfg.trace.url, REPO_ROOT / cfg.trace.path)


# ---------------------------------------------------------------- one local replica

def _remove_local() -> None:
    run(["docker", "rm", "-f", CONTAINER], echo=False, capture=True, check=False)


def cmd_serve(cfg: Config, args) -> None:
    spec = get_backend(cfg).container_spec()
    model_path = cfg.model.require_local_path()
    _remove_local()   # replace any previous one
    cmd = [
        "docker", "run", "-d", "--name", CONTAINER,
        "-p", f"{cfg.backend.local_host_port}:{spec.port}",
        # Same CPU budget the Kubernetes pod gets, so local and cluster numbers are comparable.
        f"--cpus={cfg.hardware.cpus_per_replica:g}",
        # Optionally pin to specific CPUs, e.g. to compare performance and efficiency cores.
        *([f"--cpuset-cpus={cfg.hardware.cpuset}"] if cfg.hardware.cpuset else []),
        "-v", f"{model_path.parent}:{spec.model_mount}:ro",
        *[f"-e{k}={v}" for k, v in spec.env.items()],
        spec.image,
        # "$(POD_NAME)" in args is expanded by Kubernetes in a pod; do it here for docker.
        *(a.replace(f"$({POD_NAME_VAR})", CONTAINER) for a in spec.args),
    ]
    t0 = time.perf_counter()
    run(cmd, capture=True)   # echo the command; hide the container id docker prints
    t_started = time.perf_counter() - t0
    # Poll the health endpoint: "container started" vs "model ready to serve".
    url = server_url(cfg, "local")
    health = url + spec.health_path
    # A connection error just means the server isn't listening yet.
    if not wait_until(lambda: httpx.get(health, timeout=1).status_code == 200,
                      timeout_s=args.timeout, interval_s=0.1, retry_on=(httpx.HTTPError,)):
        raise PasError(f"server did not become ready in {args.timeout:g}s; see: docker logs {CONTAINER}")
    print(f"container started in {t_started:.2f}s, ready (health 200) after {time.perf_counter() - t0:.2f}s")
    print(f"serving at {url}  (metrics: {url}{spec.metrics_path})")


def cmd_stop(cfg: Config, args) -> None:
    _remove_local()
    print(f"removed {CONTAINER}")


async def _smoke(cfg: Config, args) -> None:
    backend = get_backend(cfg)
    spec = backend.container_spec()
    base = server_url(cfg, args.target)
    # One connection for all three calls, so metrics-before, the request and
    # metrics-after reach the same pod (kube-proxy picks a pod per connection).
    async with single_connection_client(cfg.experiment.request_timeout_s) as client:
        before = parse_prometheus_text((await client.get(base + spec.metrics_path)).text)
        res = await stream_completion(client, base, backend, args.prompt, args.max_tokens)
        after = parse_prometheus_text((await client.get(base + spec.metrics_path)).text)

    if not res.ok:
        raise PasError(f"request FAILED: {res.error}")
    # Printed after the request finishes, so terminal output can't affect the timing.
    print(f"--- prompt ---\n{args.prompt}\n")
    print(f"--- response ---\n{res.text.strip()}\n")
    print("--- request (client-side timing) ---")
    print(f"prompt tokens     : {res.prompt_tokens}")
    print(f"completion tokens : {res.completion_tokens} (asked {args.max_tokens}, finish_reason={res.finish_reason})")
    print(f"token chunks seen : {len(res.chunk_times_s)}")
    print(f"TTFT              : {res.ttft_s * 1000:.1f} ms")
    if res.tpot_s is not None:
        print(f"TPOT              : {res.tpot_s * 1000:.1f} ms  (= {1 / res.tpot_s:.1f} tok/s for this one stream)")
    print(f"end-to-end        : {res.e2e_s * 1000:.1f} ms")

    print("\n--- canonical metrics (server-side, after the request) ---")
    canon_before, canon_after = backend.canonical_metrics(before), backend.canonical_metrics(after)
    for m, v in canon_after.items():
        kind = f"counter, +{v - canon_before.get(m, 0.0):g}" if m.is_counter else "gauge"
        print(f"{m:26s}= {v:g}   ({kind})")
    missing = [m.value for m in Metric if m not in backend.metric_map]
    if missing:
        print(f"not exposed by {backend.name}: {', '.join(missing)}")

    # Sanity checks. These turn silent measurement bugs into loud failures.
    problems = []
    if res.completion_tokens != args.max_tokens:
        problems.append("output length not forced (ignore_eos not honored?)")
    gen = Metric.GENERATION_TOKENS_TOTAL
    gen_delta = canon_after.get(gen, 0) - canon_before.get(gen, 0)
    if gen_delta != res.completion_tokens:
        problems.append(f"server counted {gen_delta:g} generated tokens, client saw {res.completion_tokens}")
    if problems:
        raise PasError("checks FAILED: " + "; ".join(problems))
    print("\nchecks: OK")


def cmd_smoke(cfg: Config, args) -> None:
    asyncio.run(_smoke(cfg, args))


# ---------------------------------------------------------------- cluster, measurements, analysis
# Imports inside these functions are deliberate: they load Kubernetes tooling,
# measurement code or matplotlib only for the commands that need them, so
# `pas config` or `pas smoke` stay fast.

def cmd_cluster(cfg: Config, args) -> None:
    from pas.deploy import cluster

    if args.action == "render":
        print(cluster.render(cfg))
    else:
        getattr(cluster, args.action)(cfg)   # up / down / status


def cmd_profile(cfg: Config, args) -> None:
    from pas.profiling import capacity, reaction, startup

    if args.what == "startup":
        startup.profile_startup(cfg)
    elif args.what == "reaction":
        reaction.profile_reaction(cfg)
    else:
        capacity.profile_capacity(cfg, args.target)


def cmd_trace(cfg: Config, args) -> None:
    from pas.trace import describe, load_trace

    d = describe(cfg, load_trace(cfg))
    if not d["requests"]:
        print(f"no requests in this window ({d['replay_duration_s']:g} s)")
        return
    print(f"requests          {d['requests']} over {d['replay_duration_s']:g} s of replay")
    print(f"rate              mean {d['mean_rate_per_s']:.2f} req/s, peak {d['peak_rate_per_s_10s']:.1f} req/s (10 s)")
    print(f"burstiness        inter-arrival CV {d['interarrival_cv']:.1f} (Poisson = 1)")
    print(f"prompt tokens     {fmt_summary(d['input_tokens'], unit='')}   ({d['clamped_input']} clamped)")
    print(f"output tokens     {fmt_summary(d['output_tokens'], unit='')}   ({d['clamped_output']} clamped)")


def cmd_replay(cfg: Config, args) -> None:
    from pas.replay import replay

    replay(cfg, args.target, check=args.session_check)


def cmd_forecast(cfg: Config, args) -> None:
    from pas import forecast
    from pas.results import RunDir

    out = RunDir(cfg, "forecast")
    print(f"fitting forecasters on trace days {cfg.forecast.train_days}, scoring on days {cfg.forecast.test_days} ...")
    out.write_json("report.json", forecast.train(cfg))
    print(f"report -> {out.path}")


def cmd_sim(cfg: Config, args) -> None:
    from pas.sim import bench

    if args.action == "run":
        bench.run(cfg)
    else:
        bench.benchmark(cfg, args.config, args.set)


# The benchmark families the report's charts show, by role (names as in sim.benchmark).
REPORT_FAMILIES = {"cpu": "CPU HPA", "keda": "KEDA (300 s scale-down window)", "ewma": "EWMA-UCB",
                   "ours": "predictive (rate + length)", "ours_rate": "predictive (rate)"}


def cmd_report(cfg: Config, args) -> None:
    from pas.sim.report import report

    report(Path(args.benchmark), Path(args.forecast) if args.forecast else None, REPORT_FAMILIES)


def cmd_analyze(cfg: Config, args) -> None:
    from pas.analysis import analyze

    analyze(cfg, [Path(p) for p in args.runs])


# ---------------------------------------------------------------- argument parsing

def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-c", "--config", action="append", default=[], help="override YAML file (repeatable)")
    common.add_argument("--set", action="append", default=[], help="override one value: key.path=value (repeatable)")
    common.add_argument("--target", choices=["local", "cluster"], default="local",
                        help="which model server to talk to: the `pas serve` container or the Kubernetes Service")

    p = argparse.ArgumentParser(prog="pas", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def command(name: str, fn, help: str, choices: tuple[str, str, list[str]] | None = None):
        """Register one subcommand. `choices` = (argument name, its help, allowed values) for grouped commands."""
        sp = sub.add_parser(name, parents=[common], help=help, description=help)
        if choices:
            dest, choice_help, values = choices
            sp.add_argument(dest, choices=values, help=choice_help)
        sp.set_defaults(fn=fn)
        return sp

    command("config", cmd_config, "print the fully resolved config (base + overrides)")
    command("fetch-model", cmd_fetch_model, "download the model weights if missing")
    command("fetch-trace", cmd_fetch_trace, "download the configured trace (BurstGPT, 52 MB) if missing")
    command("serve", cmd_serve, "run one model-server replica in Docker and time its startup").add_argument(
        "--timeout", type=float, default=120, help="seconds to wait for the model to load")
    command("stop", cmd_stop, "remove the local replica")
    sm = command("smoke", cmd_smoke, "send one request; print latency and check the server's metrics")
    sm.add_argument("--prompt", default="Explain in one paragraph why the sky is blue.")
    sm.add_argument("--max-tokens", type=int, default=64)
    command("cluster", cmd_cluster, "local Kubernetes: create/update, inspect, print generated YAML, delete",
            ("action", "what to do", ["up", "status", "render", "down"]))
    command("profile", cmd_profile, "measure replica startup phases, one replica's capacity under load, "
            "or how fast Kubernetes' autoscalers react", ("what", "which measurement", ["startup", "capacity", "reaction"]))
    command("trace", cmd_trace, "describe the configured trace window (rate, burstiness, lengths)",
            ("action", "what to do", ["stats"]))
    command("replay", cmd_replay, "replay the trace window against the configured replica count").add_argument(
        "--session-check", action="store_true",
        help="first re-measure the profile's reference point and save it with the results (~2 min)")
    command("forecast", cmd_forecast, "fit the load forecasters on the training days and score them on held-out days",
            ("action", "what to do", ["train"]))
    command("sim", cmd_sim, "SIMULATE the configured policy, or the whole benchmark, on the held-out days of the trace",
            ("action", "what to do", ["run", "benchmark"]))
    rp = command("report", cmd_report, "equal-SLO cost table and charts from a `pas sim benchmark` results folder")
    rp.add_argument("benchmark", help="results folder of `pas sim benchmark`")
    rp.add_argument("--forecast", help="results folder of `pas forecast train` (adds the forecast-error chart)")
    command("analyze", cmd_analyze, "tables and charts comparing finished replays").add_argument(
        "runs", nargs="+", help="replay results folders, e.g. results/*_replay_stage4")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        cfg = load_config(args.config, args.set)
        args.fn(cfg, args)
    except PasError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except pydantic.ValidationError as e:
        print(f"invalid config:\n{e}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as e:
        # A command run through util.run failed. Show what failed, and its
        # error output when it was captured.
        print(f"error: command failed (exit {e.returncode}): {' '.join(e.cmd)}", file=sys.stderr)
        if e.stderr:
            print(e.stderr.strip()[-2000:], file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
