# The command line, the cluster, and operating the replicas

This page covers the `pas` command (`cli.py`), the code that builds and deletes the kind cluster
(`deploy/cluster.py`), the operations experiments run on the replicas once the cluster exists
(`deploy/ops.py`), and two long-running kubectl helpers that look at individual pods
(`deploy/kube.py`). Read them in that order; if you only read one part, read `ops.prepare_replicas`
and `ops.measurement_session`, the two entry points every experiment uses.

## `src/pas/cli.py`

**What it's for.** This is what runs when you type `uv run pas ...` (`pyproject.toml` maps `pas` to
`main`). It parses the command line, loads the config once, and calls one `cmd_*` function. The
Stage 1 workflow (download the model, run one replica in Docker, send one checked request) lives here
in full; every other command is a thin doorway into a library module.

### Lines 1–29: Docstring, imports, the local container's name

```python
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
```

The docstring doubles as `pas --help` text (`_parser` passes `__doc__`). `CONTAINER` is a fixed name so
`serve`, `stop` and `docker logs` all find the same container.

### Lines 32–50: `config`, `fetch-model`, `fetch-trace`

```python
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
```

- `pas config` prints the merged config: the quickest way to check what an override really changed.
- `_fetch` skips files already on disk. It does not verify size or checksum, so a half-finished
  download from an interrupted run would be kept; delete the file to re-fetch.

### Lines 53–92: `serve` and `stop`: one replica in Docker

```python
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
```

- The container comes from `backend.container_spec()`, the same spec the Kubernetes Deployment uses,
  so the local replica and a cluster replica run the same command line.
- `--cpus` matches the pod's CPU limit, so local and cluster numbers are comparable. `--cpuset-cpus`
  was meant to compare performance and efficiency cores; under WSL2 Linux cannot tell them apart, so
  it does not reliably pick one kind (NOTES.md, Stage 3).
