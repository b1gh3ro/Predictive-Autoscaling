# The CLI and the local cluster

This page covers the two files that turn the library into commands you type: `src/pas/cli.py` (the `pas` command itself: argument parsing, the Stage 1 Docker commands, the smoke test) and `src/pas/deploy/cluster.py` (what `pas cluster up|status|render|down` actually do to Docker, kind, kubectl and Helm). Read `cli.py` first, because its `cmd_cluster` function is the doorway into `cluster.py`.

## `src/pas/cli.py`

**What this file is for.** This is the program that runs when you type `uv run pas ...`. It defines every subcommand (`config`, `fetch-model`, `fetch-trace`, `trace`, `replay`, `serve`, `stop`, `smoke`, `cluster`, `profile`), parses the command-line flags, loads the config once, and calls the matching `cmd_*` function. It also contains the whole Stage 1 workflow: download the model, run one llama.cpp replica in Docker and time its startup, and send one carefully checked request to it.

**Where it fits.** `pyproject.toml` registers it as the console script (`pas = "pas.cli:main"`), so `uv run pas` calls `main()`. It uses `pas/config.py` (`load_config`, `dump_config`, `Config`, `REPO_ROOT`), `pas/util.py` (`PasError`, `run`, `download`, `wait_until`), `pas/backends/__init__.py` (`get_backend`) and `pas/backends/base.py` (`Metric`, `POD_NAME_VAR`, plus the `ContainerSpec` returned by `container_spec()`), `pas/client.py` (`stream_completion`, `REQUEST_TIMEOUT_S`), `pas/metrics.py` (`parse_prometheus_text`), `pas/stats.py` (`fmt_summary`), and, only when needed (lazy imports), `pas/deploy/cluster.py` for `pas cluster ...`, `pas/profiling/startup.py` / `pas/profiling/capacity.py` for `pas profile ...`, and `pas/trace.py` / `pas/replay.py` for `pas trace stats` and `pas replay` (Stage 4, page 08). It uses `server_url` from `pas/config.py` to find the server. Nothing imports `cli.py`; it is the top of the stack.

### Lines 1–32: Module docstring (doubles as the help text)

```python
"""`pas` command-line entry point.

Stage 1 commands:
  pas config        print the fully resolved config (base + overrides)
  pas fetch-model   download the model weights if missing
  pas serve         run one model-server replica in Docker and time its startup
  pas smoke         send one request, print latency and the server's metrics
  pas stop          remove the local replica

Stage 2 commands (local Kubernetes):
  pas cluster up      create the kind cluster, monitoring, and model-server Deployment
  pas cluster status  show nodes, pods and services
  pas cluster render  print all generated Kubernetes YAML (read this to learn)
  pas cluster down    delete the whole cluster

Stage 3 commands (measurements; results go to results/, summaries to profiles/):
  pas profile startup   time each phase of a replica's startup, over many runs
  pas profile capacity  load sweep on one replica: throughput and latency vs load

Stage 4 commands (trace replay):
  pas fetch-trace       download the configured trace (BurstGPT, 52 MB)
  pas trace stats       describe the configured trace window (rate, burstiness, lengths)
  pas replay            replay the window against a fixed replica count (autoscaler.params.replicas)
  pas analyze DIRS...   tables and charts comparing finished replays

`--target local` (default) talks to the `pas serve` container;
`--target cluster` talks to the Kubernetes Service.

Every command takes `-c FILE` (repeatable override files) and
`--set key.path=value` (repeatable), so it uses the same config system as
experiments.
"""
```

- The triple-quoted string at the top of a module is its *docstring*. Here it lists every command. It is not just a comment: line 219 passes `__doc__` (this string) to argparse as the description, so `uv run pas --help` prints exactly this text. One source of truth for "what commands exist".
- Lines 16–18 list the Stage 3 measurement commands. Both write raw data into a new folder under `results/` and a short summary under `profiles/` (see `profiling:` in `configs/base.yaml`). `profile startup` adds replicas to the cluster one at a time and times every startup phase; `profile capacity` loads one replica with increasing load to find how much it can serve within the SLO.
- Lines 20–24 list the Stage 4 commands. `fetch-trace` downloads the request log named in `trace:` (the BurstGPT CSV). `trace stats` prints what the configured window looks like (how many requests, average and peak rate, burstiness, prompt and output lengths) without sending anything, so you can choose a window cheaply. `replay` sends the window's requests, at their recorded times, to a fixed number of replicas (`autoscaler.params.replicas`) and records every request's latency. `analyze DIRS...` reads one or more finished replay folders (`DIRS...` means: one or more folder names) and writes comparison tables and charts; it sends no requests, so it needs no server.
- Lines 26–27 explain the `--target` option shared by all commands: which model server a command talks to. `local` is the single Docker container from `pas serve`, `cluster` is the Kubernetes Service in front of all replicas. `server_url()` in `config.py` turns the name into a URL.
- Lines 29–31 state the key design rule: every command accepts the same `-c` / `--set` override flags, so a quick manual command and a full experiment resolve their config the same way.

### Lines 34–52: Imports

```python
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
from pas.client import REQUEST_TIMEOUT_S, stream_completion
from pas.config import REPO_ROOT, Config, dump_config, load_config, server_url
from pas.metrics import parse_prometheus_text
from pas.stats import fmt_summary
from pas.util import PasError, download, run, wait_until
```

- `from __future__ import annotations` makes Python store type hints as strings instead of evaluating them at import time. It lets you write hints like `list[str] | None` freely and costs nothing at runtime.
- `argparse` (standard library) parses command-line arguments. `asyncio` runs `async` code (used by `smoke`). `subprocess` is imported only for its `CalledProcessError` exception type, which `main()` catches. `sys` gives `sys.exit` and `sys.stderr`. `time` gives `perf_counter`, a high-resolution clock for measuring durations. `pathlib.Path` is the file-path type, used in `_fetch`'s signature.
- `httpx` is the HTTP client library (like `requests`, but it also supports `async` and streaming). `pydantic` is imported only so `main()` can catch `pydantic.ValidationError` (a bad config value).
- The `pas.*` imports are this project's own modules: the backend registry, the backend-independent metric names and `POD_NAME_VAR` (the replica-name variable, used in `serve`), the streaming request client, the config loader (plus `server_url`, which maps `--target` to a URL, and `REPO_ROOT`, the repository folder that relative paths in the config start from), the `/metrics` text parser, `fmt_summary` (formats a percentile summary as one short line, used by `pas trace stats`), and the shared helpers. `run` is a thin wrapper around `subprocess.run` that echoes the command (`  $ docker ...`) before running it; `download` saves a URL to a file safely; `wait_until` polls a condition until it is true or a timeout passes.

### Line 54: The local container name

```python
CONTAINER = "pas-local"   # name of the single local `pas serve` container
```

- `CONTAINER` is a module-level constant: the Docker container name for the one local replica. `serve` creates it and `stop` deletes it, so both must agree; a constant guarantees that.
- Server URLs are not built here. Before Stage 3, a private helper `_base_url()` built them from a `--host-port` number you typed; now `server_url(cfg, target)` in `config.py` does it from the config's ports, so `cli.py` and the profilers share one definition.

### Lines 57–58: `pas config`

```python
def cmd_config(cfg: Config, args) -> None:
    print(dump_config(cfg), end="")
```

- Every `cmd_*` function has the same signature `(cfg, args)`: the validated `Config` and the parsed argparse namespace. That uniformity is what lets `main()` call any of them the same way (`args.fn(cfg, args)`).
- `dump_config` returns the resolved config as YAML (base.yaml + override files + `--set`s). `end=""` stops `print` adding a second newline, because the YAML text already ends with one. This is the same text saved next to every result, so `pas config` shows you exactly what an experiment would record.

### Lines 61–65: `_fetch`: download only if missing

```python
def _fetch(url: str, path: Path) -> None:
    if path.exists():
        print(f"already present: {path} ({path.stat().st_size / 1e6:.0f} MB)")
    else:
        download(url, path)
```

- `_fetch` is the shared body of `fetch-model` and `fetch-trace` (the leading underscore marks it as private to this module). Until Stage 4, `fetch-model` contained the download code inline; when a second download command was needed, the download moved to `util.download()` and the "skip if present" rule moved here, so neither is written twice.
- If the file already exists, print its size (`st_size` is bytes; `/ 1e6` gives megabytes; `:.0f` formats with no decimals) and do nothing else. This makes both commands *idempotent*: running them twice is harmless.
- Otherwise `download(url, path)` (in `util.py`) streams the file to `<path>.part` and renames it when complete. That is why `path.exists()` is a safe test: an interrupted download leaves only the `.part` file, never a truncated file under the real name, so the next run starts over instead of accepting a broken file as "already present".

### Lines 68–69: `pas fetch-model`

```python
def cmd_fetch_model(cfg: Config, args) -> None:
    _fetch(f"https://huggingface.co/{cfg.model.hf_repo}/resolve/main/{cfg.model.file}", cfg.model.local_path)
```

- The URL follows Hugging Face's pattern `https://huggingface.co/<repo>/resolve/main/<file>`, where `main` is the branch. The repo and file name come from the config, so a different model is a config change, not a code change.
- `cfg.model.local_path` is a property in `config.py`: repo root / `local_dir` / `file`, as a `pathlib.Path`.

### Lines 72–73: `pas fetch-trace` (Stage 4)

```python
def cmd_fetch_trace(cfg: Config, args) -> None:
    _fetch(cfg.trace.url, REPO_ROOT / cfg.trace.path)
```

- Downloads the trace named in the config: the URL is `trace.url` and the destination is `trace.path`, which is relative to the repository, so it is joined onto `REPO_ROOT` (the `/` operator joins `Path` parts). This makes the command work from any current directory.

### Lines 76–88: `pas trace stats` (Stage 4)

```python
def cmd_trace(cfg: Config, args) -> None:
    """Describe the configured trace window (use --set trace.window_start_s=... to look at others)."""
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
```