- Two times are printed: "container started" (Docker's part) and "health 200" (model loaded). That
  split was the first look at startup cost; Stage 3 measures it properly ([06-profilers.md](06-profilers.md)).
- `wait_until` counts connection errors as "not ready yet". On timeout the container is left running
  so you can read its logs.

### Lines 95–118: `smoke`: one request, timed

```python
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
```

- All three calls share one connection. Through the Service, kube-proxy picks a pod per connection,
  so separate connections could read metrics from one pod and send the request to another (NOTES.md, Stage 2).
- Nothing is printed until the request is done, so terminal output cannot slow down the timing.
- [TTFT, TPOT, E2E](00-index.md#concepts-explained-once-here-pages-link-back) come from the client's
  own clock, in `client.py`.

### Lines 120–143: `smoke`, continued: server metrics and sanity checks

```python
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
```

- Metrics are shown by their canonical names (`backend.canonical_metrics`), so the same output works
  for llama.cpp now and vLLM later. Counters show their change during the request; gauges their value.
- The two checks turn silent measurement bugs into failures: the output length must be exactly
  `max_tokens` (`ignore_eos` honoured, NOTES.md, Stage 1), and the server's generated-token counter must
  have grown by what the client received. The second check assumes nobody else is using that replica.
- `smoke` reads `/metrics` straight from the server, not through Prometheus, so it does not suffer the
  scrape lag described in NOTES.md ("Prometheus lag").

### Lines 146–188: Cluster, profiling, trace and replay commands

```python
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
```

- Each function imports its module inside the function (the comment says why). They only translate
  arguments; the real work is in `deploy/cluster.py` (below) and the measurement pages.
- `cmd_cluster` uses `getattr` so the action name is the function name: `up`, `status`, `down`.
- `cmd_profile` picks one of three measurements: `startup` and `capacity` (Stage 3), and `reaction` (Stage 5: how fast Kubernetes' autoscalers add and remove replicas, `profiling/reaction.py`).
- `cmd_replay` replays the trace window under whatever `autoscaler.policy` the config names: a fixed count, one of Kubernetes' autoscalers, or our controller (`replay.py`, page 7).

### Lines 191–219: Forecast, simulation, report and analysis commands

```python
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


def cmd_report(cfg: Config, args) -> None:
    from pas.sim.report import report

    report(Path(args.benchmark), Path(args.forecast) if args.forecast else None)


def cmd_analyze(cfg: Config, args) -> None:
    from pas.analysis import analyze

    analyze(cfg, [Path(p) for p in args.runs])
```

These commands touch neither Docker nor the cluster: they work on the trace file and on results folders.

- `pas forecast train` fits the load forecasters on `forecast.train_days` and scores them on `forecast.test_days` (`forecast.train`, page 12). The fitted models go to `forecast.models_dir`; the scores go to `report.json` in a results folder of kind `forecast`. Creating a `RunDir` first means the folder also holds the resolved config and code version, like every measurement, so one can tell later which settings produced a set of models.
- `pas sim run` simulates the one policy the config names; `pas sim benchmark` simulates every family of `sim.benchmark` across its grid (`sim/bench.py`, page 12). The benchmark is handed the raw `-c` files and `--set` expressions (`args.config`, `args.set`) and not only `cfg`: each simulation runs in a separate worker process that builds its own config from those same overrides plus the settings of its grid point, through `load_config`, so every grid point is validated like a config typed by hand.
- `pas report FOLDER` prints the cost of each family at equal SLO attainment and writes the table and charts into the benchmark's folder (`sim/report.py`, page 12). With `--forecast FOLDER` it adds a chart of the forecasters' errors from that folder's `report.json`. `cfg` is not used: a report describes finished results, whose own config is saved with them. That includes which family is drawn as what: each family's `role` is set in `sim.benchmark` in `configs/base.yaml`, the benchmark writes it into every row of its results, and the report reads it from there. So this command passes no family names, and renaming a family in the config cannot break the charts.
- `pas analyze` is the counterpart for real replays (`analysis.py`, page 7).

### Lines 222–270: The argument parser

```python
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
    command("replay", cmd_replay, "replay the trace window under the configured autoscaling policy").add_argument(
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
```

- `common` holds the flags every command accepts, attached through `parents=[common]`. `-c` and `--set`
  feed `load_config`, the same override system experiment scripts use. `--target` is accepted
  everywhere but only read by `smoke`, `profile capacity` and `replay`.
- `command()` registers one subcommand and stores its function in `fn`; `main` then calls `args.fn`
  without a lookup table.
- `forecast` and `sim` are grouped commands like `cluster`: a required word after the command name picks the action. `forecast` has only `train` today; the action word leaves room for others without changing how the command is typed.
- `report` takes the benchmark's results folder as a positional argument and the forecast folder as an optional flag, because the report can be made without it.
- The help text of `sim` says SIMULATE in capitals, following the project rule that simulated results are always labelled as such.
- The help text of `replay` says "under the configured autoscaling policy": a fixed replica count is one such policy (`static`), next to Kubernetes' autoscalers and our controller.
- The flag defaults here (`--timeout 120`, the smoke prompt, `--max-tokens 64`) are command-line
  conveniences, not experiment settings, so they are not in `configs/base.yaml`.

### Lines 273–295: `main`: one place that turns expected failures into one-line errors

```python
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
```

- Three kinds of failure get a short message and exit status 1: a `PasError` (an expected problem), an
  invalid config, and a failed shell command (with the tail of its stderr). The last two printed long
  tracebacks before (NOTES.md, Stage 2, "bugs found while documenting").
- Anything else is a bug and keeps its full traceback on purpose.
- `main` returns a status instead of exiting, so tests can call `main([...])` directly.

## `src/pas/deploy/cluster.py`

**What it's for.** It implements `pas cluster up|status|render|down`: create the kind cluster, load
the model-server image into it, install the monitoring stack with Helm, apply the model-server
objects, and wait until Prometheus records them. It runs once per working session (Stage 2). Everything
an experiment does to the replicas afterwards is in `ops.py`.

### Lines 1–42: Docstring, imports, the Helm repositories

```python
"""Create, inspect and delete the local kind cluster (`pas cluster up|status|render|down`).

Working with the replicas once the cluster exists (scale, wait, prepare for a
measurement) is in ops.py.

`pas cluster up` is idempotent: running it again changes nothing that is
already right. Kubernetes encourages this style. `kubectl apply` and
`helm upgrade --install` both mean "make it look like this", not "create".

Every kubectl/helm call passes the context explicitly (kind-<name>), so pas
can never modify another cluster your kubeconfig knows about, such as the
GPU cluster later.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager

import httpx

from pas.config import Config
from pas.deploy import monitoring
from pas.deploy.autoscalers import HPA_POLICIES, METRICS_SERVER_VALUES, autoscaler_manifest
from pas.deploy.manifests import DEPLOYMENT_REF, kind_config, llm_manifests, to_yaml
from pas.deploy.ops import (
    apply_model_server,
    cluster_exists,
    kubectl,
    node_container,
    scrape_targets,
    wait_for_scrape_targets,
)
from pas.util import PasError, run

HELM_REPO = ("prometheus-community", "https://prometheus-community.github.io/helm-charts")
KEDA_REPO = ("kedacore", "https://kedacore.github.io/charts")
METRICS_SERVER_REPO = ("metrics-server", "https://kubernetes-sigs.github.io/metrics-server/")
```
The docstring gives the two rules of this module: running `up` again is safe (idempotent), and every
command names the `kind-<name>` context, so `pas` can never change another cluster. The kubectl helpers
come from `ops.py`, which both modules share. The three Helm repositories are where the charts come
from: the monitoring stack, KEDA, and metrics-server (the last two for the Stage 5 autoscalers).

### Lines 45–51: `_yaml_file`: YAML for tools that want a path

```python
@contextmanager
def _yaml_file(obj: dict) -> Iterator[str]:
    """A temporary YAML file holding `obj`, for tools that only accept a file path (kind, helm)."""
    with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
        f.write(to_yaml(obj))
        f.flush()
        yield f.name
```
kubectl can read YAML from stdin (`-f -`), but `kind create` and `helm -f` need a file. The file is
deleted when the `with` block ends.

### Lines 54–75: `cluster_drift`: settings kind cannot change later

```python
def cluster_drift(cfg: Config) -> list[str]:
    """Settings kind fixes at creation time that differ between the config and the live cluster.

    Port mappings, mounts and the node image can't change on an existing kind
    cluster. Without this check, `cluster up` would silently keep the old
    values and, for example, print a port that isn't mapped.
    """
    info = json.loads(run(["docker", "inspect", node_container(cfg)], echo=False, capture=True).stdout)[0]
    want = kind_config(cfg)["nodes"][0]
    problems = []
    bound = {(b["HostIp"], int(b["HostPort"]), int(cport.split("/")[0]))
             for cport, binds in (info["HostConfig"]["PortBindings"] or {}).items() for b in binds or []}
    for m in want["extraPortMappings"]:
        if (m["listenAddress"], m["hostPort"], m["containerPort"]) not in bound:
            problems.append(f"port {m['listenAddress']}:{m['hostPort']} -> {m['containerPort']} is not mapped")
    mounts = {(mt["Source"], mt["Destination"]) for mt in info["Mounts"]}
    for m in want["extraMounts"]:
        if (m["hostPath"], m["containerPath"]) not in mounts:
            problems.append(f"mount {m['hostPath']} -> {m['containerPath']} is missing")
    if cfg.cluster.node_image and info["Config"]["Image"] != cfg.cluster.node_image:
        problems.append(f"node image is {info['Config']['Image']}, config wants {cfg.cluster.node_image}")
    return problems
```
- kind fixes port mappings, mounts and the node image when it creates the node container. Before this
  check, editing a port in the config was silently ignored on an existing cluster, and `up` printed a
  URL that didn't work (NOTES.md, Stage 2 code review, finding 6).
- It compares what the config wants (`kind_config`) with what `docker inspect` says the node container
  really has. `[0]` because `docker inspect` returns a list.

### Lines 78–116: `image_in_node` and `load_image`: put the server image inside the node

```python
def image_in_node(cfg: Config, image: str) -> bool:
    """Exact tag match: a substring test would treat ':server-b1138' as present when ':server-b11382' is."""
    out = run(["docker", "exec", node_container(cfg), "crictl", "images", "-o", "json"],
              echo=False, capture=True, check=False).stdout
    try:
        images = json.loads(out)["images"]
    except (ValueError, KeyError):
        return False
    return any(image in (img.get("repoTags") or []) for img in images)


def load_image(cfg: Config, image: str) -> None:
    """Copy a local Docker image into the kind node's container runtime (containerd).

    Equivalent to `kind load docker-image`, which fails with Docker 29's
    containerd image store: `docker save` lists every architecture in the
    image index (arm64, ...), only amd64 was downloaded, and kind imports
    with --all-platforms, so it fails with "content digest ... not found".
    Exporting only linux/amd64 avoids that.
    """
    node = node_container(cfg)
    print(f"  $ docker save --platform linux/amd64 {image} | docker exec -i {node} ctr -n k8s.io images import -")
    # Two processes connected by a pipe: docker save writes the image as a
    # tar stream to stdout, and ctr inside the node reads it from stdin.
    with tempfile.TemporaryFile() as save_err:
        save = subprocess.Popen(["docker", "save", "--platform", "linux/amd64", image],
                                stdout=subprocess.PIPE, stderr=save_err)
        imp = subprocess.run(["docker", "exec", "-i", node, "ctr", "--namespace=k8s.io", "images", "import",
                              "--digests", "--snapshotter=overlayfs", "-"],
                             stdin=save.stdout, capture_output=True, text=True)
        save.stdout.close()
        save_rc = save.wait()
        save_err.seek(0)
        if save_rc != 0:
            raise PasError(f"docker save failed: {save_err.read().decode(errors='replace').strip()[-500:]}")
    if imp.returncode != 0:
        raise PasError(f"image import failed: {imp.stderr.strip()[-500:]}")
    if not image_in_node(cfg, image):
        raise PasError(f"import reported success but {image} is not in the node")
```
- Pods in kind pull images from inside the node, not from your Docker. Loading the image once means
  replica startup never includes a download; startup times measure loading the model, not the network.
- `image_in_node` asks the node's container runtime (`crictl`) and compares whole tags (the docstring
  shows the substring trap). Unparseable output counts as "not present", which only causes a reload.
- `load_image` replaces `kind load docker-image`, which fails with Docker 29 (NOTES.md, Stage 2,
  "Problems hit and fixed"). It pipes `docker save` into `ctr images import` inside the node.
- Both ends of the pipe are checked, and then the result itself is checked with `image_in_node`, so a
  broken import cannot pass on exit codes alone.

### Lines 119–135: `render`

```python
# ----------------------------------------------------------------- commands

def render(cfg: Config) -> str:
    """All generated YAML, for reading and learning (`pas cluster render`).

    The autoscaler object appears only for a policy that runs as one, e.g.
    `pas cluster render --set autoscaler.policy=keda`.
    """
    parts = [
        "# ---- kind cluster config ----", to_yaml(kind_config(cfg)),
        "# ---- Helm values for kube-prometheus-stack ----", to_yaml(monitoring.helm_values(cfg)),
        "# ---- model-server objects (kubectl apply) ----", to_yaml(*llm_manifests(cfg)),
    ]
    if cfg.autoscaler.policy in HPA_POLICIES:
        parts += [f"# ---- autoscaler ({cfg.autoscaler.policy}; applied by experiments) ----",
                  to_yaml(autoscaler_manifest(cfg))]
    return "\n".join(parts)
```
`pas cluster render` prints every generated object without touching anything; the generators are on
[04-manifests-and-monitoring.md](04-manifests-and-monitoring.md). The autoscaler object (KEDA
ScaledObject or HPA) is shown only when the configured policy is one of them, e.g.
`pas cluster render --set autoscaler.policy=keda`. `cluster up` never applies it: experiments do,
for exactly as long as they run.

### Lines 138–144: `_helm_install`

```python
def _helm_install(cfg: Config, release: str, chart: str, version: str, namespace: str,
                  values: dict | None = None, timeout: str = "5m") -> None:
    """`helm upgrade --install`: install the pinned chart version, or bring an existing release in line."""
    with _yaml_file(values or {}) as path:
        run(["helm", "upgrade", "--install", release, chart, "--version", version,
             "--kube-context", cfg.cluster.context, "--namespace", namespace, "--create-namespace",
             "-f", path, "--wait", "--timeout", timeout])
```
One function for the three Helm installs. `helm upgrade --install` installs the chart if the release
doesn't exist and otherwise brings it in line with the given version and values, so it is idempotent
like the rest of `up`. `--wait` blocks until the chart's pods are ready; `--kube-context` pins the cluster.

### Lines 147–172: `up`, part 1: checks and the kind node

```python
def up(cfg: Config) -> None:
    """Create or update everything. Raises PasError on an expected problem."""
    missing = [t for t in ("docker", "kind", "kubectl", "helm") if not shutil.which(t)]
    if missing:
        raise PasError(f"missing tools: {', '.join(missing)}")
    cfg.model.require_local_path()
    c = cfg.cluster
    # Generate every object up front: a config error (e.g. a typo in
    # request_action.params) then fails here, before anything is created.
    manifests = llm_manifests(cfg)
    dashboard = monitoring.dashboard_configmap(cfg)

    print("[1/7] kind cluster (a Kubernetes node running as a Docker container)")
    if cluster_exists(cfg):
        print(f"  cluster '{c.name}' already exists, keeping it")
        drift = cluster_drift(cfg)
        if drift:
            raise PasError("the existing cluster doesn't match the config (kind can't change these after creation):\n"
                           + "\n".join(f"  - {d}" for d in drift)
                           + "\nrecreate it: uv run pas cluster down && uv run pas cluster up")
    else:
        with _yaml_file(kind_config(cfg)) as path:
            run(["kind", "create", "cluster", "--config", path, "--wait", "120s"])
    node_image = run(["docker", "inspect", node_container(cfg), "--format", "{{.Config.Image}}"],
                     echo=False, capture=True).stdout.strip()
    print(f"  node image: {node_image}")
```
- All manifests and the dashboard are built before anything is created, so a config mistake (such as
  a typo in `request_action.params`) fails in a second, not after five minutes of setup.
- An existing cluster is kept, but only if `cluster_drift` finds nothing; otherwise the error says how
  to recreate it.
- The node image is printed because it pins the Kubernetes version, which belongs with any result.

### Lines 174–209: `up`, part 2: image, monitoring, autoscaling components, model server, scraping

```python
    print("[2/7] load the model-server image into the node (so pods never download it)")
    image = cfg.backend.image
    if image_in_node(cfg, image):
        print(f"  {image} already in node")
    else:
        if run(["docker", "image", "inspect", image], echo=False, capture=True, check=False).returncode != 0:
            run(["docker", "pull", image])
        load_image(cfg, image)

    print("[3/7] monitoring stack (Prometheus, kube-state-metrics, Grafana) via Helm; first install takes a few minutes")
    for repo in (HELM_REPO, KEDA_REPO, METRICS_SERVER_REPO):
        run(["helm", "repo", "add", *repo, "--force-update"], echo=False, capture=True)
    _helm_install(cfg, monitoring.RELEASE, f"{HELM_REPO[0]}/kube-prometheus-stack", c.monitoring_chart_version,
                  monitoring.NAMESPACE, monitoring.helm_values(cfg), timeout="10m")

    print("[4/7] autoscaling components: KEDA (scales on a Prometheus query), metrics-server (CPU for the HPA)")
    _helm_install(cfg, "keda", f"{KEDA_REPO[0]}/keda", c.keda_chart_version, "keda")
    _helm_install(cfg, "metrics-server", f"{METRICS_SERVER_REPO[0]}/metrics-server",
                  c.metrics_server_chart_version, "kube-system", METRICS_SERVER_VALUES)

    print("[5/7] Grafana dashboard")
    run(kubectl(cfg, "apply", "-f", "-"), input=to_yaml(dashboard))

    print("[6/7] model server: Namespace, Deployment, Service, PodMonitor; wait until the replicas are ready")
    apply_model_server(cfg, manifests)

    print("[7/7] wait until Prometheus is actually scraping every model-server pod")
    if not wait_for_scrape_targets(cfg):
        raise PasError("Prometheus is not scraping all model-server pods yet; dashboards would be empty")

    print(f"""
ready.
  model server (via Service) : http://localhost:{c.llm_host_port}      try: uv run pas smoke --target cluster
  Prometheus                 : http://localhost:{c.prometheus_host_port}
  Grafana                    : http://localhost:{c.grafana_host_port}/d/{monitoring.DASHBOARD_UID}   (no login)
  scale by hand              : {" ".join(kubectl(cfg, "-n", c.namespace, "scale", DEPLOYMENT_REF, "--replicas=3"))}""")
```
- Each step is "make it look like this": the image is loaded only if missing, `helm upgrade --install`
  installs or updates, `kubectl apply` creates or updates. That is why `up` can be re-run after any change.
- The chart versions come from the config (pinned, per the engineering rules).
- Step 4 installs what the Stage 5 autoscalers need. KEDA (namespace `keda`) runs an operator that
  turns a ScaledObject into an HPA, plus a metrics server that answers the HPA's metric queries by
  asking Prometheus. metrics-server (in `kube-system`) collects each container's CPU from the kubelet
  every 15 s, which the CPU HPA reads. Its `--kubelet-insecure-tls` flag comes from
  `autoscalers.METRICS_SERVER_VALUES`: kind's kubelet certificate is self-signed.
- Step 6 goes through `ops.apply_model_server`, the same function experiments use.
- Step 7 waits until Prometheus scrapes every pod. Until then requests are served but not recorded,
  and a new PodMonitor takes about 3 minutes to take effect (NOTES.md, Stage 2).

### Lines 212–230: `status` and `down`

```python
def status(cfg: Config) -> None:
    if not cluster_exists(cfg):
        raise PasError(f"no kind cluster named '{cfg.cluster.name}'. Run: uv run pas cluster up")
    run(kubectl(cfg, "get", "nodes", "-o", "wide"))
    run(kubectl(cfg, "-n", cfg.cluster.namespace, "get", "deployment,pods,service", "-o", "wide"))
    run(kubectl(cfg, "-n", monitoring.NAMESPACE, "get", "pods"))
    try:
        targets = scrape_targets(cfg)
        print("Prometheus scrape targets (model servers): "
              + (", ".join(f"{p}={h}" for p, h in sorted(targets.items())) or "none yet"))
    except httpx.HTTPError as e:
        print(f"Prometheus not reachable: {e}")


def down(cfg: Config) -> None:
    if not cluster_exists(cfg):
        print(f"no kind cluster named '{cfg.cluster.name}'")
        return
    run(["kind", "delete", "cluster", "--name", cfg.cluster.name])
```
- `status` shows nodes, the model-server Deployment, pods and Service, the monitoring pods, and which
  model-server pods Prometheus scrapes. Prometheus being unreachable is reported, not fatal.
- `down` deletes the whole cluster (the node container and everything in it); there is no partial undo.

## `src/pas/deploy/ops.py`

**What it's for.** Everything an experiment does to the replicas of a running cluster: deploy the
config, scale, wait until pods are ready, scraped and idle, and put the cluster back afterwards. The
profilers, the replayer and the scale-down script call `prepare_replicas`, and every measurement
script that changes the cluster runs inside `measurement_session`. Later, an autoscaler experiment will change the replica count
through `scale`, and that one number is what this whole project is about.

### Lines 1–35: Docstring, imports

```python
"""Runtime operations on the model-server replicas: what experiments call.

`cluster.py` builds and tears down the cluster; this module works with the
replicas once the cluster exists. The usual entry point for an experiment is
`prepare_replicas`, inside a `measurement_session`:

    with measurement_session():                    # restores the cluster afterwards, even on a crash
        prepare_replicas(cfg, 3)                   # deploy cfg, exactly 3 ready replicas, scraped, idle
        ...measure...

Every kubectl call passes the context explicitly (kind-<name>), so pas can
never modify another cluster your kubeconfig knows about.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager

import httpx

from pas.backends import get_backend
from pas.config import Config, load_config
from pas.deploy.autoscalers import autoscaler_manifest, hpa_name
from pas.deploy.manifests import APP_SELECTOR, DEPLOYMENT_REF, llm_manifests, scrape_pool_prefix, to_yaml
from pas.deploy.monitoring import requests_in_system_query
from pas.prom import Prometheus
from pas.util import PasError, run, wait_until

IDLE_TIMEOUT_S = 900   # leftover requests can take minutes each on the laptop (300 s client timeout)
KEDA_CRD = "scaledobjects.keda.sh"
```
The docstring shows the intended use: a `measurement_session` around one or more `prepare_replicas` calls.
`IDLE_TIMEOUT_S` is named once because both `wait_idle` and the error message in `prepare_replicas` use it.
`KEDA_CRD` is the name of the resource type KEDA adds to Kubernetes (a CustomResourceDefinition); its
presence tells whether KEDA is installed.

### Lines 38–50: kubectl pinned to our context, the node, does the cluster exist

```python
def kubectl(cfg: Config, *args: str) -> list[str]:
    """A kubectl command pinned to this cluster's context."""
    return ["kubectl", "--context", cfg.cluster.context, *args]


def node_container(cfg: Config) -> str:
    """Name of the Docker container that *is* the kind node."""
    return f"{cfg.cluster.name}-control-plane"


def cluster_exists(cfg: Config) -> bool:
    out = run(["kind", "get", "clusters"], echo=False, capture=True, check=False).stdout
    return cfg.cluster.name in out.split()
```

- `kubectl` returns a command list (it does not run it), so callers choose `run` options or `Popen`.
  Every kubectl call in `pas` is built here, which is how the "always pass `--context`" rule is enforced.
- A kind node is a Docker container named `<cluster>-control-plane`; `docker exec` into it reaches the node.
- `cluster_exists` uses `check=False`: if `kind` itself fails, the answer is just "no".

### Lines 53–73: Scale, wait for a rollout, apply the model-server objects

```python
# ---------------------------------------------------------------- replicas

def scale(cfg: Config, replicas: int) -> None:
    """Set the Deployment's replica count. This one number is what every autoscaler changes."""
    run(kubectl(cfg, "-n", cfg.cluster.namespace, "scale", DEPLOYMENT_REF, f"--replicas={replicas}"),
        echo=False, capture=True)


def wait_rollout(cfg: Config, timeout_s: int = 180) -> None:
    """Block until the Deployment's desired replicas all exist and are ready."""
    run(kubectl(cfg, "-n", cfg.cluster.namespace, "rollout", "status", DEPLOYMENT_REF, "--timeout", f"{timeout_s}s"))


def apply_model_server(cfg: Config, manifests: list[dict] | None = None) -> None:
    """Make the model-server objects match `cfg` (kubectl apply), then wait for the rollout.

    Measurements call this first (via prepare_replicas), so the replicas they
    measure were deployed from exactly the config saved with their results.
    """
    run(kubectl(cfg, "apply", "-f", "-"), input=to_yaml(*(manifests or llm_manifests(cfg))))
    wait_rollout(cfg)
```

- `scale` changes `spec.replicas`, nothing else. Which pod Kubernetes removes on scale-down is its own
  choice (not-ready pods first, then roughly the newest); choosing the victim ourselves is a later research question.
- `apply_model_server` applies the manifests generated from `cfg` and waits until the rollout is done.
  If `cfg` changed the pod template (say, a different `request_action`), this replaces every pod.

### Lines 76–106: Pods, readiness, and settling at an exact count

```python
def pods(cfg: Config) -> list[dict]:
    """All model-server pods, as Kubernetes JSON objects (including ones starting or terminating)."""
    out = run(kubectl(cfg, "-n", cfg.cluster.namespace, "get", "pods", "-l", APP_SELECTOR, "-o", "json"),
              echo=False, capture=True).stdout
    return json.loads(out)["items"]


def is_ready(pod: dict) -> bool:
    """Ready condition is True and the pod is not shutting down.

    A terminating (draining) pod can still report Ready=True; it's on its way out, so it doesn't count.
    """
    return ("deletionTimestamp" not in pod["metadata"]
            and any(c["type"] == "Ready" and c["status"] == "True" for c in pod["status"].get("conditions", [])))


def ready_pods(cfg: Config) -> set[str]:
    """Names of model-server pods that are Ready and not shutting down."""
    return {p["metadata"]["name"] for p in pods(cfg) if is_ready(p)}


def scale_and_settle(cfg: Config, replicas: int, timeout_s: float = 300) -> None:
    """Scale to `replicas` and wait until exactly that many pods exist, all ready, none terminating."""
    scale(cfg, replicas)

    def settled() -> bool:
        current = pods(cfg)
        return len(current) == replicas and all(is_ready(p) for p in current)

    if not wait_until(settled, timeout_s, interval_s=0.5, retry_on=(subprocess.CalledProcessError,)):
        raise PasError(f"deployment did not settle at {replicas} ready replicas within {timeout_s:g}s")
```

- `pods` returns every model-server pod, including those starting or terminating.
- `is_ready` excludes pods with a `deletionTimestamp`. With the drain policy, a pod being removed keeps
  serving its in-flight requests and can report Ready for ~13 s (NOTES.md, Stage 2; code review finding 7).
  Those draining pods still hold their CPUs, so for cost they count, for "ready" they don't.
- `scale_and_settle` waits for an exact count: the right number of pods, all ready, and none left
  terminating. A measurement that starts while an old pod still drains would share the machine's CPUs
  with it. kubectl errors count as "not yet".

### Lines 109–134: Is Prometheus scraping every ready pod?

```python
# ---------------------------------------------------------------- monitoring state

def scrape_targets(cfg: Config) -> dict[str, str]:
    """{pod: health} of the model-server targets Prometheus is scraping."""
    return Prometheus(cfg).targets(scrape_pool_prefix(cfg))


def wait_for_scrape_targets(cfg: Config, timeout_s: float = 300) -> bool:
    """Block until every ready model-server pod is a healthy Prometheus target.

    A newly created PodMonitor takes 1-3 minutes to take effect. The operator
    regenerates Prometheus's config into a Secret, the kubelet copies the
    Secret into the Prometheus pod (it syncs periodically, not instantly), and
    a sidecar then tells Prometheus to reload. Traffic sent before that point
    is served but never recorded, so experiments must wait for this too.
    """
    def all_scraped() -> bool:
        want, have = ready_pods(cfg), scrape_targets(cfg)
        return bool(want) and all(have.get(p) == "up" for p in want)

    # Prometheus or the API server can be briefly unreachable while starting: retry.
    ok = wait_until(all_scraped, timeout_s, interval_s=3,
                    retry_on=(httpx.HTTPError, KeyError, ValueError, subprocess.CalledProcessError))
    if ok:
        print("  scraping: " + ", ".join(sorted(ready_pods(cfg))))
    return ok
```

- `scrape_targets` asks Prometheus which model-server pods it scrapes, and their health.
- `wait_for_scrape_targets` returns True only when every ready pod is an `up` target (an empty set does
  not count). The docstring explains the ~3 minute delay for a new PodMonitor; new pods under an existing
  one are found in seconds.
- It returns a bool instead of raising, so each caller writes the error that fits it.

### Lines 137–157: `wait_idle`: no leftover work on any replica

```python
def wait_idle(cfg: Config, timeout_s: float = IDLE_TIMEOUT_S) -> bool:
    """Wait until no model-server replica is running or queueing any request (via Prometheus).

    Leftover work from a previous run (e.g. requests whose client already timed
    out, if the server keeps processing them) would otherwise slow down the next
    measurement. Idle must be seen on two checks a full scrape interval apart,
    because Prometheus data is up to one scrape interval old.
    """
    busy = requests_in_system_query(cfg)
    prom = Prometheus(cfg)
    idle_since: list[float] = []

    def idle_long_enough() -> bool:
        # No data (None) means unknown, never idle: e.g. nothing is being scraped.
        if prom.query_scalar(busy) != 0:
            idle_since.clear()
            return False
        idle_since.append(time.monotonic())
        return idle_since[-1] - idle_since[0] >= cfg.cluster.scrape_interval_s

    return wait_until(idle_long_enough, timeout_s, interval_s=1, retry_on=(httpx.HTTPError,))
```

- Added for Stage 4 (NOTES.md, 2026-10-11): a replay that starts while replicas still process an
  earlier run's requests would measure a slower server.
- The query adds running and waiting requests over the whole namespace, with metric names from
  `backend.metric_map`, so it works for any backend.
- "Idle" must hold on checks at least one scrape interval apart, because Prometheus data is up to one
  interval old (NOTES.md, "Prometheus lag"). Any busy reading resets the clock.
- `!= 0` makes "no data" (None) count as busy: it fails closed, like the drain hook (NOTES.md, Stage 2
  code review, finding 2).

### Lines 160–181: Applying and removing an autoscaler

```python
# ---------------------------------------------------------------- autoscalers

def apply_autoscaler(cfg: Config) -> dict:
    """Create (or update) the ScaledObject or HPA of the configured policy; returns what was applied."""
    manifest = autoscaler_manifest(cfg)
    run(kubectl(cfg, "apply", "-f", "-"), input=to_yaml(manifest), echo=False, capture=True)
    return manifest


def remove_autoscalers(cfg: Config) -> None:
    """Delete every ScaledObject and HPA in the model-server namespace, and wait until they are gone.

    Only one thing may set the replica count: a leftover HPA (e.g. from a
    crashed run) would fight the next experiment. Deleting also clears the
    HPA's memory of past recommendations (its stabilization window). The
    ScaledObject goes first, since KEDA would otherwise recreate its HPA. A
    cluster without KEDA installed has no ScaledObject type: nothing to delete.
    """
    ns = ["-n", cfg.cluster.namespace]
    if run(kubectl(cfg, "get", "crd", KEDA_CRD), echo=False, capture=True, check=False).returncode == 0:
        run(kubectl(cfg, *ns, "delete", "scaledobjects", "--all", "--ignore-not-found"), echo=False, capture=True)
    run(kubectl(cfg, *ns, "delete", "hpa", "--all", "--ignore-not-found"), echo=False, capture=True)

```
The [Stage 5](../GUIDE.md) autoscalers run as Kubernetes objects; `deploy/autoscalers.py` builds them
([04-manifests-and-monitoring.md](04-manifests-and-monitoring.md)), these functions apply them.

- `apply_autoscaler` sends the ScaledObject or HPA through `kubectl apply` and returns the object, so the
  caller can save exactly what was applied with its results.
- `remove_autoscalers` enforces "only one thing sets the replica count". Without it, an HPA left over from
  a crashed run would keep resizing the Deployment during the next experiment. Deleting the HPA also
  throws away its memory of recent recommendations (the stabilization window), so every run starts fresh.
- The ScaledObject is deleted before the HPAs: KEDA owns the HPA it created and would recreate it while
  the ScaledObject still exists. On a cluster without KEDA, `kubectl get crd` fails, and only HPAs are deleted.

### Lines 184–204: Is the autoscaler active?

```python
def hpa_status(cfg: Config) -> dict:
    """The status of the configured policy's HPA object (raises CalledProcessError if it doesn't exist yet)."""
    out = run(kubectl(cfg, "-n", cfg.cluster.namespace, "get", "hpa", hpa_name(cfg), "-o", "json"),
              echo=False, capture=True).stdout
    return json.loads(out).get("status", {})


def wait_autoscaler_active(cfg: Config, timeout_s: float = 180) -> None:
    """Block until the HPA reports ScalingActive=True: it exists and can read its metric.

    For hpa_cpu this needs metrics-server to have CPU samples of the pods
    (it collects every 15 s); for keda, KEDA must have created its HPA and
    answered a first metric query.
    """
    def active() -> bool:
        conditions = hpa_status(cfg).get("conditions", [])
        return any(c["type"] == "ScalingActive" and c["status"] == "True" for c in conditions)

    if not wait_until(active, timeout_s, interval_s=1, retry_on=(subprocess.CalledProcessError,)):
        raise PasError(f"autoscaler {hpa_name(cfg)} not active within {timeout_s:g}s; "
                       f"see: {' '.join(kubectl(cfg, '-n', cfg.cluster.namespace, 'describe', 'hpa'))}")
```
- `hpa_status` reads the HPA's `status`: how many replicas it wants (`desiredReplicas`), the last metric
  value it read (`currentMetrics`), and its `conditions`.
- `wait_autoscaler_active` waits for the condition `ScalingActive=True`, which the HPA sets once it has
  read its metric successfully. Before that it does nothing at all, so starting a load earlier would
  add a startup delay that isn't the autoscaler's reaction time.
- Not found yet (`CalledProcessError`, e.g. KEDA hasn't created its HPA) counts as "not yet"; after
  `timeout_s` the error says which command shows why (`kubectl describe hpa`).

### Lines 207–219: `prepare_replicas`: the entry point for every measurement

```python
# ---------------------------------------------------------------- experiment helpers

def prepare_replicas(cfg: Config, replicas: int, *, scraped: bool = True, idle: bool = True) -> None:
    """Get the cluster ready to measure: deploy `cfg`, exactly `replicas` ready pods, then optionally
    wait until Prometheus scrapes them all and until they are idle. Raises PasError otherwise."""
    if not cluster_exists(cfg):
        raise PasError("no cluster; run: uv run pas cluster up")
    apply_model_server(cfg)
    scale_and_settle(cfg, replicas)
    if scraped and not wait_for_scrape_targets(cfg):
        raise PasError("Prometheus is not scraping every replica; the measurement would go unrecorded")
    if idle and not wait_idle(cfg):
        raise PasError(f"replicas are still busy with earlier requests after {IDLE_TIMEOUT_S / 60:g} minutes")
```

The one call that gets the cluster into a known state before measuring, in this order:

1. The cluster exists.
2. `apply_model_server(cfg)`: the pods run exactly the config that will be saved with the results.
3. `scale_and_settle`: exactly `replicas` pods, ready, nothing draining.
4. Optionally, Prometheus scrapes them all (`scraped`) and they are idle (`idle`).

Callers drop steps they don't need: the startup profiler passes `scraped=False, idle=False` and the
capacity profiler `scraped=False`, because both time requests on the client side. The replayer keeps
both: its cost is computed on the client side (replicas × duration), but an unscraped replica would leave
the dashboard and the server-side analysis (`scripts/stage4/server_side.py`) without data. Note that `idle=True` still reads
Prometheus: with no scrape data, `wait_idle` waits its full `IDLE_TIMEOUT_S` (15 minutes) and fails.

### Lines 222–238: Health check and dropping the page cache

```python
def require_healthy(cfg: Config, url: str, hint: str) -> None:
    """A PasError with `hint` unless the model server at `url` answers its health check."""
    try:
        httpx.get(url + get_backend(cfg).container_spec().health_path, timeout=5).raise_for_status()
    except httpx.HTTPError as e:
        raise PasError(f"no healthy model server at {url} ({e}); {hint}") from e


def drop_page_cache(cfg: Config) -> None:
    """Make Linux forget cached file contents (including the model file), so the next read hits the disk.

    The kind node is a privileged container sharing the kernel with WSL, so
    this clears the cache of the whole WSL VM. On WSL it is not a real cold
    read anyway: Windows caches the virtual disk (NOTES.md, Stage 3).
    """
    run(["docker", "exec", node_container(cfg), "sh", "-c", "sync; echo 3 > /proc/sys/vm/drop_caches"],
        echo=False, capture=True)
```

- `require_healthy` is the guard for `--target local`, where there is no cluster to prepare: it fails
  early with a hint (usually "run `pas serve`") instead of letting every request fail.
- `drop_page_cache` is used by the startup profiler's "cold" condition. The docstring's caveat matters:
  on WSL the "cold" read still comes mostly from Windows' cache, so laptop cold starts are optimistic.

### Lines 241–281: Restoring the cluster, and `measurement_session`

```python
def restore_base_config() -> None:
    """Put the cluster back as configs/base.yaml describes it, including the replica count.

    Autoscalers are removed first, or one would keep changing the replica
    count. `kubectl apply` leaves the replica count alone when it hasn't
    changed in the manifest (it was changed with `kubectl scale`), so it is
    set explicitly.
    """
    base = load_config()
    remove_autoscalers(base)
    apply_model_server(base)
    scale(base, base.cluster.initial_replicas)


@contextmanager
def measurement_session() -> Iterator[None]:
    """Wrap a measurement script: line-buffered output, and the cluster restored afterwards.

    Line buffering: printed lines appear in a log file immediately, instead of
    in multi-kilobyte blocks (the log otherwise looks stuck for minutes).
    Restoring in `finally` means a crash never leaves e.g. 4 replicas holding 16 CPUs.
    If the restore itself fails while the measurement already failed (e.g. the
    cluster is gone), it is reported as a warning so the original error stays
    the one you see. It restores configs/base.yaml as is: a script that
    overrides cluster.name or cluster.namespace must clean up that cluster itself.
    """
    sys.stdout.reconfigure(line_buffering=True)
    failed = False
    try:
        yield
    except BaseException:
        failed = True
        raise
    finally:
        try:
            restore_base_config()
            print("cluster restored to the base config")
        except Exception as e:
            if not failed:
                raise
            print(f"WARNING: could not restore the cluster to the base config: {e}", file=sys.stderr)
```
- `restore_base_config` loads `configs/base.yaml` with no overrides, removes any autoscaler (one would
  otherwise keep changing the replica count), applies the config, and sets the replica count explicitly
  (the docstring says why `apply` alone is not enough; NOTES.md, 2026-10-11).
- `measurement_session` wraps a whole script. The restore runs in `finally`, so a crash or Ctrl-C does
  not leave, say, 4 replicas holding 16 CPUs. That is the cost this project measures, and it would also
  slow down whatever runs next.
- Line buffering is for runs whose output goes to a log file: each line appears as it is printed.
- The restore itself can fail (for example when the cluster is gone). If the measurement had already
  failed, the restore's error becomes a warning and the measurement's own error is the one raised; if the
  measurement was fine, the restore's error is raised, because a cluster left in the wrong state matters.

## `src/pas/deploy/kube.py`

**What it's for.** Two helpers that keep a kubectl process running in the background: `PodWatcher`
streams every change to the model-server pods as it happens, and `PortForward` opens a tunnel to one
named pod. The startup profiler uses both to time a single new replica (Stage 3). The scale-down
research will need the same per-pod views: which pod is being removed, and what its requests do.

### Lines 1–18: Docstring, imports

```python
"""Long-running kubectl helpers: watch pods as they change, reach one specific pod.

Used by the startup profiler now; the scale-down research (which pod to remove,
what happens to its requests) will need the same views of individual pods.
"""

from __future__ import annotations

import json
import queue
import re
import subprocess
import threading

from pas.config import Config
from pas.deploy.manifests import APP_SELECTOR
from pas.deploy.ops import kubectl
from pas.util import PasError, Stamp, now
```

Only standard-library process and thread tools; the kubectl command itself comes from `ops.kubectl`.

### Lines 21–36: `PodWatcher`: start the watch

```python
class PodWatcher:
    """Streams `kubectl get pods --watch` events into a queue, each stamped when it arrives.

    kubectl prints one JSON object per event ({"type": "MODIFIED", "object": <pod>}),
    pretty-printed over many lines, so the stream is decoded object by object.
    A background thread does the reading, so the main code never blocks on it.
    The API server ends a watch after a while (~30-60 min): check `alive`.
    """

    def __init__(self, cfg: Config):
        self.events: queue.Queue[tuple[Stamp, dict]] = queue.Queue()
        self.proc = subprocess.Popen(
            kubectl(cfg, "-n", cfg.cluster.namespace, "get", "pods", "-l", APP_SELECTOR,
                    "--watch", "--output-watch-events", "-o", "json"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        threading.Thread(target=self._read, daemon=True).start()
```

- A Kubernetes *watch* pushes every change (pod added, modified, deleted) instead of being polled; it
  first lists the current pods as ADDED events. Controllers and autoscalers learn about changes this way.
- `Popen` starts kubectl and returns at once; the watch runs until `close`. kubectl's stderr is thrown
  away so warnings cannot corrupt the JSON stream (it also means a failed start is silent: check `alive`).
- A daemon thread reads the pipe, so the main code waits on the queue, with its own timeout, never on kubectl.

### Lines 38–59: Decoding the stream, `alive`, `drain`, `close`

```python
    def _read(self) -> None:
        decoder, buf = json.JSONDecoder(), ""
        for line in self.proc.stdout:
            buf += line
            try:
                obj, end = decoder.raw_decode(buf.lstrip())
            except json.JSONDecodeError:
                continue   # object not complete yet: keep reading lines
            self.events.put((now(), obj["object"]))
            buf = buf.lstrip()[end:]

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    def drain(self) -> None:
        """Discard queued events (left over from before a run)."""
        while not self.events.empty():
            self.events.get_nowait()

    def close(self) -> None:
        self.proc.terminate()
```

- kubectl pretty-prints each event over many lines, so `_read` collects lines until `raw_decode` can
  parse one whole object, then keeps any rest of the buffer.
- Each event is stamped (`now()`, wall and monotonic clocks, see `util.Stamp`) when it arrives, in the
  reader thread. If the main code is busy, its events are processed late but keep their true times.
- Only the pod is queued; callers look at the pod's state, not the event type.
- `alive` matters for long profiles: the API server ends a watch after 30-60 minutes, kubectl exits,
  and no more events would ever arrive. The startup profiler starts a new watcher when this happens.
- `drain` discards events left from before a run (old pods terminating, the initial listing), so they
  are not mistaken for the new pod's milestones.

### Lines 62–80: `PortForward`: requests to one chosen pod

```python
class PortForward:
    """`kubectl port-forward` to one specific pod, so we can send requests to *that* replica.

    (Through the Service we couldn't choose which replica answers.)
    """

    def __init__(self, cfg: Config, pod: str, port: int):
        self.proc = subprocess.Popen(
            kubectl(cfg, "-n", cfg.cluster.namespace, "port-forward", f"pod/{pod}", f":{port}"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        line = self.proc.stdout.readline()   # "Forwarding from 127.0.0.1:41234 -> 8080"
        m = re.search(r"127\.0\.0\.1:(\d+)", line)
        if not m:
            self.close()
            raise PasError(f"port-forward to {pod} failed: {line.strip()}")
        self.url = f"http://127.0.0.1:{m.group(1)}"

    def close(self) -> None:
        self.proc.terminate()
```

- Through the Service, kube-proxy picks the pod; with 2 replicas a request meant for the new replica
  might hit the old one. A port-forward goes to exactly one pod.
- `:{port}` with no local port lets kubectl choose a free one, so runs never collide. The first line
  kubectl prints both says the tunnel is ready and gives the port, for example:

        Forwarding from 127.0.0.1:41234 -> 8080

- stderr is merged into stdout, so an error is that first line instead; then kubectl is stopped and
  its message raised as a `PasError`. If kubectl printed nothing at all, `readline` would wait forever.