- The docstring tells you how to look at a different window: change it with `--set`, e.g. `uv run pas trace stats --set trace.window_start_s=2550000`. The command reads only the CSV, sends no requests and needs no server, so it is a cheap way to choose a window before a 20-minute replay.
- `from pas.trace import describe, load_trace` is a *lazy import* (inside the function), like `cmd_cluster` and `cmd_profile`: the trace module is only loaded when this command runs.
- `load_trace(cfg)` reads the CSV and returns the requests of the configured window after filtering, clamping, time compression and rate scaling (all described in `trace.py`, page 08); it raises `PasError` with "run: uv run pas fetch-trace" if the file is missing. `describe(...)` computes statistics from them and returns a dict `d`.
- If the window is empty (e.g. a start time past the end of the trace), say so and stop, instead of crashing on statistics of nothing. `:g` prints a number in its shortest form (`1200.0` as `1200`).
- The five `print` lines form a small table (the fixed-width labels line the values up): the number of requests and the replay duration; the mean rate and the *peak* rate, the busiest 10 seconds, which is what an autoscaler must absorb; the inter-arrival CV (standard deviation of the gaps between arrivals divided by their mean; 1 for random Poisson arrivals, higher means burstier); and the prompt and output length distributions (`fmt_summary` prints p50 and the p10..p90 range; `unit=''` because these are token counts, not seconds), each with how many requests were clamped to `max_input_tokens` / `max_output_tokens`. Many clamped requests would mean the replay differs noticeably from the real trace.

### Lines 91–94: `pas analyze` (Stage 4)

```python
def cmd_analyze(cfg: Config, args) -> None:
    from pas.analysis import analyze

    analyze(cfg, [Path(p) for p in args.runs])
```

- Hands over to `analyze()` in `src/pas/analysis.py` (page 09), which compares finished replays: it recomputes every number from the saved per-request records, writes tables and three PNG charts into a new `results/` folder, and prints the runs table.
- The import is *inside* the function (a lazy import, like the other commands): `analysis.py` pulls in matplotlib, which takes a noticeable fraction of a second to import, and only `pas analyze` needs it.
- `args.runs` is the list of folder names typed on the command line (strings; see the `analyze` subparser below). `[Path(p) for p in args.runs]` turns each into a `pathlib.Path`, the type `analyze` expects. A shell pattern such as `results/*_replay_stage4` is expanded by the shell into many folder names before `pas` even starts.
- `cfg` is still needed: the SLO used to judge the requests comes from the config and the capacity profile, and the output folder is created like any other result (with the resolved config saved next to it).

### Lines 97–100: `pas replay` (Stage 4)

```python
def cmd_replay(cfg: Config, args) -> None:
    from pas.replay import replay

    replay(cfg, args.target, check=args.session_check)
```

- Hands over to `replay()` in `src/pas/replay.py` (page 08), with the `--target` the user chose: `cluster` replays through the Kubernetes Service against `autoscaler.params.replicas` replicas; `local` against the single `pas serve` container. All the logic lives in `replay.py`, so scripts (e.g. `scripts/stage4/replay_fixed.py`) can call the same function; the CLI only parses arguments.
- `check=args.session_check` passes on the `--session-check` flag (defined in `main()` below). When it is set, `replay()` first re-measures the capacity profile's reference point (a short *session check*, about 1.5 minutes) and saves it with the results, so you can tell whether this machine is running faster or slower than when the profile was made. It is off by default because it adds time to every replay.

### Lines 103–119: `pas serve`: build the `docker run` command

```python
def cmd_serve(cfg: Config, args) -> None:
    spec = get_backend(cfg).container_spec()
    model_path = cfg.model.require_local_path()
    run(["docker", "rm", "-f", CONTAINER], echo=False, capture=True, check=False)   # replace any previous one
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
```

- `get_backend(cfg)` returns the backend object for `backend.kind` (only llama.cpp today), and `.container_spec()` returns a `ContainerSpec`: image, server arguments, port, health path, metrics path, mount point and environment. The Kubernetes manifests in `deploy/manifests.py` are generated from the *same* spec, so local and cluster replicas can't drift apart.
- `cfg.model.require_local_path()` returns the weights path, or raises `PasError` ("model file missing ... run: uv run pas fetch-model") so you get a helpful message instead of a container that crashes on startup.
- `docker rm -f pas-local` force-removes (stopping first if needed) any previous container with this name; Docker refuses to create two containers with the same name. `echo=False, capture=True` keeps it quiet, and `check=False` means "don't raise if it fails", which it does when there was no previous container.
- `"docker", "run", "-d", "--name", CONTAINER`: create and start a container; `-d` (detached) runs it in the background and returns at once instead of attaching your terminal to it.
- `-p host:container` publishes a port: connections to `localhost:<backend.local_host_port>` (18080) on your machine are forwarded to `spec.port` inside the container. The host port comes from the config, the same value `server_url(cfg, "local")` uses, so `serve`, `smoke --target local` and the profilers always agree on it.
- `--cpus=4` (from `hardware.cpus_per_replica`; `:g` formats `4.0` as `4` and `0.5` as `0.5`) caps the container's CPU *time* to 4 CPUs' worth, using the same Linux mechanism (CFS quota) as the Kubernetes CPU limit. The comment says why: same budget, comparable numbers.
- The comment and the `*([...] if cfg.hardware.cpuset else [])` line add `--cpuset-cpus=<list>` only when `hardware.cpuset` is set. The pattern builds a one-element list or an empty list and unpacks it with `*`, so an unset cpuset adds nothing to the command. `--cpus` limits *how much* CPU time the container gets; `--cpuset-cpus` limits *which* CPUs it may run on. The goal was comparing the laptop's fast performance cores with its slower efficiency cores. Caveat (Stage 3): under WSL2 Linux cannot see which CPU numbers are which kind of core, and Windows decides where WSL's virtual CPUs actually run, so this pinning does not reliably select P-cores or E-cores here.
- `-v <host dir>:<container dir>:ro` bind-mounts the model folder into the container read-only (`:ro`), so the server can read the weights without copying them into the image, and nothing in the container can modify them.
- `*[f"-e{k}={v}" ...]`: a list comprehension builds one `-eKEY=VALUE` flag per environment variable (`-eX=1` is the same as `-e X=1`), and `*` unpacks that list into the surrounding list. llama.cpp's spec currently sets no environment variables, so this adds nothing today; it exists for backends that need them.
- `spec.image`: the image to run. Everything after the image name goes to the container, not to Docker.
- The comment and the last line pass the server's arguments (model path, port, thread count, slots, `--metrics`, ...), with one change (Stage 4). Since Stage 4 the llama.cpp arguments contain the text `$(POD_NAME)` (the model alias list, see `llamacpp.py`). In a Kubernetes pod, Kubernetes replaces `$(VAR)` in container arguments with the value of the environment variable `VAR`; Docker has no such feature and would pass the text literally. So `serve` does the replacement itself: `a.replace("$(POD_NAME)", "pas-local")` for every argument `a`. `*( ... for a in spec.args)` is a generator expression unpacked into the list. The local replica therefore reports itself as `pas-local` in its responses, as a pod reports its pod name. Note that this replaces only the text in the arguments; the `POD_NAME` environment variable itself is not set in the local container (nothing reads it there).

### Lines 120–132: Time the startup, poll health until ready

```python
    t0 = time.perf_counter()
    run(cmd, capture=True)   # echo the command; hide the container id docker prints
    t_started = time.perf_counter() - t0
    # Poll the health endpoint. This is a crude version of the Stage 3
    # cold-start breakdown: "container started" vs "model ready to serve".
    url = server_url(cfg, "local")
    health = url + spec.health_path
    # A connection error just means the server isn't listening yet.
    if not wait_until(lambda: httpx.get(health, timeout=1).status_code == 200,
                      timeout_s=args.timeout, interval_s=0.1, retry_on=(httpx.HTTPError,)):
        raise PasError(f"server did not become ready in {args.timeout:g}s; see: docker logs {CONTAINER}")
    print(f"container started in {t_started:.2f}s, ready (health 200) after {time.perf_counter() - t0:.2f}s")
    print(f"serving at {url}  (metrics: {url}{spec.metrics_path})")
```

- `t0 = time.perf_counter()` starts a stopwatch. `perf_counter` is monotonic (never jumps backwards) and high-resolution, the right clock for durations.
- `run(cmd, capture=True)`: echo the full `docker run ...` line (so you can copy it), but capture its output, which is just the new container's ID. `check` defaults to `True`, so if Docker fails it raises `subprocess.CalledProcessError`. `main()` catches that and prints `error: command failed (exit N): docker run ...` followed by Docker's captured error text, then exits with status 1 (no traceback).
- `t_started` = how long `docker run` took to return, i.e. "container created and process started". The model is not loaded yet.
- The comment explains the measurement: two timestamps split startup into "container started" and "ready to serve". Stage 3 refines this into a proper cold-start breakdown.
- `url = server_url(cfg, "local")`: `serve` always starts the local container, so it uses the `local` target regardless of `--target`. `health` is that URL plus the backend's health endpoint (`/health` for llama.cpp, which returns 503 while the model loads and 200 once it can serve).
- `wait_until(check, timeout_s, interval_s, retry_on)` calls the `lambda` (a small anonymous function) every 0.1 s. The lambda does one GET with a 1 s timeout and returns `True` on status 200. Before the server listens, the GET raises a connection error; `retry_on=(httpx.HTTPError,)` makes that count as "not yet" instead of crashing. It returns `True` when ready, or `False` after `--timeout` seconds (default 120).
- On timeout we raise `PasError` with the next debugging step (`docker logs pas-local`). The container is left running so you *can* read its logs.
- The final prints report both durations (`time.perf_counter() - t0` is total time to ready) and where to reach the server (`url`) and its Prometheus-format metrics page.

### Lines 135–137: `pas stop`

```python
def cmd_stop(cfg: Config, args) -> None:
    run(["docker", "rm", "-f", CONTAINER], echo=False, capture=True, check=False)
    print(f"removed {CONTAINER}")
```

- The same quiet, non-failing `docker rm -f` as in `serve`. It prints "removed" even if there was nothing to remove: `stop` only promises "afterwards no container exists", which is idempotent.

### Lines 140–152: `_smoke`: one connection, three calls

```python
async def _smoke(cfg: Config, args) -> None:
    backend = get_backend(cfg)
    spec = backend.container_spec()
    base = server_url(cfg, args.target)
    # One TCP connection, reused for all three calls. A Kubernetes Service
    # (kube-proxy) picks a backend pod per *connection*, not per request, so
    # this keeps metrics-before, the request and metrics-after on the same pod.
    # (Load tests do the opposite: client.no_reuse_client.)
    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
    async with httpx.AsyncClient(timeout=httpx.Timeout(REQUEST_TIMEOUT_S, connect=5), limits=limits) as client:
        before = parse_prometheus_text((await client.get(base + spec.metrics_path)).text)
        res = await stream_completion(client, base, backend, args.prompt, args.max_tokens)
        after = parse_prometheus_text((await client.get(base + spec.metrics_path)).text)
```

- `async def` defines a *coroutine*: a function that can pause at each `await` (while waiting on the network) without blocking a thread. `stream_completion` in `client.py` is async, so the code that calls it must be too.
- `backend`, `spec`, `base`: the backend object (needed to build the request and parse the streamed reply), its container spec (for the metrics path), and the server URL for the chosen `--target` (`local`: the `pas serve` container; `cluster`: the Kubernetes Service).
- The comment explains a subtle point. A Kubernetes Service is implemented by *kube-proxy*, which programs the node's packet rules so that each new TCP *connection* to the Service address is sent to one ready pod chosen at random. All HTTP requests on that connection then go to the same pod. With 3 pods, three separate connections could hit three different pods, and "metrics before / after" would be read from a pod that never saw the request.
- `httpx.Limits(max_connections=1, max_keepalive_connections=1)`: the client may open at most one connection and keep it open between requests (*keep-alive*: HTTP/1.1 reuses the TCP connection instead of closing it after each response). So all three calls share one connection and therefore one pod. Load tests want the opposite (fresh connections so the Service spreads load), hence `client.no_reuse_client()`, which the last comment line points to: a client that opens a new connection for every request.
- `async with httpx.AsyncClient(...) as client:` creates the client and guarantees its connections are closed when the block ends. `httpx.Timeout(REQUEST_TIMEOUT_S, connect=5)`: up to 300 s for reading (long CPU generations are legitimate) but 5 s to connect (a missing server should fail fast).
- `before`: GET the server's `/metrics` page and parse the text format into `{metric name: value}`. `await` pauses until the response arrives.
- `res = await stream_completion(...)`: send one streamed completion and record timings (time to first token, gaps between tokens, total) in a `RequestResult`.
- `after`: read the metrics again, so the difference shows what the server itself counted for this request.

### Lines 154–166: Report the client-side timings

```python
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

- If the request failed (HTTP error, broken stream, no `finish_reason`), stop with a `PasError` carrying the reason.
- The comment matters for measurement hygiene: printing happens only after the request is complete, so slow terminal output can't sneak into the timings.
- Prompt and response are printed between headers (`\n` is a newline; `.strip()` trims surrounding whitespace).
- `prompt tokens` / `completion tokens` come from the server's usage report. `finish_reason` tells why generation stopped (`length` = hit `max_tokens`).
- `token chunks seen`: how many streamed events carried tokens; normally one per token.
- `TTFT` (time to first token) is the latency the user feels before anything appears. `* 1000` converts seconds to milliseconds; `:.1f` prints one decimal.
- `TPOT` (time per output token) is the average gap between tokens after the first. It is `None` when fewer than 2 tokens arrived, hence the `if`. `1 / tpot` converts it to tokens per second for this single stream.
- `end-to-end`: total time from sending the request to the last byte.

### Lines 168–175: Server-side metrics, in canonical names

```python
    print("\n--- canonical metrics (server-side, after the request) ---")
    canon_before, canon_after = backend.canonical_metrics(before), backend.canonical_metrics(after)
    for m, v in canon_after.items():
        kind = f"counter, +{v - canon_before.get(m, 0.0):g}" if m.endswith("_total") else "gauge"
        print(f"{m:26s}= {v:g}   ({kind})")
    missing = [m.value for m in Metric if m not in backend.metric_map]
    if missing:
        print(f"not exposed by {backend.name}: {', '.join(missing)}")
```

- Each backend exposes metrics under its own names (`llamacpp:tokens_predicted_total`, ...). `backend.canonical_metrics(samples)` translates them into the project's backend-independent names (the `Metric` enum), so this code works unchanged for vLLM later.
- `canon_before, canon_after = a, b` is tuple assignment: two variables in one line.
- `for m, v in canon_after.items()` walks each metric and its value. By Prometheus convention a name ending in `_total` is a *counter* (only ever goes up), so the interesting number is the increase during the request (`+{after - before}`); anything else is a *gauge* (a current level, e.g. running requests). `Metric` is a `StrEnum`, so string methods like `.endswith` work on it directly.
- `f"{m:26s}= ..."` pads the name to 26 characters so the values line up in a column; `:g` prints numbers compactly (`64.0` becomes `64`).
- `missing` lists canonical metrics this backend does not expose at all (for CPU llama.cpp: KV-cache usage and preemptions). Printing them is a reminder that "missing" is not "zero".

### Lines 177–187: Sanity checks that fail loudly

```python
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
```

- `problems` collects every failed check, so you see all of them at once instead of only the first.
- Check 1: the client asks the server to ignore the end-of-sequence token (`ignore_eos=True` in `client.py`), which forces exactly `max_tokens` output tokens. If the count differs, the server ignored that, and every latency comparison would mix different output lengths.
- Check 2: the server's own counter of generated tokens must have grown by exactly what the client received. A mismatch means the two sides measure different things, or (behind a Service) that the metrics came from a different pod. This is why the single connection above matters.
- `canon_after.get(gen, 0)` returns 0 if the metric is absent, so a missing metric also shows up as a mismatch rather than a crash.
- `"; ".join(problems)` glues the messages into one line. If there are none, print `checks: OK`.

### Lines 190–191: `cmd_smoke`: bridge from normal code to async

```python
def cmd_smoke(cfg: Config, args) -> None:
    asyncio.run(_smoke(cfg, args))
```

- `main()` is ordinary (synchronous) code, but `_smoke` is a coroutine. `asyncio.run(...)` creates an event loop (the scheduler that runs coroutines and resumes them when their network data arrives), runs `_smoke` to completion, then closes the loop. That's the standard way to enter async code from a plain function.

### Lines 194–200: `cmd_cluster`: lazy import and a dispatch dict

```python
def cmd_cluster(cfg: Config, args) -> None:
    from pas.deploy import cluster   # imported lazily: only cluster commands need it

    if args.action == "render":
        print(cluster.render(cfg))
    else:
        {"up": cluster.up, "down": cluster.down, "status": cluster.status}[args.action](cfg)
```

- `from pas.deploy import cluster` inside the function is a *lazy import*: the cluster module (and what it pulls in: YAML generation, Helm values, the Prometheus client) is only loaded when you actually run a `cluster` command. Stage 1 commands start a little faster and don't depend on it.
- `render` is special because it returns a string to print; the other actions do their own printing.
- `{"up": cluster.up, ...}[args.action](cfg)` is a *dispatch dict*: a dictionary from action name to function, indexed by the chosen action, and the resulting function is called with `cfg`. It's a compact replacement for an `if/elif` chain. argparse already restricts `action` to the four allowed values (line 243), so the lookup cannot fail.

### Lines 203–209: `cmd_profile`: the two Stage 3 profilers

```python
def cmd_profile(cfg: Config, args) -> None:
    if args.what == "startup":
        from pas.profiling.startup import profile_startup
        profile_startup(cfg)
    else:
        from pas.profiling.capacity import profile_capacity
        profile_capacity(cfg, args.target)
```

- `cmd_profile` runs one of the two measurement tools from `src/pas/profiling/`. `args.what` is the positional argument after `profile` (`startup` or `capacity`; argparse allows nothing else, so `else` means `capacity`).
- The imports are lazy, as in `cmd_cluster`: the profilers pull in the cluster code, the load generator and the results writer, which other commands do not need.
- `profile_startup(cfg)` takes no target: measuring a replica's startup means creating new replicas, which only the cluster can do (it scales the Deployment from 1 to 2 and back), so it always works on the cluster.
- `profile_capacity(cfg, args.target)` passes the target on: capacity can be measured on the local container (`--target local`, the default) or on one replica in the cluster (`--target cluster`).
- When they measure the cluster, both profilers first apply their own config to it: they re-apply the model-server Deployment from the loaded config (`apply_model_server` in `cluster.py`) and wait until exactly one replica is running. Why: the cluster might still be running with settings from an earlier `pas cluster up` (other threads, no emulated delay), and the results folder records the config *loaded by this command*. Applying it first makes the recorded config and the measured server the same thing. With `--target local` the capacity profiler cannot do that (it does not start containers); it only checks that `/health` answers, so start `pas serve` with the same `-c`/`--set` options first. Both profilers also refuse to run on battery (`experiment.require_ac_power`).

### Lines 212–217: `main()`: shared options in a parent parser

```python
def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-c", "--config", action="append", default=[], help="override YAML file (repeatable)")
    common.add_argument("--set", action="append", default=[], help="override one value: key.path=value (repeatable)")
    common.add_argument("--target", choices=["local", "cluster"], default="local",
                        help="which model server to talk to: the `pas serve` container or the Kubernetes Service")
```

- `main(argv=None) -> int`: `argv` lets tests pass arguments as a list; `None` means "use the real command line" (`sys.argv[1:]`). It *returns* an exit status instead of exiting, which makes it testable; line 270 (and the console-script wrapper that `uv run pas` uses) turns the return value into the process exit code. By Unix convention, 0 means success and anything else failure, which is what shell scripts and CI check.
- `common` is a parser that is never used on its own; it only holds the options every subcommand shares. `add_help=False` stops it from adding its own `-h/--help`, which would clash with each subcommand's.
- `action="append", default=[]`: the flag can be repeated, and each use adds to a list (`-c a.yaml -c b.yaml` gives `["a.yaml", "b.yaml"]`). Later files override earlier ones in `load_config`.
- `--set key.path=value` works the same way for single values, e.g. `--set cluster.scrape_interval_s=10`.
- `--target` with `choices=["local", "cluster"]` accepts only those two words (argparse rejects anything else and lists the choices in `--help`), read as `args.target`. `default="local"` keeps Stage 1 behavior: without the flag, commands talk to the `pas serve` container. It replaced the earlier `--host-port` option (a raw port number): naming *which* server you mean, and keeping the port numbers in the config, means you cannot point a command at a wrong port by typo, and the ports have one source of truth.

### Lines 219–237: Top-level parser and the simple subcommands

```python
    p = argparse.ArgumentParser(prog="pas", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("config", parents=[common]).set_defaults(fn=cmd_config)
    sub.add_parser("fetch-model", parents=[common]).set_defaults(fn=cmd_fetch_model)
    sub.add_parser("fetch-trace", parents=[common]).set_defaults(fn=cmd_fetch_trace)
    tr = sub.add_parser("trace", parents=[common])
    tr.add_argument("action", choices=["stats"])
    tr.set_defaults(fn=cmd_trace)
    rp = sub.add_parser("replay", parents=[common])
    rp.add_argument("--session-check", action="store_true",
                    help="first re-measure the profile's reference point and save it with the results (~1.5 min)")
    rp.set_defaults(fn=cmd_replay)
    an = sub.add_parser("analyze", parents=[common])
    an.add_argument("runs", nargs="+", help="replay results folders, e.g. results/*_replay_stage4")
    an.set_defaults(fn=cmd_analyze)
    sp = sub.add_parser("serve", parents=[common])
    sp.add_argument("--timeout", type=float, default=120, help="seconds to wait for the model to load")
    sp.set_defaults(fn=cmd_serve)
    sub.add_parser("stop", parents=[common]).set_defaults(fn=cmd_stop)
```

- `prog="pas"` sets the name shown in usage messages. `description=__doc__` reuses the module docstring as help text, and `RawDescriptionHelpFormatter` keeps its line breaks and indentation (the default formatter would re-wrap it into one paragraph).
- `add_subparsers(dest="cmd", required=True)` enables git-style subcommands (`pas serve`, `pas smoke`). The chosen name is stored in `args.cmd`, and `required=True` makes plain `pas` an error instead of doing nothing.
- `sub.add_parser("config", parents=[common])` creates the `config` subcommand and copies in all options of `common`. Because they live on each subcommand, you write them after the command name: `uv run pas smoke --target cluster`, not `uv run pas --target cluster smoke`.
- `.set_defaults(fn=cmd_config)` stores a value in the parsed result even though no flag sets it: after parsing `pas config`, `args.fn` is the function `cmd_config`. This is how `main()` knows which function to call without any `if args.cmd == ...` chain.
- `fetch-trace` (Stage 4) needs no options of its own. `replay` (Stage 4) has one: `--session-check`. `action="store_true"` makes it an on/off switch that takes no value: `args.session_check` is `True` if the flag was typed and `False` otherwise. As with `serve` below, the parser is kept in a variable (`rp`) so the option can be added before `set_defaults`. `trace` takes a positional `action` whose only choice today is `stats`; making it a choice now leaves room for more trace subcommands without changing the command's shape (it works like `cluster` and `profile` below).
- `analyze` (Stage 4) takes a positional argument `runs` with `nargs="+"`: *one or more* values, collected into a list (`args.runs`). With `nargs="+"`, `pas analyze` with no folder is an argparse error ("the following arguments are required: runs"), so a forgotten folder is caught before anything runs. `help=` gives the text shown by `pas analyze --help`, including an example glob pattern.
- `serve` gets one extra option, `--timeout` (float seconds to wait for health), so its parser is kept in a variable `sp` to add it before `set_defaults`.

### Lines 238–247: `smoke`, `cluster` and `profile` subcommands

```python
    sm = sub.add_parser("smoke", parents=[common])
    sm.add_argument("--prompt", default="Explain in one paragraph why the sky is blue.")
    sm.add_argument("--max-tokens", type=int, default=64)
    sm.set_defaults(fn=cmd_smoke)
    cl = sub.add_parser("cluster", parents=[common])
    cl.add_argument("action", choices=["up", "down", "status", "render"])
    cl.set_defaults(fn=cmd_cluster)
    pr = sub.add_parser("profile", parents=[common])
    pr.add_argument("what", choices=["startup", "capacity"])
    pr.set_defaults(fn=cmd_profile)
```

- `smoke` adds `--prompt` (text, with a default) and `--max-tokens` (integer, default 64; read as `args.max_tokens`).
- `cluster` adds a *positional* argument `action` (no dashes, so it's required and identified by position: `pas cluster up`). `choices=[...]` makes argparse reject anything else with a clear error and lists the choices in `--help`.
- `profile` (Stage 3) works the same way: a required positional argument `what` (`startup` or `capacity`), dispatched to `cmd_profile`. Like every subcommand it inherits `-c`, `--set` and `--target` from `common`, so `uv run pas profile capacity --target cluster --set profiling.capacity.max_step_s=60` works.

### Lines 249–270: Parse, load config, run, map errors to exit codes

```python
    args = p.parse_args(argv)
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

- `p.parse_args(argv)` parses the command line. On bad input (unknown command, `--max-tokens abc`) argparse prints an error and exits with status 2 itself; we never get past this line.
- Inside `try`: load the config (base + `-c` files + `--set`s, validated) and call the chosen command. Loading happens here, once, for every command, so every command uses the same config pipeline.
- `except PasError`: an *expected* failure (model missing, server not ready, cluster drift). Print a clean `error: ...` line to standard error (`file=sys.stderr`, the stream for diagnostics, kept separate from normal output) and return 1. No traceback, because the message already says what to do.
- `except pydantic.ValidationError`: the config failed validation (wrong type, unknown key, a value out of range). Pydantic's message names the bad field, so it's printed as-is.
- `except subprocess.CalledProcessError`: a shell command run through `util.run` (with its default `check=True`) exited with a non-zero status, e.g. `kubectl` can't reach the cluster or `helm` fails. That's usually an environment problem, not a bug in pas, so it gets a clean message: the exit code (`e.returncode`), the command (`e.cmd`, a list, joined with spaces), and, when the output was captured (`capture=True`), the last 2000 characters of its error output (`e.stderr`). Before this was added (found while writing this walkthrough), such failures showed a long Python traceback.
- Any other exception is deliberately *not* caught: it is a bug, and the full traceback is what you need to fix it.
- `return 0`: success.
- `if __name__ == "__main__":` is true only when the file is run directly (`python -m pas.cli`), not when imported. `sys.exit(main())` exits the process with `main()`'s return value as the exit status.

### Design notes

- **Thin CLI, logic elsewhere.** Commands are short and delegate to modules that scripts and tests also use (`config`, `client`, `backends`, `deploy.cluster`, `trace`, `replay`, `analysis`). The CLI adds only argument parsing and printing.
- **One config path for everything.** Every subcommand gets `-c`/`--set` via `parents=[common]`, and `main()` loads the config before dispatching. A manual `pas smoke` and an experiment can't silently use different settings.
- **One container spec.** `serve` and the Kubernetes Deployment are both built from `backend.container_spec()`, including the CPU budget, so laptop-Docker numbers and cluster numbers are comparable.
- **Expected vs unexpected errors.** `PasError`, `ValidationError` and `CalledProcessError` (a failed external command such as `docker run` or `kubectl`) become short messages with exit code 1; everything else keeps its traceback. A pitfall of this split: failures from `httpx` (e.g. a 404 in `fetch-model` or `fetch-trace`, or `pas smoke` against a port where nothing listens) still show tracebacks, which is noisy but honest.
- **Measurement hygiene in `smoke`.** One keep-alive connection (so all calls hit the same pod behind a Service; NOTES.md Stage 2 "Other changes"), forced output length, print-after-measure, and a client-vs-server token-count check. These turn silent measurement bugs into loud failures. Note: `smoke` reads `/metrics` directly from the server, not via Prometheus, so it is not affected by the Prometheus scrape lag described in NOTES.md.
- **Crude cold-start timing.** `serve` reports only two timestamps (`docker run` returned; health 200), and a single run on a laptop is noisy. `pas profile startup` (Stage 3) does the real breakdown, over many runs, in the cluster.
- **Targets, not ports.** `--target local|cluster` names a server; the port numbers live once in the config (`backend.local_host_port`, `cluster.llm_host_port`) and `server_url()` combines them. Pitfall: `serve` always uses the local port, and `profile startup` always uses the cluster, whatever `--target` says.

## `src/pas/deploy/cluster.py`

**What this file is for.** It drives the external tools that build and manage the local Kubernetes testbed: `kind` (Kubernetes-in-Docker: a whole Kubernetes "node" running as one Docker container), `kubectl` (the Kubernetes command-line client), `helm` (a package manager that installs bundles of Kubernetes objects called *charts*) and `docker`. `up()` creates or updates everything in six numbered steps; `status()`, `render()` and `down()` inspect, print and delete. It also holds small reusable helpers (`scale`, `restore_base_config`, `wait_rollout`, `apply_model_server`, `pods`, `is_ready`, `ready_pods`, `wait_settled`, `wait_idle`, `drop_page_cache`, `wait_for_scrape_targets`) that experiment scripts, the Stage 3 profilers and the Stage 4 replayer use.

**Where it fits.** `cli.py`'s `cmd_cluster` calls `up`, `down`, `status` and `render`. `scripts/stage2/scaledown_inflight.py` imports `scale`, `wait_rollout` and `wait_for_scrape_targets`; the profilers in `src/pas/profiling/` import `apply_model_server`, `wait_settled`, `cluster_exists`, `pods`, `scale` and `drop_page_cache`; `src/pas/replay.py` imports `apply_model_server`, `cluster_exists`, `wait_settled`, `wait_idle` and `wait_for_scrape_targets`; `scripts/stage3/measure_all.py` and `scripts/stage4/replay_fixed.py` call `restore_base_config` when they finish; and `tests/test_stage2_manifests.py` tests `cluster_drift` with a faked `run`. It does not write any Kubernetes YAML by hand: the objects come from `deploy/manifests.py` (`kind_config`, `llm_manifests`, `APP`, `scrape_pool_prefix`) and `deploy/monitoring.py` (Helm values, Grafana dashboard ConfigMap, release name and namespace). It reads Prometheus through `pas/prom.py` (`Prometheus`, `namespace_selector`) and runs commands through `pas/util.py` (`run`, `wait_until`, `PasError`).

### Lines 1–10: Module docstring: idempotency and explicit contexts

```python
"""Create, inspect and delete the local kind cluster.

`pas cluster up` is idempotent: running it again changes nothing that is
already right. Kubernetes encourages this style. `kubectl apply` and
`helm upgrade --install` both mean "make it look like this", not "create".

Every kubectl/helm call passes the context explicitly (kind-<name>), so pas
can never modify another cluster your kubeconfig knows about, such as the
GPU cluster later.
"""
```

- *Idempotent* means "running it twice has the same effect as running it once". `pas cluster up` on a healthy cluster changes nothing; on a half-built one it finishes the job. This is safe to re-run after any failure.
- Kubernetes is built for this: `kubectl apply` sends the desired state of an object, and the API server creates it if missing or updates it if different. `helm upgrade --install` likewise installs a release if absent, or upgrades it to match. Both are "make it look like this", not "create" (which would fail on the second run).
- Your kubeconfig file (`~/.kube/config`) can know many clusters; each entry is a *context* (cluster address + credentials). kubectl uses the "current" context by default, which can change behind your back (e.g. another tool switches it). Passing `--context kind-pas` on every call means pas only ever touches its own kind cluster. kind names the context `kind-<cluster name>`.

### Lines 12–31: Imports and the Helm repository

```python
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager

import httpx
import yaml

from pas.config import Config, load_config
from pas.deploy import monitoring
from pas.deploy.manifests import APP, kind_config, llm_manifests, scrape_pool_prefix
from pas.prom import Prometheus, namespace_selector
from pas.util import PasError, run, wait_until

HELM_REPO = ("prometheus-community", "https://prometheus-community.github.io/helm-charts")
```

- `json` parses the JSON output of `docker inspect`, `crictl` and `kubectl -o json`. `shutil.which` checks whether a program is on your `PATH`. `subprocess` is needed directly (not only via `run`) for the two-process pipe in `load_image`. `tempfile` makes temporary files. `time` provides `time.monotonic()`, the clock `wait_idle` uses to measure how long the cluster has been idle. `Iterator` is a type hint for the generator in `_yaml_file`; `contextmanager` turns a generator into a `with`-statement helper.
- `httpx` is imported for its exception type (`httpx.HTTPError`), which Prometheus calls may raise. `yaml` (PyYAML) writes YAML.
- From this project: `Config`, plus `load_config` (used by `restore_base_config` to load `configs/base.yaml` with no overrides); `monitoring` (Helm values and dashboard); `manifests` (`APP` = `"llm-server"`, the label shared by the Deployment, Service and PodMonitor; `kind_config`; `llm_manifests`; `scrape_pool_prefix`); the `Prometheus` API client and `namespace_selector` (the PromQL `namespace="llm"` matcher, used by `wait_idle`); and the `util` helpers.
- `HELM_REPO` is a tuple `(name, URL)` of the Helm chart repository that publishes `kube-prometheus-stack`. A Helm *repository* is a web server hosting packaged charts; adding it locally under a name lets you refer to `prometheus-community/kube-prometheus-stack`. Keeping both parts together means the name used in `helm repo add` and in the chart reference (line 313) can't disagree.

### Lines 34–38: `to_yaml`: objects to multi-document YAML

```python
# ------------------------------------------------------------------ helpers

def to_yaml(*objs: dict) -> str:
    """One or more objects as a multi-document YAML string (documents separated by ---)."""
    return yaml.safe_dump_all(objs, sort_keys=False)
```

- The comment line is just a visual section divider.
- `*objs: dict` accepts any number of dicts (`to_yaml(a)` or `to_yaml(a, b, c)`).
- `yaml.safe_dump_all` writes each object as its own YAML *document*, separated by `---`. kubectl accepts many objects in one stream that way. `safe_` means it only emits plain types (dicts, lists, strings, numbers). `sort_keys=False` keeps the insertion order, so `apiVersion` and `kind` stay at the top as humans expect, instead of being alphabetized.

### Lines 41–47: `_yaml_file`: a temporary file for tools that need a path

```python
@contextmanager
def _yaml_file(obj: dict) -> Iterator[str]:
    """A temporary YAML file holding `obj`, for tools that only accept a file path (kind, helm)."""
    with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
        f.write(to_yaml(obj))
        f.flush()
        yield f.name
```

- `@contextmanager` converts this generator function into something usable with `with`: code before `yield` runs on entering the `with` block, the yielded value is what `as` binds to, and code after `yield` (here, closing the inner `with`) runs on leaving, even if an error occurred.
- `kind create cluster --config` and `helm -f` need a file path; they can't take YAML from Python directly. So we write a temporary file.
- `tempfile.NamedTemporaryFile("w", suffix=".yaml")` creates a uniquely named file in the system temp folder, opened for text writing, and deletes it automatically when closed. The `.yaml` suffix keeps tools that look at the extension happy.
- `f.flush()` is essential: Python buffers writes in memory and only pushes them to the file later. Without the flush, kind or helm (separate processes) could open the file and find it empty or partial.
- `yield f.name` hands the path to the caller while the file still exists. When the caller's `with` block ends, the file is closed and deleted, leaving no clutter.

### Lines 50–57: `kubectl` and `node_container` helpers

```python
def kubectl(cfg: Config, *args: str) -> list[str]:
    """A kubectl command pinned to this cluster's context."""
    return ["kubectl", "--context", cfg.cluster.context, *args]


def node_container(cfg: Config) -> str:
    """Name of the Docker container that *is* the kind node."""
    return f"{cfg.cluster.name}-control-plane"
```

- `kubectl(cfg, *args)` returns a command list starting `kubectl --context kind-pas ...`. Every kubectl call in this file goes through it, so the "always pin the context" rule from the docstring lives in one place.
- `node_container` returns `<cluster name>-control-plane`: kind names the Docker container that *is* the node this way. A *control-plane* node runs Kubernetes' own components (API server, scheduler, etc.); in this single-node cluster it also runs our pods.

### Lines 60–62: `cluster_exists`

```python
def cluster_exists(cfg: Config) -> bool:
    out = run(["kind", "get", "clusters"], echo=False, capture=True, check=False).stdout
    return cfg.cluster.name in out.split()
```

- `kind get clusters` prints one cluster name per line. `check=False` because the output is all we need, and it shouldn't crash pas if kind complains.
- `out.split()` turns the output into a list of names, and `in` tests exact membership. A plain substring test (`"pas" in out`) would wrongly match a cluster named `pas2`.

### Lines 65–68: `scale`

```python
def scale(cfg: Config, replicas: int) -> None:
    """Set the Deployment's replica count. This one number is what every autoscaler changes."""
    run(kubectl(cfg, "-n", cfg.cluster.namespace, "scale", f"deployment/{APP}", f"--replicas={replicas}"),
        echo=False, capture=True)
```

- `scale` runs `kubectl -n llm scale deployment/llm-server --replicas=N`. `-n` picks the namespace (a named partition of the cluster; ours is `llm`). The docstring's point is central to the whole project: whatever the policy (HPA, KEDA, our controller), autoscaling ultimately means changing this one number on the Deployment. It's quiet (`echo=False, capture=True`) because scripts call it in the middle of timed experiments.

### Lines 71–81: `restore_base_config`: undo an experiment's changes

```python
def restore_base_config() -> None:
    """Put the cluster back as configs/base.yaml describes it, including the replica count.

    `kubectl apply` leaves the replica count alone when it hasn't changed in
    the manifest (it was changed with `kubectl scale`), so it is set explicitly.
    Measurement scripts call this in `finally`, so a crash never leaves e.g.
    4 replicas holding 16 CPUs.
    """
    base = load_config()
    apply_model_server(base)
    scale(base, base.cluster.initial_replicas)
```

- Experiments change the cluster: a replay at 4 replicas, a profile with different `threads`. This function puts it back to the state `configs/base.yaml` describes. It takes no `cfg` argument on purpose: the target is always the base config, not whatever variant the experiment ran with.
- The docstring explains a Kubernetes subtlety. `kubectl apply` does a *three-way merge*: it compares the new manifest, the manifest it applied last time, and the live object, and only changes fields whose value *in the manifest* changed. `kubectl scale` changes the live replica count without touching the manifest. So if the manifest said 1 replica both times, `apply` sees no change and leaves the live count at 4. Calling `scale` explicitly closes that gap.
- Why it matters: each replica reserves 4 CPUs (`hardware.cpus`), so 4 leftover replicas hold 16 CPUs and slow down everything run next on the laptop, including the next measurement, without any error.
- *`finally`*: in Python, a `try: ... finally: ...` block runs the `finally` part whether the `try` part finished normally, raised an exception, or was interrupted with Ctrl-C. The measurement scripts (`scripts/stage3/measure_all.py`, `scripts/stage4/replay_fixed.py`) call this there, so even a crashed run leaves the cluster in its base state.
- `base = load_config()` loads `base.yaml` with no override files and no `--set` values; `apply_model_server(base)` makes the Deployment match it (image, threads, CPUs, ...); `scale(base, base.cluster.initial_replicas)` sets the count (1 in `base.yaml`).

### Lines 84–87: `wait_rollout`

```python
def wait_rollout(cfg: Config, timeout_s: int = 180) -> None:
    """Block until the Deployment's desired replicas all exist and are ready."""
    run(kubectl(cfg, "-n", cfg.cluster.namespace, "rollout", "status", f"deployment/{APP}",
                "--timeout", f"{timeout_s}s"))
```

- `wait_rollout` runs `kubectl rollout status deployment/llm-server --timeout 180s`, which blocks until the Deployment has the desired number of updated, ready replicas (and prints progress lines). If the timeout passes, kubectl exits non-zero, and `run` (with `check=True` by default) raises.

### Lines 90–99: `apply_model_server`: make the cluster match this config

```python
# ------------------------------------------------------------ cluster state

def apply_model_server(cfg: Config, manifests: list[dict] | None = None) -> None:
    """Make the model-server objects match `cfg` (kubectl apply), then wait for the rollout.

    Measurements call this first, so the replicas they measure were deployed
    from exactly the config saved with their results.
    """
    run(kubectl(cfg, "apply", "-f", "-"), input=to_yaml(*(manifests or llm_manifests(cfg))))
    wait_rollout(cfg)
```

- The comment line is a section divider: the functions below read or change the state of the running cluster.
- `apply_model_server` (Stage 3) applies the model-server objects (Namespace, Deployment, Service, PodMonitor) for the given config and waits until the rollout is done. Before Stage 3 these two calls were steps 5 and 6 of `up`; they were moved here so that the profilers can use them too.
- The docstring gives the reason. A results folder stores the config the measuring command loaded. If the cluster were still running from an older `pas cluster up` with different settings (say, `emulated_startup_delay_s: 0` when the profile asked for 45 s), the stored config would describe something that was not measured. Applying first makes them match. If nothing changed, `kubectl apply` changes nothing (idempotent) and the call returns quickly. If the pod template changed, Kubernetes replaces the pods, and `wait_rollout` waits for that.
- `manifests: list[dict] | None = None` lets a caller pass objects it already built (`up` builds them early to validate the config, see below); `manifests or llm_manifests(cfg)` uses them if given, otherwise generates them from `cfg`. `*(...)` unpacks the list so each object becomes its own YAML document.
- `kubectl apply -f -` reads the YAML from standard input, which `run(..., input=...)` provides.

### Lines 102–111: `cluster_drift`: compare the live node with the config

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
```

- This function checks the opposite direction from `apply_model_server`: settings that *cannot* be applied to an existing cluster. *Drift* = the running system no longer matches the configuration. kind fixes port mappings, mounts and the node image when it creates the node container; they can't be changed afterwards. Before this check existed, an edited port in the config was silently ignored on an existing cluster (NOTES.md, Stage 2 code review finding 6).
- `docker inspect <container>` prints a JSON *array* describing the container; `[0]` takes the only element. Key fields used below: `HostConfig.PortBindings` (published ports), `Mounts` (bind mounts) and `Config.Image` (the image it was created from).
- `want` is the node definition we *would* create today, from the same `kind_config` used by `kind create cluster`. So the check compares against exactly what `up` would ask for.
- `problems` collects human-readable differences.

### Lines 112–116: Port mappings

```python
    bound = {(b["HostIp"], int(b["HostPort"]), int(cport.split("/")[0]))
             for cport, binds in (info["HostConfig"]["PortBindings"] or {}).items() for b in binds or []}
    for m in want["extraPortMappings"]:
        if (m["listenAddress"], m["hostPort"], m["containerPort"]) not in bound:
            problems.append(f"port {m['listenAddress']}:{m['hostPort']} -> {m['containerPort']} is not mapped")
```

- `PortBindings` looks like `{"30080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8000"}], ...}`: container port with protocol as the key, a list of host bindings as the value.
- The *set comprehension* `{... for cport, binds in ... for b in binds or []}` flattens that into a set of `(host IP, host port, container port)` tuples. `int(b["HostPort"])` converts Docker's string to a number, and `cport.split("/")[0]` drops the `/tcp` suffix. `or {}` and `or []` guard against Docker reporting `null` for an empty value.
- Then each wanted mapping (from `extraPortMappings`: listen address, host port, container port) must be in that set, or a problem is recorded. E.g. if the config says Grafana is on host port 3001 but the node was created with 3000, `up` would otherwise print a URL that doesn't work.

### Lines 117–123: Mounts and node image

```python
    mounts = {(mt["Source"], mt["Destination"]) for mt in info["Mounts"]}
    for m in want["extraMounts"]:
        if (m["hostPath"], m["containerPath"]) not in mounts:
            problems.append(f"mount {m['hostPath']} -> {m['containerPath']} is missing")
    if cfg.cluster.node_image and info["Config"]["Image"] != cfg.cluster.node_image:
        problems.append(f"node image is {info['Config']['Image']}, config wants {cfg.cluster.node_image}")
    return problems
```

- `mounts`: the set of `(host path, path inside the node)` pairs from `docker inspect`. Each wanted `extraMounts` entry (the model folder mounted at `/models`) must be present.
- The image check only runs when the config pins `node_image`; `null` means "kind's default", which has nothing to compare against.
- Returns the list; empty means no drift. Note it only checks that wanted settings are present; extra ports or mounts on the node are not reported.

### Lines 126–134: `image_in_node`: is the image already inside the node?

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
```

- Images on your laptop live in Docker's store. Pods in the kind node are run by *containerd* (the container runtime inside the node), which has its own, separate image store. So "do I have the image" must be asked inside the node.
- `docker exec <node> crictl images -o json` runs `crictl` inside the node container. `crictl` is the command-line client for the CRI (Container Runtime Interface, the API the kubelet uses to talk to containerd), so it lists exactly the images Kubernetes can see.
- `check=False`: if the node isn't running, the output is empty, `json.loads` raises `ValueError` (its `JSONDecodeError` is a subclass), and we return `False`. `KeyError` covers JSON without an `images` key.
- The docstring explains the exact match: each image has a list of `repoTags`, and we test full-string membership in that list. `or []` covers images with no tags (`null`). `any(...)` is true if at least one image matches.

### Lines 137–145: `load_image` docstring: why not `kind load`

```python
def load_image(cfg: Config, image: str) -> None:
    """Copy a local Docker image into the kind node's container runtime (containerd).

    Equivalent to `kind load docker-image`, which fails with Docker 29's
    containerd image store: `docker save` lists every architecture in the
    image index (arm64, ...), only amd64 was downloaded, and kind imports
    with --all-platforms, so it fails with "content digest ... not found".
    Exporting only linux/amd64 avoids that.
    """
```

- Normally you copy an image into a kind node with `kind load docker-image`. With Docker 29's containerd image store that failed (NOTES.md, Stage 2 "Problems hit and fixed"): an image *index* lists variants for several CPU architectures, `docker save` included all of them in the export even though only the amd64 layers were downloaded, and kind imports with `--all-platforms`, so the import looked for layers that didn't exist ("content digest ... not found").
- The fix: export only `linux/amd64` and import it with `ctr` ourselves.

### Lines 146–155: Two processes connected by a pipe

```python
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
```

- The `print` shows the equivalent shell pipeline, so you can see (and run) what this does. `ctr -n k8s.io` in the echo is short for `--namespace=k8s.io` below.
- The comment describes the shape: a *pipe* connects one process's output to another's input, so the image (possibly gigabytes) streams through without being written to disk.
- `tempfile.TemporaryFile()` is an anonymous temp file (opened in binary read/write mode, deleted on close) that will receive `docker save`'s error messages. Why a file and not `stderr=PIPE`: a pipe has a small kernel buffer (typically 64 KiB). Nobody reads `docker save`'s stderr while we wait for the import, so if it wrote a lot there, it would block forever waiting for buffer space. A file never fills up.
- `subprocess.Popen([...], stdout=subprocess.PIPE, stderr=save_err)` *starts* `docker save --platform linux/amd64 <image>` and returns immediately without waiting. `stdout=PIPE` creates a pipe; `save.stdout` is its read end, which we hand to the next process.
- `subprocess.run([...], stdin=save.stdout, ...)` starts the importer with its standard input connected to that read end, and waits for it to finish. The importer is `docker exec -i <node> ctr ...`: `-i` keeps stdin attached so the tar stream flows into the container. Inside, `ctr` is containerd's low-level CLI:
  - `--namespace=k8s.io` is a *containerd namespace* (unrelated to Kubernetes namespaces). The kubelet only sees images in `k8s.io`; importing into the default namespace would make the image invisible to pods.
  - `images import` reads an image tarball; `-` means "from stdin". `--digests` also records the image under its content digest, and `--snapshotter=overlayfs` unpacks the layers for the overlayfs snapshotter, the way containerd's Kubernetes integration stores them, so the image is ready to run. (These match the flags kind itself uses, minus `--all-platforms`.)
  - `capture_output=True, text=True` collects the importer's output as strings for error messages.

### Lines 156–164: Close the pipe, collect exit codes, verify

```python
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

- `save.stdout.close()`: our Python process also holds a copy of the pipe's read end. Closing it means that when the importer has exited, *no one* holds the read end, so if `docker save` were still writing it would get an error (SIGPIPE / "broken pipe") and stop, instead of blocking forever on a pipe nobody reads. This is the standard pattern from Python's `subprocess` documentation.
- `save_rc = save.wait()` waits for `docker save` to exit and returns its exit code. Waiting also lets the OS clean up the finished process (otherwise it lingers as a "zombie").
- `save_err.seek(0)`: the file position is at the end after writing; rewind to the start before reading.
- If `docker save` failed, raise `PasError` with its error text. `.read()` returns bytes; `.decode(errors='replace')` turns them into text without crashing on invalid bytes. `[-500:]` keeps the last 500 characters, where the actual error usually is. This happens inside the `with` because the temp file is deleted when the block ends.
- Then check the importer's exit code the same way.
- Finally, trust but verify: even after both commands report success, confirm with `image_in_node` that the exact tag is now in the node.

### Lines 167–171: `pods`: every model-server pod as JSON

```python
def pods(cfg: Config) -> list[dict]:
    """All model-server pods, as Kubernetes JSON objects (including ones starting or terminating)."""
    out = run(kubectl(cfg, "-n", cfg.cluster.namespace, "get", "pods", "-l", f"app={APP}", "-o", "json"),
              echo=False, capture=True).stdout
    return json.loads(out)["items"]
```

- `kubectl get pods -l app=llm-server -o json` lists the model-server pods (`-l` filters by label) as JSON. The answer is a "List" object whose `items` field holds one full pod object per pod (metadata, spec, status), returned as Python dicts.
- Unlike `ready_pods`, it filters nothing: the docstring says it includes pods that are still starting or already terminating. The startup profiler needs exactly that (it records which pods exist before scaling up, so it can recognise the new one), and `wait_settled` needs it to see pods that have not gone away yet. Stage 3 split this out of the old `ready_pods` so the kubectl call lives in one place.

### Lines 174–180: `is_ready`: Ready and not terminating

```python
def is_ready(pod: dict) -> bool:
    """Ready condition is True and the pod is not shutting down.

    A terminating (draining) pod can still report Ready=True; it's on its way out, so it doesn't count.
    """
    return ("deletionTimestamp" not in pod["metadata"]
            and any(c["type"] == "Ready" and c["status"] == "True" for c in pod["status"].get("conditions", [])))
```

- `is_ready` decides for one pod object whether it counts as a serving replica. It is a separate function so `ready_pods` and `wait_settled` apply the same rule. Two tests must both pass:
  - `"deletionTimestamp" not in pod["metadata"]`: Kubernetes sets `deletionTimestamp` the moment a pod is asked to terminate. With the `drain` policy, a pod being scaled away keeps running its preStop hook (finishing in-flight requests) and can still report `Ready=True` for many seconds (NOTES.md Stage 2: removed pods stayed Terminating ≈13 s). It's on its way out, so counting it as "ready" would be wrong, e.g. waiting for Prometheus to scrape a pod that is about to vanish.
  - `any(c["type"] == "Ready" and c["status"] == "True" ...)`: a pod's `status.conditions` is a list of `{type, status}` entries; the `Ready` condition is `"True"` (a string, not a boolean) once its readiness probe passes. `.get("conditions", [])` handles a brand-new pod that has no conditions yet.

### Lines 183–185: `ready_pods`: names of the serving pods

```python
def ready_pods(cfg: Config) -> set[str]:
    """Names of model-server pods that are Ready and not shutting down."""
    return {p["metadata"]["name"] for p in pods(cfg) if is_ready(p)}
```

- A set comprehension over `pods(cfg)` that keeps the name of each pod passing `is_ready`. Same result as before Stage 3, now built from the two helpers above. Used by `wait_for_scrape_targets` below.

### Lines 188–197: `wait_settled`: exactly N replicas, all ready

```python
def wait_settled(cfg: Config, replicas: int, timeout_s: float = 300) -> None:
    """Scale to `replicas` and wait until exactly that many pods exist, all ready, none terminating."""
    scale(cfg, replicas)

    def settled() -> bool:
        current = pods(cfg)
        return len(current) == replicas and all(is_ready(p) for p in current)

    if not wait_until(settled, timeout_s, interval_s=0.5, retry_on=(subprocess.CalledProcessError,)):
        raise PasError(f"deployment did not settle at {replicas} ready replicas within {timeout_s:g}s")
```

- `wait_settled` (Stage 3) brings the Deployment to a known, quiet state before a measurement: exactly `replicas` pods, all ready, and none left over from before.
- `scale(cfg, replicas)` sets the desired count first.
- `settled()` is a nested function (closure) that lists all pods and checks two things: the count is exactly `replicas`, and every pod `is_ready`. Counting *all* pods matters. After scaling 2 → 1, a draining pod is still listed (it has a `deletionTimestamp` and is not "ready"), so `settled()` stays false until it is really gone. `wait_rollout` would not wait for that: it only checks that the desired replicas are ready. A leftover draining pod would still hold CPUs and could disturb the next run.
- `wait_until(..., interval_s=0.5, retry_on=(subprocess.CalledProcessError,))` polls every 0.5 s; a failing kubectl call (API server briefly busy) counts as "not yet". On timeout (default 300 s, long enough for a drain), it raises a `PasError` naming the count.
- Used by both profilers (`wait_settled(cfg, 1)` before every startup run and before a capacity sweep on the cluster).

### Lines 200–225: `wait_idle`: wait until no replica has work

```python
def wait_idle(cfg: Config, timeout_s: float = 900) -> bool:
    """Wait until no model-server replica is running or queueing any request (via Prometheus).

    Leftover work from a previous run (e.g. requests whose client already timed
    out, if the server keeps processing them) would otherwise slow down the next
    measurement. Idle must be seen on two checks a full scrape interval apart,
    because Prometheus data is up to one scrape interval old.
    """
    from pas.backends import get_backend
    from pas.backends.base import Metric

    m = get_backend(cfg).metric_map
    sel = namespace_selector(cfg)
    busy = f"sum({m[Metric.RUNNING]}{{{sel}}}) + sum({m[Metric.WAITING]}{{{sel}}})"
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

- `wait_settled` makes sure the right *pods* exist; `wait_idle` makes sure they have no *work* left. The docstring gives the reason: when a client gives up on a request (timeout), the server may keep generating its answer anyway. If the next measurement started then, its first requests would share the CPU with that invisible leftover work and look slower than they are. The Stage 4 replayer calls this before every run.
- It returns `True` once idle and `False` if `timeout_s` (default 900 s = 15 min) passes first; the caller decides what to do (the replayer raises a `PasError` saying the replicas are still busy).
- The two `from ... import` lines inside the function are *local imports*: they run when the function is called. Here they save nothing measurable, because `deploy/manifests.py` (imported at the top) already loads `pas.backends`; they only keep the backend imports next to the one function in this file that uses them. (Python caches imported modules, so a repeated import is just a lookup.)
- `m = get_backend(cfg).metric_map` gets the server's metric names (for llama.cpp `RUNNING` = `llamacpp:requests_processing`, `WAITING` = `llamacpp:requests_deferred`). Using the canonical `Metric` names keeps llama.cpp-specific names out of this file (the "metric names only in `backend.metric_map`" rule).
- `busy` is a PromQL expression: the number of requests being processed plus those waiting for a slot, summed over all replicas in the namespace (`sel` is `namespace="llm"` from `namespace_selector`). The doubled braces `{{` `}}` are literal braces in an f-string. Result: `sum(llamacpp:requests_processing{namespace="llm"}) + sum(llamacpp:requests_deferred{namespace="llm"})`.
- `idle_since` is a list of times at which an idle reading was seen. A list (not a plain variable) is used so the nested function can modify it in place without a `nonlocal` declaration.
- `idle_long_enough()` is the check that `wait_until` calls once per second:
  - `prom.query_scalar(busy) != 0`: `query_scalar` returns `None` when the query has no data (for example no pod is being scraped). `None != 0` is true, so missing data counts as **not idle**: "no data" is unknown, and treating it as idle would let a measurement start on replicas whose state nobody can see. If anything is busy, the idle streak is reset (`idle_since.clear()`) and the answer is "not yet".
  - Otherwise the current time is recorded with `time.monotonic()` (a clock that never jumps, unlike wall-clock time), and the answer is "yes" once the first and the latest idle readings are at least one scrape interval apart (5 s).
  - Why a full scrape interval: Prometheus only knows what it scraped, and its data can be up to one interval old. A single reading of 0 might predate a request that is already running. Readings of 0 that span a whole interval include at least one scrape taken after the streak started, and the streak is broken by any non-zero reading in between.
- `retry_on=(httpx.HTTPError,)`: if Prometheus is briefly unreachable, that counts as "not yet" instead of crashing.
- If the metrics stop being scraped entirely (a pod gone, a scrape failing), the query returns no data and the wait never succeeds; after `timeout_s` it returns False and `replay` stops with an error. Failing loudly beats starting a measurement on replicas whose state is unknown (an earlier version treated no data as idle; a documentation writer caught it).

### Lines 228–235: `drop_page_cache`: force the next model read to come from disk

```python
def drop_page_cache(cfg: Config) -> None:
    """Make Linux forget cached file contents (including the model file), so the next read hits the disk.

    The kind node is a privileged container sharing the kernel with WSL, so
    this clears the cache of the whole WSL VM. It's harmless, just slower afterwards.
    """
    run(["docker", "exec", node_container(cfg), "sh", "-c", "sync; echo 3 > /proc/sys/vm/drop_caches"],
        echo=False, capture=True)
```

- Background: the Linux *page cache* keeps the contents of recently read files in otherwise unused RAM, so the second read of a file comes from memory. After the first replica start, the ~490 MB model file is in the cache, and every later start reads it from RAM ("warm" start). A brand-new GPU node would read it from disk or network ("cold").
- The docstring explains why it runs inside the kind node. A container normally cannot change kernel settings, but the kind node container is *privileged* (it has to be, to run Kubernetes inside). All containers share one Linux kernel with the WSL virtual machine, so emptying the cache from inside the node empties it for the whole WSL VM. Nothing breaks; files are just read from disk again afterwards.
- `docker exec <node> sh -c "sync; echo 3 > /proc/sys/vm/drop_caches"`: `sync` first writes any modified data still in memory to disk (only clean, already-saved pages can be dropped). Writing `3` to the special file `/proc/sys/vm/drop_caches` tells the kernel to drop the page cache (1) plus cached directory and inode data (2); 3 means both. `sh -c` is needed because `;` and `>` are shell syntax.
- Called by the startup profiler before each run when `profiling.startup.drop_page_cache` is true.
- Caveat found in Stage 3: on WSL2 this is not a true cold read. The WSL disk is a virtual-disk file on Windows, and Windows keeps that file in *its own* cache, which Linux cannot drop. So the "cold" condition here still reads mostly from Windows' RAM, and laptop "cold" numbers understate a real cold read.

### Lines 238–240: `scrape_targets`

```python
def scrape_targets(cfg: Config) -> dict[str, str]:
    """{pod: health} of the model-server targets Prometheus is scraping."""
    return Prometheus(cfg).targets(scrape_pool_prefix(cfg))
```

- Asks Prometheus's `/api/v1/targets` endpoint (via `prom.py`, at `localhost:9090`, the port kind forwards from the node) which targets it is scraping, keeps only those in our PodMonitor's scrape pools (names start with `podMonitor/llm/llm-server/`), and returns `{pod name: "up" | "down" | "unknown"}`. `up` means the last scrape succeeded.

### Lines 243–251: `wait_for_scrape_targets` docstring: why minutes

```python
def wait_for_scrape_targets(cfg: Config, timeout_s: float = 300) -> bool:
    """Block until every ready model-server pod is a healthy Prometheus target.

    A newly created PodMonitor takes 1-3 minutes to take effect. The operator
    regenerates Prometheus's config into a Secret, the kubelet copies the
    Secret into the Prometheus pod (it syncs periodically, not instantly), and
    a sidecar then tells Prometheus to reload. Traffic sent before that point
    is served but never recorded, so experiments must wait for this too.
    """
```

- A *PodMonitor* is an object defined by the Prometheus operator (a controller installed by the Helm chart) that says "scrape these pods". Prometheus itself knows nothing about PodMonitors; the docstring traces the chain from object to actual scraping: the operator regenerates Prometheus's config and stores it in a Secret; the kubelet updates the Secret's files inside the Prometheus pod on its own periodic sync (not instantly); a sidecar (helper container) notices the new file and tells Prometheus to reload.
- NOTES.md Stage 2 measured ~3 minutes for a new PodMonitor. Pods added later under an *existing* PodMonitor are found within seconds. The dangerous part: requests sent before scraping starts are served normally but never recorded, so an experiment would quietly undercount.

### Lines 252–261: Poll until every ready pod is scraped

```python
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

- `all_scraped` is a nested function (a *closure*: it can use `cfg` from the enclosing function). It compares the pods that should be scraped (`ready_pods`) with what Prometheus reports.
- `bool(want) and ...`: require at least one ready pod. Without it, `all(...)` over an empty set is `True` (vacuous truth), and we'd declare success with nothing scraped.
- `have.get(p) == "up"` is `False` both for "not a target yet" (`None`) and for failing scrapes.
- `wait_until(..., interval_s=3, retry_on=...)`: check every 3 s, up to `timeout_s` (default 300). The listed exceptions count as "not yet": `httpx.HTTPError` (Prometheus restarting or not yet reachable), `KeyError`/`ValueError` (unexpected or incomplete JSON), `subprocess.CalledProcessError` (a kubectl call failing briefly, e.g. API server busy). Other exceptions still propagate as bugs.
- On success, print which pods are being scraped. Return the boolean and let the caller decide whether "not yet" is fatal (`up` makes it fatal).

### Lines 264–272: `render`: everything pas would create, as text

```python
# ----------------------------------------------------------------- commands

def render(cfg: Config) -> str:
    """All generated YAML, for reading and learning (`pas cluster render`)."""
    return "\n".join([
        "# ---- kind cluster config ----", to_yaml(kind_config(cfg)),
        "# ---- Helm values for kube-prometheus-stack ----", to_yaml(monitoring.helm_values(cfg)),
        "# ---- model-server objects (kubectl apply) ----", to_yaml(*llm_manifests(cfg)),
    ])
```

- Concatenates three labelled YAML sections: the kind cluster config, the Helm values for kube-prometheus-stack, and the model-server objects (Namespace, Deployment, Service, PodMonitor). Lines starting with `#` are YAML comments, so the output is still valid YAML to read.
- It calls the very same generator functions as `up`, so what you read with `uv run pas cluster render` is exactly what gets applied. It touches no cluster, so it's always safe to run.

### Lines 275–285: `up` preflight checks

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
```

- Fail fast, before changing anything: `shutil.which(t)` returns `None` when a tool isn't installed, and the list comprehension collects every missing one into one message.
- `cfg.model.require_local_path()` raises `PasError` if the weights haven't been downloaded; pods would otherwise start and crash on a missing model file.
- `c = cfg.cluster` is just a shorter name used below.
- `manifests = llm_manifests(cfg)` and `dashboard = monitoring.dashboard_configmap(cfg)` build every Kubernetes object now, although they are only applied in steps 4 and 5. Building them runs all remaining validation (for example `DrainParams` rejecting a typo in `request_action.params`). So a bad config fails here, in a second, instead of after the cluster and the monitoring stack were already created. Steps 4 and 5 then apply these same objects instead of building them again.

### Lines 287–300: Step 1: the kind cluster

```python
    print("[1/6] kind cluster (a Kubernetes node running as a Docker container)")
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

- If the cluster exists, keep it (idempotency), but first check for drift; if anything differs, stop with a list of differences and the exact commands to recreate the cluster. The message is built from three string pieces joined with `+`; `"\n".join(f"  - {d}" ...)` makes a bulleted list.
- Otherwise, create it: write the kind config to a temp file and run `kind create cluster --config <file> --wait 120s`. kind starts the node container, boots Kubernetes inside it, applies our port mappings and the read-only model mount, adds the `kind-pas` context to your kubeconfig, and `--wait` blocks until the control plane reports ready (up to 120 s).
- `docker inspect ... --format "{{.Config.Image}}"`: `--format` takes a Go template that extracts just one field instead of the full JSON. Printing the node image (e.g. `kindest/node:v1.37.0`) records the Kubernetes version in the output, in the spirit of "pin and record everything".

### Lines 302–309: Step 2: get the server image into the node

```python
    print("[2/6] load the model-server image into the node (so pods never download it)")
    image = cfg.backend.image
    if image_in_node(cfg, image):
        print(f"  {image} already in node")
    else:
        if run(["docker", "image", "inspect", image], echo=False, capture=True, check=False).returncode != 0:
            run(["docker", "pull", image])
        load_image(cfg, image)
```

- `cfg.backend.image` is the pinned llama.cpp server image.
- If containerd in the node already has it, skip. Otherwise, make sure Docker on the laptop has it (`docker image inspect` exits non-zero if not, so `docker pull` it), then copy it into the node with `load_image`.
- Why bother: the Deployment uses `imagePullPolicy: IfNotPresent`, so with the image preloaded, new pods never download it. That keeps scale-up time about starting the server, not about network speed, which matters when measuring cold starts.

### Lines 311–317: Step 3: the monitoring stack via Helm

```python
    print("[3/6] monitoring stack (Prometheus, kube-state-metrics, Grafana) via Helm; first install takes a few minutes")
    run(["helm", "repo", "add", *HELM_REPO, "--force-update"], echo=False, capture=True)
    with _yaml_file(monitoring.helm_values(cfg)) as values:
        run(["helm", "upgrade", "--install", monitoring.RELEASE, f"{HELM_REPO[0]}/kube-prometheus-stack",
             "--version", c.monitoring_chart_version, "--kube-context", c.context,
             "--namespace", monitoring.NAMESPACE, "--create-namespace",
             "-f", values, "--wait", "--timeout", "10m"])
```

- `helm repo add prometheus-community <url> --force-update` registers the chart repository locally; `--force-update` makes it succeed (and refresh) if it's already registered, so re-runs don't fail.
- `helm upgrade --install <release> <chart>`: a *release* is one installed instance of a chart, here named `kps` (`monitoring.RELEASE`). `upgrade --install` installs it if missing, otherwise upgrades it in place: idempotent.
- `--version` pins the chart version from the config (`91.9.0`), so a new chart release can't change the setup under you. `--kube-context` is Helm's spelling of kubectl's `--context`.
- `--namespace monitoring --create-namespace`: install into the `monitoring` namespace, creating it if needed.
- `-f values`: a *values* file customizes a chart (here: disable alertmanager, node-exporter and control-plane scraping; NodePorts for Prometheus and Grafana; Grafana's dashboard sidecar; and so on; see `deploy/monitoring.py`). It's written to a temp file by `_yaml_file`.
- `--wait --timeout 10m`: don't return until the chart's pods are ready (first install downloads several images, hence the generous timeout and the "takes a few minutes" message).

### Lines 319–328: Steps 4 to 6: dashboard, model server, scrape wait

```python
    print("[4/6] Grafana dashboard")
    run(kubectl(cfg, "apply", "-f", "-"), input=to_yaml(dashboard))

    print("[5/6] model server: Namespace, Deployment, Service, PodMonitor; wait until the replicas are ready")
    apply_model_server(cfg, manifests)


    print("[6/6] wait until Prometheus is actually scraping every model-server pod")
    if not wait_for_scrape_targets(cfg):
        raise PasError("Prometheus is not scraping all model-server pods yet; dashboards would be empty")
```

- Step 4: `kubectl apply -f -` reads YAML from standard input (`-`); `input=` passes the generated YAML as that input, so no temp file is needed. The object (built at the top of `up`) is a ConfigMap holding the dashboard JSON; Grafana's sidecar loads any ConfigMap labelled `grafana_dashboard=1`.
- Step 5: `apply_model_server(cfg, manifests)` applies the model-server objects (Namespace, Deployment, Service, PodMonitor, built at the top of `up`) and then blocks until the replicas are Ready (`wait_rollout`). `apply` creates or updates them, which is why re-running `up` after editing the config updates the Deployment. Before Stage 3, applying and waiting were two separate steps (5 and 6 of seven); they are one function now because the profilers need the same pair.
- Step 6: wait until Prometheus actually scrapes every ready pod (see the PodMonitor delay above). "Pods ready" is not "monitoring ready", and dashboards would be empty otherwise, so `up` fails loudly if this doesn't happen within 5 minutes.

### Lines 330–335: The "ready" summary

```python
    print(f"""
ready.
  model server (via Service) : http://localhost:{c.llm_host_port}      try: uv run pas smoke --target cluster
  Prometheus                 : http://localhost:{c.prometheus_host_port}
  Grafana                    : http://localhost:{c.grafana_host_port}/d/{monitoring.DASHBOARD_UID}   (no login)
  scale by hand              : {" ".join(kubectl(cfg, "-n", c.namespace, "scale", f"deployment/{APP}", "--replicas=3"))}""")
```

- A triple-quoted f-string prints a multi-line summary with the laptop URLs: the model server via the Service (NodePort forwarded to `llm_host_port`, default 8000, with a ready-to-paste smoke command; `--target cluster` makes `pas smoke` use that port), Prometheus, and Grafana's dashboard at its fixed UID (anonymous access, so no login).
- The last line builds the manual scale command with the same `kubectl()` helper, so the printed command includes the right `--context`: `kubectl --context kind-pas -n llm scale deployment/llm-server --replicas=3`.

### Lines 338–349: `status`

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
```

- If there is no cluster, say how to create one (as a `PasError`, so exit code 1).
- Three read-only kubectl calls, echoed so you learn the commands: nodes (`-o wide` adds IPs, OS, container runtime version), the model server's Deployment, pods and Service (several resource types at once, separated by commas), and the monitoring pods.
- Then the Prometheus scrape targets, sorted and joined as `pod=health`; `or "none yet"` handles an empty result (an empty string is falsy). If Prometheus is unreachable (e.g. still starting), print that instead of crashing: `status` should work on a half-broken cluster, which is exactly when you need it.

### Lines 352–356: `down`

```python
def down(cfg: Config) -> None:
    if not cluster_exists(cfg):
        print(f"no kind cluster named '{cfg.cluster.name}'")
        return
    run(["kind", "delete", "cluster", "--name", cfg.cluster.name])
```

- If the cluster doesn't exist, print a message and return normally (not an error): "make sure it's gone" is already satisfied. Idempotent again.
- `kind delete cluster --name pas` removes the node container, and with it everything inside: pods, Prometheus data, Grafana, the loaded images. It also removes the `kind-pas` context from your kubeconfig. Model weights live on the laptop (only mounted into the node), so they survive.

### Design notes

- **Declarative and idempotent.** `kubectl apply`, `helm upgrade --install`, `--force-update`, and the existence checks for the cluster and the image make `up` safe to re-run at any point. A failed `up` is fixed by fixing the cause and running `up` again.
- **Generated, not hand-written.** All YAML comes from `manifests.py` and `monitoring.py`; this file only ships it to the tools. `render()` reuses the same functions, so what you read is what is applied.
- **Fail loudly on what Kubernetes can't fix.** kind settings are frozen at creation, so `cluster_drift` refuses to continue rather than print wrong URLs (NOTES.md code review, finding 6).
- **Context pinned in one helper.** `kubectl()` and `--kube-context` mean pas can't touch another cluster, which will matter when a GPU cluster is in the same kubeconfig.
- **Workaround, documented.** `load_image` replaces `kind load docker-image` because of the Docker 29 multi-architecture export bug (NOTES.md Stage 2). It verifies the result instead of trusting exit codes. If a future kind or Docker fixes this, the workaround can go, but it is harmless.
- **Ready is not observed.** `wait_for_scrape_targets` exists because a new PodMonitor takes ~3 minutes to be scraped (NOTES.md Stage 2). Separately, once scraping works, Prometheus data is still up to one scrape interval (5 s) old (NOTES.md "Prometheus lag"); scripts that read Prometheus must allow for that, and this file does not hide it.
- **Settled means exactly N, none leaving.** `wait_settled` (Stage 3) waits until no terminating pod is left, which `wait_rollout` does not guarantee; measurements start from it so one run's draining replica cannot hold CPUs during the next run.
- **Idle means no leftover work.** `wait_idle` (Stage 4) adds the second half of a clean start: the remaining pods have no running or queued requests, seen across a full scrape interval because Prometheus lags by up to one interval.
- **Always leave the base state.** `restore_base_config` re-applies `base.yaml` and sets the replica count explicitly, because `kubectl apply` does not undo a `kubectl scale`. Scripts call it in `finally` so a crash cannot leave extra replicas holding CPUs.
- **Terminating pods are excluded.** `ready_pods` (via `is_ready`) skips pods with a `deletionTimestamp` because draining pods can still report Ready (code review finding 7). Note the flip side for cost accounting: those pods still hold their CPUs while draining, which is why the dashboard counts scheduled pods (NOTES.md code review, finding 3).
- **Pitfalls.** `status` catches only `httpx.HTTPError` from Prometheus, so malformed JSON there would still raise. `wait_rollout` raises `CalledProcessError` (not a `PasError`) on timeout; from the CLI, `main()` turns that into a one-line `error: command failed ...` message, but a script calling it directly gets a traceback. `cluster_drift` reports missing settings but not extra ones.
