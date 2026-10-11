# The Stage 3 profilers: replica startup and replica capacity

This page covers the two measurement tools of Stage 3 and what drives and tests them, in this order: `src/pas/profiling/startup.py` (`pas profile startup`: where the time goes between "add a replica" and "it serves a token"), `src/pas/profiling/capacity.py` (`pas profile capacity`: how much load one replica can take before latency breaks the SLO), `scripts/stage3/measure_all.py` (runs both in sequence for the recorded Stage 3 numbers) and `tests/test_stage3.py` (unit tests for everything in Stage 3 that can be checked without a cluster). Both profilers write a results folder (`pas/results.py`) and update one section of the profile file `profiles/<hardware>/<model>.yaml` (`pas/profiling/store.py`). Those two numbers, startup time and capacity per replica, are what an autoscaler needs most: how long a new replica takes to help, and how many replicas a given demand requires.

## `src/pas/profiling/startup.py`

**What this file is for.** It measures a replica's cold start, split into phases. One "run" scales the model-server Deployment from 1 to 2 replicas, follows the new pod through every stage of its life (created, scheduled, init container finished, container running, server log milestones, Ready), sends it two real requests, and then scales back. It repeats this `profiling.startup.runs` times, discards runs during which the wall clock jumped, and writes the per-run records, a summary with median and spread per phase, and a `startup.<condition>` section of the profile file. For elastic serving this is the key cost number: between "scheduled" and "first token" the replica already holds its CPUs (on a GPU cluster, its GPU) but serves nobody. That interval is pure waste, and Phase 4 decomposes exactly this kind of waste.

**Where it fits.** `pas profile startup` in `cli.py` calls `profile_startup(cfg)`, and `scripts/stage3/measure_all.py` calls it directly. It uses `pas/deploy/cluster.py` (`kubectl`, `scale`, `pods`, `wait_settled`, `apply_model_server`, `drop_page_cache`, `cluster_exists`), `pas/deploy/manifests.py` (`APP`, the pod label), the backend's `startup_log_markers` (`pas/backends/llamacpp.py`), `pas/client.py` (`stream_completion`, `REQUEST_TIMEOUT_S`), `pas/prompts.py` (`PromptFactory`), `pas/results.py` (`RunDir`, `require_ac_power`), `pas/stats.py` (`summarize`, `fmt_summary`) and `pas/profiling/store.py` (`update_profile`). The tests in `tests/test_stage3.py` check `_phases` and `_log_times`.

### Lines 1–5: Docstring: what one run is, and why it is repeated

```python
"""Cold-start breakdown: where does the time go between "add a replica" and "it serves a token"?

One run = scale the Deployment from 1 to 2 replicas, follow the new pod until
it has answered two requests, then scale back to 1. Repeated `runs` times,
because single startup measurements varied 3x on this laptop (NOTES.md).
```

- The module docstring starts with the question this file answers. "Add a replica" is the autoscaler's action; "it serves a token" is when that action finally helps users. Everything in between is measured.
- One run = scale 1 -> 2, follow the new pod until it has answered two requests, scale back to 1. Scaling 1 -> 2 (not 0 -> 1) keeps one replica alive the whole time, like a real scale-up where the service is already running.
- Why repeat: on this laptop a single startup measurement varied 3x between identical runs (NOTES.md 2026-10-04, "startup-time variance": 1.15 to 3.77 s). One number would be meaningless, so the project rule "never report a single run" applies, and the summary reports median and spread.

### Lines 7–13: Docstring: the two time sources

```python
Two sources are combined. Both use the machine's wall clock, so they can be compared:
  1. Kubernetes watch events (pod created, scheduled, init done, running,
     Ready), timestamped by us the moment each event arrives. Kubernetes' own
     timestamps have only 1 s resolution, too coarse for 2 s startups.
  2. The server's log lines, timestamped by the container runtime in
     nanoseconds. The backend says which lines end which phase
     (`startup_log_markers`).
```

- Two independent sources of timestamps are combined. They can be subtracted from each other only because **both are wall-clock time** (seconds since 1970, "Unix time") on the same machine. The kind node is a container on the same WSL kernel, so its container runtime reads the same clock as our Python process.
- Source 1, Kubernetes watch events. Kubernetes records its own times in the pod (e.g. `lastTransitionTime` of a condition), but only with **1 s resolution** (NOTES.md Stage 2). A whole laptop startup is about 2 s, so 1 s steps would hide everything. Instead we stamp each event with our own clock the moment it arrives. That adds a small, roughly constant delivery delay (API server -> kubectl -> our pipe), which is far better than rounding to whole seconds.
- Source 2, the server's log lines. The container runtime (containerd) timestamps every line a container writes to stdout/stderr, in nanoseconds, and `kubectl logs --timestamps` shows those stamps. The backend declares which log lines mark the end of which phase (`startup_log_markers`), so this file stays server-agnostic. Only the backend knows llama.cpp's log wording.

### Lines 15–20: Docstring: the wall clock can jump

```python
The wall clock can JUMP. WSL re-syncs its clock with Windows now and then,
which once moved it back by ~0.8 s in the middle of a run and produced an
impossible 0.88 s startup (NOTES.md, Stage 3). So every timestamp we take is
paired with the monotonic clock, which never jumps. If (wall - monotonic)
changes during a run, the wall clock jumped: the run is marked invalid and
left out of the statistics.
```

- The wall clock (`time.time()`) is not guaranteed to move smoothly. Anything that *sets* the clock (NTP, or here WSL syncing with Windows) can make it jump forward or backward. WSL did exactly that once, moving the clock back about 0.8 s in the middle of a run, and the run reported a physically impossible 0.88 s startup (NOTES.md, Stage 3).
- The monotonic clock (`time.monotonic()`) is a counter that only ever moves forward at a steady rate and is never set. Its zero point is arbitrary (e.g. boot time), so it can't be compared with log timestamps, but it is perfect for spotting jumps.
- The trick: at every moment we take a timestamp, we also record `wall - monotonic`. Both clocks advance at the same rate, so this difference is constant unless the wall clock was set. If it changes during a run, that run's wall-clock differences are wrong, and the run is marked invalid instead of silently entering the statistics. Fail loudly, but keep the data (`runs.jsonl` still has it).

### Lines 22–31: Docstring: the phases

```python
Phases, in order (each is the time from the previous boundary):
  api               scale command -> pod object exists
  scheduling        -> pod assigned to a node (resources reserved: cost starts)
  init (emulated)   -> init container done (only with emulated_startup_delay_s)
  container_start   -> server process prints its first log line
  <backend phases>  -> each startup_log_marker (e.g. runtime_init, weights_load, ...)
  ready_detection   -> Kubernetes marks the pod Ready (readiness probe every 1 s)
  first_token       -> first token of the first request to the new replica (its TTFT,
                       excluding our own delay in sending it, which is logged as probe_gap_s)
"""
```

- Each phase is "the time from the previous boundary to this one", so the phases add up to the total, and a slow phase stands out directly.
- `api`: from our scale command until the pod object exists. This includes `kubectl` itself, the Deployment and ReplicaSet controllers reacting, and the watch delivering the event.
- `scheduling`: until the scheduler has assigned the pod to a node. From this moment the node's resources (CPUs here, a GPU on a real cluster) are reserved for the pod, so **cost starts here**, whether or not the pod can serve.
- `init (emulated)`: only present when `cluster.emulated_startup_delay_s` > 0. Then the pod runs an init container that just sleeps, standing in for a GPU replica's long weight loading (see `_init_containers` in `manifests.py`).
- `container_start`: until the server process prints its first log line (image already on the node, so no download).
- `<backend phases>`: one phase per startup marker, for llama.cpp `runtime_init`, `weights_load`, `context_init`, `http_start`.
- `ready_detection`: from the server being ready (its last marker) until Kubernetes marks the pod Ready. The readiness probe runs every 1 s, so this is up to ~1 s of pure detection delay: the server could serve, but the Service doesn't send it traffic yet.
- `first_token`: the TTFT (time to first token) of the first real request. It deliberately excludes the time *we* need to get a request there after Ready (setting up a port-forward); that is our measurement overhead, not the server's, and is logged separately as `probe_gap_s`.

### Lines 33–44: Imports from the standard library and httpx

```python
from __future__ import annotations

import asyncio
import json
import queue
import re
import subprocess
import threading
import time
from datetime import datetime

import httpx
```

- `from __future__ import annotations`: type hints are stored as strings and not evaluated at import, so modern hint syntax costs nothing.
- `asyncio`: runs the asynchronous request code (`_probe`) with `asyncio.run`.
- `json`: decodes kubectl's JSON output and reads `runs.jsonl` back.
- `queue`: a thread-safe queue, the hand-over point between the watcher thread and the main code.
- `re`: regular expressions, to find the port in port-forward's output and to trim nanoseconds in log timestamps.
- `subprocess`: starts `kubectl` processes (the long-running watch and port-forward with `Popen`, the one-off `logs` with `run`).
- `threading`: the background thread that reads the watch stream.
- `time`: `time.time()` (wall clock), `time.monotonic()` (never jumps), `time.sleep`.
- `datetime`: parses the RFC 3339 timestamps in the logs.
- `httpx`: the HTTP client library (async-capable) used for the probe requests.

### Lines 46–63: Imports from this project

```python
from pas.backends import get_backend
from pas.client import REQUEST_TIMEOUT_S, stream_completion
from pas.config import Config, server_url
from pas.deploy.cluster import (
    apply_model_server,
    cluster_exists,
    drop_page_cache,
    kubectl,
    pods,
    scale,
    wait_settled,
)
from pas.deploy.manifests import APP
from pas.profiling.store import update_profile
from pas.prompts import PromptFactory
from pas.results import RunDir, require_ac_power
from pas.stats import fmt_summary, summarize
from pas.util import PasError
```

- `get_backend`: returns the backend object for `cfg.backend.kind` (llama.cpp now, vLLM in Phase 2), which knows the server's request format and log markers.
- `REQUEST_TIMEOUT_S, stream_completion`: the shared streaming-request function that measures TTFT and TPOT, and its timeout (300 s).
- `Config, server_url`: the validated config type, and the URL of the model server for a target (`"cluster"` = the Service on localhost).
- From `cluster.py`: `apply_model_server` (kubectl apply of the generated manifests, then wait for the rollout), `cluster_exists`, `drop_page_cache`, `kubectl` (builds a command pinned to the `kind-pas` context, per the project rule never to touch another cluster), `pods` (current model-server pods as JSON), `scale` (set the replica count, without waiting), `wait_settled` (scale and wait until exactly N pods exist, all Ready, none terminating).
- `APP`: the `app=` label shared by all model-server objects, used to select only our pods.
- `update_profile`: rewrites one section of the profile YAML file.
- `PromptFactory`: builds prompts with an exact token count.
- `RunDir, require_ac_power`: the results folder (saves resolved config and environment automatically), and the refuse-on-battery check.
- `fmt_summary, summarize`: statistics (n, mean, std, percentiles) and their one-line printout.
- `PasError`: the project's user-facing error type; the CLI prints it as one line instead of a traceback.

### Lines 65–66: Constants

```python
PROBE_PROMPT_TOKENS = 16
MAX_CLOCK_JUMP_S = 0.02   # wall-vs-monotonic drift above this within a run = the wall clock jumped
```

- `PROBE_PROMPT_TOKENS = 16`: the probe requests use short 16-token prompts. The goal is to see when the replica *can* answer, not to load it; a long prompt would add prefill time to `first_token`.
- `MAX_CLOCK_JUMP_S = 0.02`: if `wall - monotonic` varies by more than 20 ms within one run, the wall clock jumped and the run is invalid. 20 ms is tiny compared with the ~0.8 s jump seen, yet far above the normal drift over a run of a few seconds (the clocks advance at the same rate, so the offset normally changes by microseconds at most).

### Lines 69–72: `stamp()`: a timestamp that can detect clock jumps

```python
def stamp() -> tuple[float, float]:
    """(wall-clock time, wall - monotonic offset). The offset only changes if the wall clock jumps."""
    wall = time.time()
    return wall, wall - time.monotonic()
```

- Returns a pair: the wall-clock time now, and `wall - monotonic`.
- `wall = time.time()` is read once and used for both values, so the pair is consistent.
- The second value is the "offset" between the clocks. It has no meaning on its own (monotonic's zero point is arbitrary); only *changes* in it matter. Every timestamp this file takes goes through `stamp()`, so every timestamp comes with its own offset, and one jump anywhere in a run shows up as a spread in the offsets.

### Lines 75–89: `PodWatcher`: a live stream of pod events

```python
class PodWatcher:
    """Streams `kubectl get pods --watch` events into a queue, each stamped with its arrival time.

    kubectl prints one JSON object per event ({"type": "MODIFIED", "object": <pod>}),
    pretty-printed over many lines, so the stream is decoded object by object.
    A background thread does the reading, so the main code never blocks on it.
    """

    def __init__(self, cfg: Config):
        self.events: queue.Queue[tuple[float, float, dict]] = queue.Queue()   # (wall time, clock offset, pod)
        self.proc = subprocess.Popen(
            kubectl(cfg, "-n", cfg.cluster.namespace, "get", "pods", "-l", f"app={APP}",
                    "--watch", "--output-watch-events", "-o", "json"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        threading.Thread(target=self._read, daemon=True).start()
```

- The class wraps a long-running `kubectl get pods --watch` process. A *watch* is a Kubernetes API feature: instead of asking "what are the pods now?", you ask "tell me every change from now on", and the API server pushes events as they happen. This is how controllers and autoscalers learn about changes without constant polling.
- The docstring explains the format. With `--output-watch-events -o json`, kubectl prints each event as a JSON object `{"type": "ADDED"|"MODIFIED"|"DELETED", "object": <the whole pod>}`. kubectl pretty-prints JSON over many lines, so we can't read "one line = one event"; the stream must be decoded object by object (see `_read`).
- `self.events: queue.Queue[...] = queue.Queue()`: each item is (wall time of arrival, clock offset, pod dict). `queue.Queue` is safe to use from two threads at once: the reader thread puts, the main thread gets.
- `subprocess.Popen(...)` starts kubectl and returns immediately (unlike `run`, which waits for it to finish); the watch runs until we terminate it. The command: in our namespace, `get pods -l app=llm-server` (only model-server pods), `--watch` (keep streaming; first it lists the current pods as ADDED events), `--output-watch-events` (wrap each pod in its event type), `-o json`.
- `stdout=subprocess.PIPE`: we read kubectl's output through a pipe. `stderr=subprocess.DEVNULL` discards kubectl's warnings so they can't corrupt the JSON stream. `text=True` gives strings instead of bytes.
- `threading.Thread(target=self._read, daemon=True).start()`: reading the pipe blocks until kubectl prints something. Doing that on a separate thread means the main code never waits on the pipe; it only waits on the queue, with a timeout it controls. `daemon=True` means this thread won't keep Python alive at exit.
- Why stamp on arrival in this thread rather than when the main code gets to the event: the main code may be busy (e.g. in `scale()`); the queue keeps the arrival time, so processing late doesn't make the timestamp late.

### Lines 91–100: `_read`: decode a stream of multi-line JSON objects

```python
    def _read(self) -> None:
        decoder, buf = json.JSONDecoder(), ""
        for line in self.proc.stdout:
            buf += line
            try:
                obj, end = decoder.raw_decode(buf.lstrip())
            except json.JSONDecodeError:
                continue   # object not complete yet: keep reading lines
            self.events.put((*stamp(), obj["object"]))
            buf = buf.lstrip()[end:]
```

- `decoder, buf = json.JSONDecoder(), ""`: a decoder object (gives access to `raw_decode`) and a text buffer of lines read but not yet decoded.
- `for line in self.proc.stdout:` iterates over kubectl's output line by line, blocking until each line arrives. The loop ends when kubectl exits (end of stream).
- `buf += line`: collect lines until they form a complete JSON object.
- `decoder.raw_decode(buf.lstrip())`: the incremental decoder. Unlike `json.loads`, which wants the whole string to be exactly one JSON value, `raw_decode` parses *one* JSON value from the start of the string and returns it with the index where it ended, ignoring what follows. It does not accept leading whitespace, hence `lstrip()` (remove leading whitespace/newlines).
- `except json.JSONDecodeError: continue`: an incomplete object (e.g. only the first 40 lines of a pod) fails to parse. That is expected: keep reading lines. Re-parsing the growing buffer each line is wasteful in theory but trivial for a few events.
- `self.events.put((*stamp(), obj["object"]))`: once an object is complete, stamp it *now* (time of arrival of its last line) and queue `(wall, offset, pod)`. `*stamp()` unpacks the pair into the tuple. Only the pod (`obj["object"]`) is kept; the event type isn't needed because the code looks at the pod's state, not at what kind of change it was.
- `buf = buf.lstrip()[end:]`: keep whatever came after the decoded object (normally nothing, since an object ends at the end of a line) for the next round.

### Lines 102–108: `drain` and `close`

```python
    def drain(self) -> None:
        """Discard queued events (left over from before a run)."""
        while not self.events.empty():
            self.events.get_nowait()

    def close(self) -> None:
        self.proc.terminate()
```

- `drain()` empties the queue without processing. Before each run, the queue holds old events (the previous run's pods terminating, the initial listing). Those must not be mistaken for the new pod's milestones. `get_nowait()` takes an item without waiting; the `empty()` check stops the loop when nothing is left.
- `close()` sends SIGTERM to kubectl, which ends the watch; the reader thread then sees end of stream and finishes.

### Lines 111–129: `PortForward`: talk to one specific pod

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

- Why this exists: through the Service, kube-proxy picks a pod for each new connection, so with 2 replicas a request might land on the *old* replica and tell us nothing about the new one. `kubectl port-forward pod/<name>` opens a tunnel from a local port straight to that one pod, bypassing the Service.
- `kubectl(..., "port-forward", f"pod/{pod}", f":{port}")`: `:8080` (empty local part) asks kubectl to pick a free local port itself, so two runs can never collide on a port.
- `stderr=subprocess.STDOUT` merges errors into stdout, so whatever kubectl prints first, success or error, is the line we read.
- `line = self.proc.stdout.readline()`: blocks until kubectl prints its first line, normally `Forwarding from 127.0.0.1:41234 -> 8080`. That line also tells us the tunnel is ready.
- `re.search(r"127\.0\.0\.1:(\d+)", line)`: extract the port number; `\.` is a literal dot, `(\d+)` captures the digits.
- If there is no match, kubectl printed an error: terminate it (no orphan process) and raise a `PasError` that includes kubectl's message.
- `self.url`: the base URL for requests to exactly that pod.
- `close()` terminates the tunnel.

### Lines 132–133: `_conditions`: a pod's conditions as a dict

```python
def _conditions(pod: dict) -> dict[str, str]:
    return {c["type"]: c["status"] for c in pod["status"].get("conditions", [])}
```

- A pod's `status.conditions` is a list such as `[{"type": "PodScheduled", "status": "True", ...}, {"type": "Ready", "status": "False", ...}]`. Conditions are Kubernetes' standard way to report "is X true yet?".
- The dict comprehension turns it into `{"PodScheduled": "True", "Ready": "False", ...}` for easy lookup. Note the values are the *strings* `"True"`/`"False"`/`"Unknown"`, not booleans.
- `.get("conditions", [])`: a brand-new pod may have no conditions yet.

### Lines 136–150: `_follow_new_pod`: wait for events, with a deadline

```python
def _follow_new_pod(cfg: Config, watcher: PodWatcher, existing: set[str],
                    timeout_s: float) -> tuple[str, dict, list[float]]:
    """Wait for the pod created by the scale-up; return (name, milestone times, clock offsets seen)."""
    t: dict[str, float] = {}
    offsets: list[float] = []
    name = None
    deadline = time.monotonic() + timeout_s
    while "ready" not in t:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PasError(f"new replica not Ready within {timeout_s:g}s (seen so far: {sorted(t)})")
        try:
            seen_at, offset, pod = watcher.events.get(timeout=remaining)
        except queue.Empty:
            continue
```

- Arguments: the watcher, the names of pods that existed before the scale-up (`existing`), and a timeout. Returns the new pod's name, its milestone times, and every clock offset seen.
- `t`: milestone name -> wall time. `offsets`: the offset from each event's `stamp()`, for the clock-jump check. `name = None` until the new pod is identified.
- `deadline = time.monotonic() + timeout_s`: deadlines use the monotonic clock, so a wall-clock jump can't shorten or extend the timeout.
- `while "ready" not in t:` the loop ends as soon as the pod has been seen Ready.
- `remaining`: time left; at zero or below, raise a `PasError` that lists the milestones seen so far, which tells you *where* startup got stuck (e.g. `['created']` = never scheduled, perhaps not enough free CPUs).
- `watcher.events.get(timeout=remaining)`: wait for the next event, but never past the deadline. On `queue.Empty` (timed out), `continue` goes back to the top, where `remaining <= 0` raises.

### Lines 151–168: `_follow_new_pod`: turn pod states into milestones

```python
        pod_name = pod["metadata"]["name"]
        if pod_name in existing or (name and pod_name != name):
            continue
        name = pod_name
        offsets.append(offset)
        t.setdefault("created", seen_at)
        cond = _conditions(pod)
        if cond.get("PodScheduled") == "True":
            t.setdefault("scheduled", seen_at)
        inits = pod["status"].get("initContainerStatuses") or []
        if inits and all("terminated" in s["state"] for s in inits):
            t.setdefault("init_done", seen_at)
        statuses = pod["status"].get("containerStatuses") or []
        if statuses and "running" in statuses[0]["state"]:
            t.setdefault("running", seen_at)
        if cond.get("Ready") == "True":
            t["ready"] = seen_at
    return name, t, offsets
```

- `pod_name in existing`: events about the old replica are ignored.
- `(name and pod_name != name)`: once we have locked onto a new pod, events of any *other* new pod are ignored too (defensive; with 1 -> 2 there should be exactly one).
- `name = pod_name`; `offsets.append(offset)`: from now on, record this pod's events and their clock offsets.
- `t.setdefault("created", seen_at)`: the first event about the new pod means it exists. `setdefault` only sets a key if it is missing, so each milestone keeps the time it was *first* observed; later events that still show the same state don't move it.
- `cond.get("PodScheduled") == "True"`: the scheduler has bound the pod to a node. Resources are reserved from here.
- `inits = pod["status"].get("initContainerStatuses") or []`: status of each init container (`or []` handles both a missing key and `null`). Each has a `state` with exactly one key: `waiting`, `running` or `terminated`. When all init containers are `terminated`, the init phase is done. Without the emulated delay there are none, `inits` is empty, and no `init_done` milestone is recorded, so `_phases` leaves the phase out.
- `statuses[0]["state"]` contains `running`: the server container (the pod's only container) has been started by the container runtime.
- `cond.get("Ready") == "True"`: the readiness probe passed, Kubernetes marks the pod Ready, and the Service starts sending it traffic. This is a plain assignment, not `setdefault`, but that makes no difference: the loop exits as soon as `ready` is set.
- A subtle point: these milestones are the times we *saw* the state, and each event is a full snapshot of the pod. If two state changes arrive in one event (e.g. created and scheduled together), they get the same time and the phase between them measures 0. That is an honest lower bound, not an error.

### Lines 171–187: `_log_times`: when did the server reach each startup marker?

```python
def _log_times(cfg: Config, pod: str, markers: list[tuple[str, str]]) -> dict[str, float]:
    """Wall-clock time of the server's first log line and of each startup marker line."""
    out = subprocess.run(kubectl(cfg, "-n", cfg.cluster.namespace, "logs", pod, "-c", "server", "--timestamps"),
                         capture_output=True, text=True, check=True).stdout
    found: dict[str, float] = {}
    for line in out.splitlines():
        ts, _, message = line.partition(" ")
        # RFC 3339 with nanoseconds ("2026-10-05T20:17:12.128141163Z"); Python parses up to microseconds.
        when = datetime.fromisoformat(re.sub(r"(\.\d{6})\d*", r"\1", ts)).timestamp()
        found.setdefault("process_start", when)
        for phase, marker in markers:
            if phase not in found and marker in message:
                found[phase] = when
    missing = [p for p, _ in markers if p not in found]
    if missing:
        raise PasError(f"startup log of {pod} lacks markers for {missing}; check backend.startup_log_markers")
    return found
```

- Runs `kubectl logs <pod> -c server --timestamps` once (`subprocess.run` waits for it; `capture_output=True` collects the output; `check=True` raises if kubectl fails). `-c server` picks the server container, not the init container. `--timestamps` prefixes each line with the container runtime's timestamp, e.g. `2026-10-05T20:17:12.128141163Z I srv load_model: ...`.
- `found`: phase name -> wall time.
- `ts, _, message = line.partition(" ")`: split at the first space into the timestamp `ts` and the message. (The name `ts` rather than `stamp` avoids hiding the module's `stamp()` function inside this function.)
- The timestamp format is RFC 3339 (the internet's standard date-time format, a profile of ISO 8601) with **nanoseconds** (9 fractional digits) and `Z` for UTC. Python's `datetime` stores only microseconds (6 digits) and refuses longer fractions, so `re.sub(r"(\.\d{6})\d*", r"\1", ts)` keeps the dot and the first 6 digits and drops the rest. Losing 1 microsecond of resolution is irrelevant here.
- `datetime.fromisoformat(...)` parses it (since Python 3.11 it accepts the `Z` suffix), and the result is timezone-aware (UTC), so `.timestamp()` gives correct Unix seconds, directly comparable with `time.time()`.
- `found.setdefault("process_start", when)`: the first log line is our best observable for "the server process started". (It is really "first output", slightly after the process began.)
- For each `(phase, marker)` from the backend: the first line containing the marker text gives that phase's end time. `phase not in found` keeps the first match only.
- `missing`: if any marker never appeared, raise a `PasError` instead of returning partial data. A changed log message in a new server version would otherwise produce a `KeyError` later, or worse, wrong phases. The test `test_startup_log_parsing` checks this.

### Lines 190–198: `_probe`: one request to the new replica

```python
async def _probe(url: str, cfg: Config, prompt: str) -> tuple[tuple[float, float], dict]:
    """Send one request; return (stamp() at sending, result dict)."""
    backend = get_backend(cfg)
    async with httpx.AsyncClient(timeout=httpx.Timeout(REQUEST_TIMEOUT_S, connect=5)) as client:
        sent = stamp()
        res = await stream_completion(client, url, backend, prompt, cfg.profiling.startup.probe_output_tokens)
    if not res.ok:
        raise PasError(f"probe request to new replica failed: {res.error}")
    return sent, res.to_dict()
```

- `async def`: an asynchronous function (a coroutine function). It is run with `asyncio.run(...)`, because `stream_completion` is async (it reads the response stream as tokens arrive).
- `httpx.AsyncClient(timeout=httpx.Timeout(REQUEST_TIMEOUT_S, connect=5))`: a fresh client with the project's request timeout and a short 5 s connect timeout (a tunnel that doesn't accept connections should fail fast). `async with` closes it afterwards.
- `sent = stamp()`: wall time and offset right before sending. Used for `probe_gap_s` (Ready -> sent) and for the clock-jump check.
- `stream_completion(..., cfg.profiling.startup.probe_output_tokens)`: streams a completion of 16 output tokens and measures TTFT and TPOT.
- If the request failed, raise: a replica that is Ready but can't answer is a real problem and must not be recorded as a normal startup.
- Returns `(sent stamp, result as dict)`; `to_dict()` makes it JSON-serializable for `runs.jsonl`.

### Lines 201–216: `_phases`: from milestone times to phase durations

```python
def _phases(t: dict[str, float], logs: dict[str, float], markers: list[tuple[str, str]],
            first_token_at: float) -> dict[str, float]:
    """Consecutive phase durations (seconds) from the milestone times."""
    points = [("api", t["created"]), ("scheduling", t["scheduled"])]
    if "init_done" in t:
        points.append(("init_emulated_delay", t["init_done"]))
    points.append(("container_start", logs["process_start"]))
    points += [(phase, logs[phase]) for phase, _ in markers]
    points += [("ready_detection", t["ready"]), ("first_token", first_token_at)]
    out, prev = {}, t["scale"]
    for name, when in points:
        out[name] = when - prev
        prev = when
    out["total_to_ready"] = t["ready"] - t["scale"]
    out["total_to_first_token"] = first_token_at - t["scale"]
    return out
```

- `points` is an ordered list of (phase name, time the phase ended). Order matters: each phase's duration is its end minus the previous point.
- `("api", t["created"]), ("scheduling", t["scheduled"])`: from the watch events.
- `if "init_done" in t:` the init phase exists only with the emulated delay. Its name, `init_emulated_delay`, makes clear in every result file that this time is artificial.
- `("container_start", logs["process_start"])`: the first log line ends this phase. Note the switch from watch times to log times: this is why both sources must be on the same clock.
- `points += [(phase, logs[phase]) for phase, _ in markers]`: one point per backend marker, in the backend's order.
- `("ready_detection", t["ready"]), ("first_token", first_token_at)`: back to watch time, then the computed first token time.
- `out, prev = {}, t["scale"]`: start from the moment we issued the scale command.
- The loop computes consecutive differences. Because they are consecutive, they always sum exactly to `first_token_at - t["scale"]` (a telescoping sum), which `test_startup_phases_are_consecutive_and_sum_to_total` checks.
- `total_to_ready` and `total_to_first_token`: the two totals an autoscaler cares about. "Ready" is when the Service starts routing; "first token" is when a user actually benefits.
- If the sources disagree in order (e.g. the first log line stamped before the `running` event arrived), a phase can come out slightly negative or near zero. That is not hidden; it shows in the raw `runs.jsonl`.

### Lines 219–236: `profile_startup`: set-up

```python
def profile_startup(cfg: Config) -> RunDir:
    """`pas profile startup`: measure `runs` replica startups and summarize each phase."""
    if not cluster_exists(cfg):
        raise PasError("no cluster; run: uv run pas cluster up")
    power = require_ac_power(cfg)
    sp = cfg.profiling.startup
    backend = get_backend(cfg)
    markers = backend.startup_log_markers
    delay = cfg.cluster.emulated_startup_delay_s
    condition = ("cold" if sp.drop_page_cache else "warm") + "_page_cache" + (f"_emulated_{delay:g}s" if delay else "")
    out = RunDir(cfg, "startup")
    print(f"startup profile: {sp.runs} runs, condition={condition}, power={power}, results -> {out.path}")

    apply_model_server(cfg)   # deploy exactly this config (e.g. with or without the emulated delay)
    wait_settled(cfg, 1)
    prompts = PromptFactory(server_url(cfg, "cluster"), backend, cfg.experiment.seed).make_many(PROBE_PROMPT_TOKENS, 2)
    watcher = PodWatcher(cfg)
    timeout = 180 + delay
```

- `cluster_exists`: fail with an instruction if there is no cluster.
- `require_ac_power(cfg)`: on battery the CPU is throttled and numbers are not comparable (NOTES.md Stage 1, "smoke test x5 on battery"). It raises unless overridden, and returns the power source, which is printed.
- `sp`, `backend`, `markers`, `delay`: short names for the settings used below.
- `condition`: a label for *the conditions this measurement was taken under*, e.g. `warm_page_cache` or `cold_page_cache_emulated_45s`. `{delay:g}` formats 45.0 as `45`. The label becomes the profile section name (`startup.warm_page_cache`), so measurements under different conditions sit side by side and never overwrite each other.
- "Page cache": Linux keeps recently read file contents in RAM. After the first start, the 500 MB model file is cached, so later starts read it from RAM ("warm"). `drop_page_cache: true` evicts it before each run to measure a "cold" disk read.
- `out = RunDir(cfg, "startup")`: a new results folder, already containing `config.yaml` and `environment.json`.
- `apply_model_server(cfg)`: deploy exactly the config being measured (e.g. with or without the emulated init container), so the saved config really describes the pods measured.
- `wait_settled(cfg, 1)`: start from exactly one Ready replica.
- `prompts = ...make_many(PROBE_PROMPT_TOKENS, 2)`: two distinct 16-token prompts, built once through the Service before any timing (counting tokens takes requests to the tokenizer). The same two prompts are reused every run; each new replica starts with an empty cache, so reuse gives no advantage.
- `watcher = PodWatcher(cfg)`: one watch for the whole profile, started once (and restarted only if the API server ends it, see the loop below).
- `timeout = 180 + delay`: 3 minutes of slack on top of any emulated delay.

### Lines 237–259: `profile_startup`: one run, from scale-up to logs

```python
    try:
        for i in range(sp.runs):
            if watcher.proc.poll() is not None:
                # The API server ends watches after a while (~30-60 min); start a new one.
                watcher = PodWatcher(cfg)
            wait_settled(cfg, 1)
            existing = {p["metadata"]["name"] for p in pods(cfg)}
            if sp.drop_page_cache:
                drop_page_cache(cfg)
            time.sleep(1)          # let the watch report the settled state, then discard it
            watcher.drain()
            t_scale, offset0 = stamp()
            t = {"scale": t_scale}
            scale(cfg, 2)
            pod, seen, offsets = _follow_new_pod(cfg, watcher, existing, timeout)
            t.update(seen)
            forward = PortForward(cfg, pod, cfg.backend.port)
            try:
                sent1, first = asyncio.run(_probe(forward.url, cfg, prompts[0]))
                sent2, second = asyncio.run(_probe(forward.url, cfg, prompts[1]))
            finally:
                forward.close()
            logs = _log_times(cfg, pod, markers)
```

- `try:` ... `finally` (below): whatever happens in the loop, the watch is stopped and the replica count restored.
- `if watcher.proc.poll() is not None:`: `poll()` asks whether the `kubectl --watch` process has exited, without waiting; it returns `None` while the process is still running and its exit code once it has ended. A Kubernetes API server does not keep a watch open forever: it ends it after a while (typically 30–60 minutes) and expects the client to start a new one. kubectl then simply exits, the reader thread sees end of stream, and no more events would ever arrive, so a long profile (20 runs take over an hour) would time out in `_follow_new_pod` on a later run although the pod started fine. So before each run, a dead watch is replaced with a fresh `PodWatcher(cfg)`. The new watch first reports the current pods as ADDED events, which `drain()` below discards like any other leftover event.
- `wait_settled(cfg, 1)`: scale back to 1 and wait until the previous run's extra pod is fully gone. Which pod Kubernetes removes is its default victim selection, not ours (the Stage 5+ `victim_selection` setting will control this); it doesn't matter here because `existing` is read fresh.
- `existing = {...}`: names of the pods present now (one), so `_follow_new_pod` can ignore it.
- `drop_page_cache(cfg)` if configured. **WSL caveat**: this clears Linux's page cache, but the WSL disk is a virtual disk file on Windows, and Windows caches that file in its own RAM. The "cold" read is then served from Windows' cache, not from the SSD, so it is not a real cold read (NOTES.md). This is why `measure_all.py` does not run the cold condition.
- `time.sleep(1)`, then `watcher.drain()`: give the watch a second to deliver events about the settled state, then throw them away, so the queue only holds events caused by the scale-up below.
- `t_scale, offset0 = stamp()`: the start of the run and the first clock offset. Taken just before `scale()`, so the `api` phase includes starting the `kubectl` process (a fixed overhead of our tooling, part of what a real autoscaler also pays in some form).
- `scale(cfg, 2)`: the scale-up. `_follow_new_pod` then blocks until the new pod is Ready, and `t.update(seen)` merges its milestones into `t`.
- `forward = PortForward(...)`: a tunnel to the new pod; the inner `try/finally` closes it even if a probe fails.
- Two probes, each with its own `asyncio.run` (each call creates and closes a fresh event loop; fine for two requests). The second request shows whether the first one was special (warm-up effects: first-request TTFT vs second-request TTFT).
- `logs = _log_times(...)`: read the server's log *after* the probes; it already has all startup lines.

### Lines 260–276: `profile_startup`: phases, validity, record

```python
            # First token = Ready + the first request's TTFT. Our own delay between
            # Ready and sending (port-forward setup) is measurement overhead, not the
            # server's, so it is excluded here and reported as probe_gap_s.
            phases = _phases(t, logs, markers, t["ready"] + first["ttft_s"])
            all_offsets = [offset0, *offsets, sent1[1], sent2[1], stamp()[1]]
            clock_jump = max(all_offsets) - min(all_offsets)
            valid = clock_jump <= MAX_CLOCK_JUMP_S
            run_record = {"run": i, "pod": pod, "condition": condition, "valid": valid,
                          "clock_jump_s": clock_jump, "phases_s": phases,
                          "events": t, "log_times": logs,
                          "probe_gap_s": sent1[0] - t["ready"],   # our own delay between Ready and sending
                          "first_request": first, "second_request": second}
            out.append_jsonl("runs.jsonl", run_record)
            print(f"  run {i + 1}/{sp.runs}: ready {phases['total_to_ready']:.2f}s, "
                  f"first token {phases['total_to_first_token']:.2f}s "
                  f"(first-request TTFT {first['ttft_s'] * 1000:.0f} ms, second {second['ttft_s'] * 1000:.0f} ms)"
                  + ("" if valid else f"  INVALID: wall clock jumped {clock_jump:.3f}s"))
```

- The comment explains the `first_token` definition: Ready time + the first request's own TTFT. The gap between Ready and our request actually leaving (port-forward setup takes a moment) is our overhead, so it is excluded from the phase and reported as `probe_gap_s`. This gives "first token if a request had been waiting the moment the pod became Ready", which is what a user queued behind a scale-up would experience.
- `all_offsets`: the clock offsets from the start of the run, from every watch event, from both probe sends, and from right now (`stamp()[1]` takes the offset of a fresh stamp). The first and last bracket the whole run, including the log lines in between.
- `clock_jump = max - min`: how much the wall clock moved relative to the monotonic clock during this run. `valid = clock_jump <= MAX_CLOCK_JUMP_S`.
- `run_record`: everything about this run, raw and derived: the phases, the raw milestone times (`events`, `log_times`) so phases can be recomputed differently later, `probe_gap_s`, and both full request results. `append_jsonl` writes it immediately, so a crash in run 15 keeps runs 1-14.
- The print shows progress per run, and marks invalid runs loudly with the size of the jump.

### Lines 277–284: Cleanup in `finally`, then reload the runs

```python
    finally:
        watcher.close()
        scale(cfg, cfg.cluster.initial_replicas)

    all_runs = [json.loads(line) for line in (out.path / "runs.jsonl").read_text().splitlines()]
    runs = [r for r in all_runs if r["valid"]]
    if not runs:
        raise PasError("every run was invalid (wall clock jumped); see runs.jsonl")
```

- `finally:` runs whether the loop finished, raised an error, or was interrupted with Ctrl-C. Without it, a failure would leave a `kubectl --watch` process running and the Deployment at 2 replicas, quietly holding CPUs and skewing the next measurement.
- `watcher.close()` stops the watch. `scale(cfg, cfg.cluster.initial_replicas)` restores the configured replica count (it doesn't wait for it).
- If the loop raised, the exception continues after `finally` and nothing below runs, so no summary is built from incomplete data.
- `all_runs`: the records are read back from `runs.jsonl` (the single source of truth, rather than a second in-memory list). The folder is new, so it holds only this invocation's runs.
- `runs = [... if r["valid"]]`: only valid runs enter the statistics. If none is valid, fail loudly.

### Lines 285–304: Summary, printout and profile update

```python
    names = list(runs[0]["phases_s"])
    summary = {
        "condition": condition,
        "runs": len(runs),
        "invalid_runs": len(all_runs) - len(runs),   # excluded: the wall clock jumped during them
        "phases_s": {n: summarize(r["phases_s"][n] for r in runs) for n in names},
        "first_request_ttft_s": summarize(r["first_request"]["ttft_s"] for r in runs),
        "second_request_ttft_s": summarize(r["second_request"]["ttft_s"] for r in runs),
        "probe_gap_s": summarize(r["probe_gap_s"] for r in runs),
    }
    out.write_json("summary.json", summary)
    print(f"\n{'phase':24s} median and spread over {len(runs)} valid runs"
          + (f" ({summary['invalid_runs']} invalid, excluded)" if summary["invalid_runs"] else ""))
    for n in names:
        print(f"  {n:22s} {fmt_summary(summary['phases_s'][n])}")
    print(f"  {'first-request TTFT':22s} {fmt_summary(summary['first_request_ttft_s'], 1000, 'ms')}")
    print(f"  {'second-request TTFT':22s} {fmt_summary(summary['second_request_ttft_s'], 1000, 'ms')}")
    path = update_profile(cfg, ["startup", condition], {k: v for k, v in summary.items() if k != "condition"}, out.path)
    print(f"\nprofile updated: {path}")
    return out
```

- `names = list(runs[0]["phases_s"])`: phase names in order, from the first valid run (all runs of one condition have the same phases).
- `summary`: per phase, `summarize` over all valid runs (n, mean, std, min, p10, p50, p90, p95, p99, max), plus first- and second-request TTFT and `probe_gap_s`. `invalid_runs` records how many were excluded, so a reader can see if many were lost.
- `out.write_json("summary.json", summary)`: saved next to the raw data.
- The printout: a table with the median (p50) and the p10..p90 range per phase. TTFTs are shown in ms (`fmt_summary(..., 1000, 'ms')` multiplies by 1000).
- `update_profile(cfg, ["startup", condition], ...)`: writes the summary into `profiles/<hardware>/<model>.yaml` under `startup.<condition>`, replacing only that section and recording the results folder as `source`. The `condition` key itself is left out because it is already the section name.
- Returns the `RunDir` so the caller can print or use its path.

### Design notes

- **Own timestamps over Kubernetes' timestamps.** 1 s resolution would hide a 2 s startup. Stamping watch events on arrival trades a small constant delivery delay for millisecond resolution.
- **Two clocks, one check.** Wall time is needed to compare with log timestamps; monotonic time can't jump. Pairing them in `stamp()` turns a silent, impossible result (the 0.88 s startup) into a run marked invalid and excluded, with the evidence (`clock_jump_s`) kept.
- **Server-agnostic phases.** The log markers come from the backend, so the vLLM backend in Phase 2 can define its own phases (e.g. CUDA graph capture) without touching this file.
- **Measure the new replica, not the Service.** The port-forward pins the probe to the new pod; `probe_gap_s` keeps our tooling overhead out of the server's numbers.
- **Conditions are labels, not overwrites.** Warm, cold and emulated-delay results live side by side in the profile file.
- **Known limits.** The cold-cache condition is not a real cold read on WSL. `container_start` ends at the first log line, not at the exact process start. Milestones seen in one event get the same timestamp (a phase of 0). The `api` phase includes kubectl's own process start-up.
- **For the scale-down work (flag).** Each run's scale-down back to 1 uses Kubernetes' default victim choice. That doesn't affect this measurement, but it is the very decision Stage 5+ will make deliberately (victim selection, drain/replay/migrate).

## `src/pas/profiling/capacity.py`

**What this file is for.** It measures how much load *one* replica can take, for several request shapes ("mixes" of input and output length), and where latency starts to break the SLO. First a closed-loop sweep over concurrency finds the best sustainable request rate; then an open-loop sweep at fractions of that rate finds the highest rate that still meets the SLO. That last number, the **usable capacity per replica**, is what an autoscaler divides demand by to decide how many replicas it needs. A reference step at the start and at the end checks whether the machine drifted during the sweep, and is stored so that later experiments can check whether the machine still performs like it did (`session_check`, Stage 4). `judge_capacity` recomputes the SLO verdicts from the stored numbers, so changing the SLO never requires measuring again.

**Where it fits.** `pas profile capacity [--target local|cluster]` in `cli.py` calls `profile_capacity(cfg, target)`; `scripts/stage3/measure_all.py` calls it with `"cluster"`. `replay()` in `pas/replay.py` calls `session_check` before a replay when asked to (`pas replay --session-check`, and every replay of `scripts/stage4/replay_fixed.py`), and `tests/test_stage3.py` / `tests/test_stage4.py` test `_meets_slo` and `judge_capacity`. The load itself comes from `pas/loadgen.py` (`closed_loop`, `open_loop`, `poisson_arrivals`, `same_shape`, `step_summary`), prompts from `pas/prompts.py`, output folders from `pas/results.py`, the profile file from `pas/profiling/store.py`, the SLO limits from `pas/slo.py` (`SloModel`, page 08), and, for the cluster target, `apply_model_server` and `wait_settled` from `pas/deploy/cluster.py`. The SLO settings are the `slo:` section and all sweep settings live under `profiling.capacity` in `configs/base.yaml`.

### Lines 1–17: Docstring: closed loop, open loop, reference

```python
"""Per-replica capacity: how much load can ONE replica take, and where does latency break?

For each request shape ("mix" = input tokens, output tokens):
  1. Closed loop at each concurrency (1, 2, 4, ...): throughput and latency
     when N requests are always in flight. Gives the throughput curve and the
     best request rate the replica can sustain.
  2. Open loop (Poisson arrivals) at fractions of that best rate: p95 TTFT and
     p95 TPOT as arrival rate grows. The highest rate that meets the SLO is the
     replica's usable capacity, the number an autoscaler divides demand by.

A reference point (first mix, concurrency 1) is measured at the very start
and at the very end. If they differ, the machine drifted during the sweep
(heat, background load) and the numbers in between are suspect.

Everything is recorded per request in requests.jsonl; steps.jsonl and the
profile file hold the summaries.
"""
```

- "Request shape" matters because cost per request depends on input length (prefill work) and output length (number of decode steps). The default mixes are `[128,128]`, `[512,128]`, `[1024,64]`, `[128,512]`.
- **Closed loop** (see `loadgen.py`): N clients, each sends its next request as soon as the previous one finishes. The load adapts to the server: if it slows, clients wait. This measures maximum throughput at each concurrency (1, 2, 4, 8) but can never overload the server, so it hides queueing.
- **Open loop**: requests arrive on a schedule, regardless of whether the server keeps up, like real users. "Poisson arrivals" means random, independent arrivals at a given average rate (gaps between them are exponentially distributed). This is the only way to see queues build up and TTFT explode as the rate approaches capacity.
- p95 TTFT (time to first token) and p95 TPOT (time per output token) are the SLO metrics: "95% of requests are at least this fast". Since Stage 4 the TTFT limit can depend on the prompt length (`slo.mode: scaled`); the concurrency-1 step of each mix provides that mix's idle TTFT.
- The **reference** is the first mix at concurrency 1, measured first and last. If the two differ, something changed during the ~hour-long sweep (laptop heating up and throttling, background load), and everything in between is suspect.
- The last paragraph: every single request is kept in `requests.jsonl`, so any metric can be recomputed later without re-running; `steps.jsonl` and the profile file hold summaries.

### Lines 19–39: Imports and the prompt pool size

```python
from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Coroutine

import httpx

from pas.backends import get_backend
from pas.config import Config, server_url
from pas.deploy.cluster import apply_model_server, cluster_exists, wait_settled
from pas.loadgen import closed_loop, open_loop, poisson_arrivals, same_shape, step_summary
from pas.profiling.store import update_profile
from pas.prompts import PromptFactory
from pas.results import RunDir, require_ac_power
from pas.slo import SloModel
from pas.util import PasError

NAN = float("nan")      # shown for TPOT when a step has none (1-token outputs have no gaps between tokens)
PROMPTS_PER_MIX = 120   # distinct prompts prepared per mix (reused in a cycle if a step needs more)
```

- `asyncio`: runs the load-generator coroutines. `math`: `math.isnan`, to recognise a missing TPOT in `_meets_slo`. `time`: `time.sleep` between steps. `Coroutine`: the type of the `load` argument of `run_step`.
- `httpx`: the health check before starting.
- From the project: the backend, `Config` and `server_url`, three cluster helpers, the five load-generation functions (`same_shape` turns Poisson send times into the `Planned` list `open_loop` takes), `update_profile`, `PromptFactory`, `RunDir`/`require_ac_power`, `SloModel` (the shared SLO rules from `src/pas/slo.py`, also used by the trace replay), and `PasError`.
- `NAN = float("nan")`: "not a number", a float value meaning "no value". Used when a step has no TPOT (1-token outputs have no gaps between tokens): it prints as `nan` and stays a number in the profile file, so the code never crashes on a missing TPOT.
- `PROMPTS_PER_MIX = 120`: distinct prompts prepared per mix before measuring. A long step can need more; `loadgen` then cycles through them. Reuse is harmless with prompt caching off (llama.cpp here), and every prompt has a unique start (`prompts.py`), so even a prefix cache would only help on exact repeats.

### Lines 42–57: `_compact`: what one step contributes to the profile file

```python
def _compact(step: dict, min_requests: int) -> dict:
    """The handful of numbers worth keeping in the profile file for one step."""
    if not step.get("ok"):
        return {"ok": 0, "errors": step.get("requests", 0)}
    return {
        # Fewer requests than asked for (the step hit max_step_s): its p95 is weak evidence.
        "low_count": step["ok"] < min_requests,
        "req_per_s": round(step["req_per_s"], 3),
        "output_tok_per_s": round(step["output_tok_per_s"], 1),
        "ttft_p50_s": round(step["ttft_s"]["p50"], 4), "ttft_p95_s": round(step["ttft_s"]["p95"], 4),
        "tpot_p50_s": round(step["tpot_s"].get("p50", NAN), 4),
        "tpot_p95_s": round(step["tpot_s"].get("p95", NAN), 4),
        "e2e_p50_s": round(step["e2e_s"]["p50"], 3),
        "generator_lagging": step["generator_lagging"],
        "requests": step["requests"], "errors": step["errors"],
    }
```

- The profile file must stay readable, so each step is reduced to a handful of numbers (the full summary stays in `steps.jsonl`).
- `if not step.get("ok"):` a step where no request succeeded (`ok` is 0) has no latency numbers (`step_summary` returns only `requests` and `ok` then), so record just that everything failed.
- `"low_count": step["ok"] < min_requests`: flags a step that collected fewer successful requests than asked for. A p95 from very few requests is weak evidence (the p95 of 4 values is basically the maximum). Earlier versions ended steps by time only, and some p95s came from just 1–4 requests; the step-length rules (below and in `loadgen.closed_loop`) fix that, and this flag marks the steps where they couldn't (the step hit `max_step_s`, or, for an open-loop step, the random Poisson arrivals happened to produce fewer than the target).
- Throughput (`req_per_s`, `output_tok_per_s`), p50/p95 of TTFT and TPOT, p50 of end-to-end latency, and request/error counts, rounded to sensible precision (`round(x, 4)` = 0.1 ms for latencies).
- TPOT uses `.get("p50", NAN)` (the `NAN` constant above): TPOT (time per output token) is the average gap between generated tokens, so a request that produces a single token has none, and if every request of a step was like that, `summarize` returns just `{"n": 0}` without percentiles. Then the value becomes `nan` ("not a number", the floating-point way to say "undefined"; YAML writes it as `.nan`) instead of the code crashing with `KeyError`.
- `"generator_lagging"`: copied from `step_summary`; `True` means this (open-loop) step's arrival rate was not actually delivered because the load generator fell behind, so its latencies should not be trusted as "the server at this rate".

### Lines 60–69: `mix_slo`: the SLO for one request shape

```python
def mix_slo(cfg: Config, mix: dict) -> SloModel:
    """The SLO for one request shape. In scaled mode its idle TTFT is this shape's own
    concurrency-1 median, measured in the same sweep."""
    if cfg.slo.mode != "scaled":
        return SloModel(cfg)
    idle = next((c.get("ttft_p50_s") for c in mix["closed_loop"] if c["concurrency"] == 1), None)
    if idle is None:
        raise PasError(f"shape with {mix['input_tokens']} prompt tokens has no concurrency-1 TTFT "
                       "(every request failed?); the scaled SLO needs it as the idle reference")
    return SloModel(cfg, [(mix["input_tokens"], idle)])
```

- Builds the `SloModel` (from `src/pas/slo.py`, page 08) that judges one mix's steps. `mix` is a dict with at least `input_tokens` and `closed_loop`, the list of compact closed-loop steps.
- In `fixed` mode the limits are the same for every request, so `SloModel(cfg)` needs no measurements.
- In `scaled` mode the TTFT limit is `ttft_scale` times the TTFT this prompt length has on an idle replica. The best estimate of that for this mix is its own concurrency-1 step (one request at a time, so no queueing), measured minutes earlier in the same sweep. `next(generator, None)` returns the first item of the generator expression, or `None` if it produces nothing: here, the median TTFT (`ttft_p50_s`) of the step with `concurrency == 1`. `c.get("ttft_p50_s")` (instead of `c["ttft_p50_s"]`) also gives `None` when that step exists but has no TTFT, which is how `_compact` stores a step where every request failed.
- `if idle is None: raise PasError(...)`: without the idle TTFT there is no scaled limit to compute, so stop with a message that names the shape and the likely cause, instead of a bare `KeyError` or `StopIteration` from deep inside a generator. The two string pieces next to each other are joined by Python into one message (implicit concatenation); only the first is an f-string because only it inserts a value.
- `SloModel(cfg, [(input_tokens, idle)])` gets one (prompt length, idle TTFT) point. `SloModel` normally fits a straight line through the points of all mixes (used by the replay, where every request has its own length); with a single point the "line" is flat, so the limit is exactly `ttft_scale × idle` for this mix.
- Why a mix's own point and not the line through all mixes: the sweep judges the mix against the machine as it is during this sweep, the same session.

### Lines 72–81: `_meets_slo`: did a step meet the SLO?

```python
def _meets_slo(slo: SloModel, input_tokens: int, entry: dict) -> bool:
    """A step (compact entry) meets the SLO if p95 TTFT and p95 TPOT are within the limits and nothing failed.

    TPOT is undefined for 1-token outputs (no gaps between tokens; stored as NaN); then only TTFT is checked.
    """
    if "ttft_p95_s" not in entry or entry["errors"]:
        return False
    tpot = entry["tpot_p95_s"]
    return (entry["ttft_p95_s"] <= slo.ttft_limit_s(input_tokens)
            and (math.isnan(tpot) or tpot <= slo.tpot_limit_s))
```

- It judges a *compact entry* (the output of `_compact`, the form stored in the profile file), not a full step summary. That is what makes `judge_capacity` below possible: verdicts can be recomputed from the profile alone. `input_tokens` is needed because in scaled mode the TTFT limit depends on the prompt length.
- The docstring states the rule: **no** errors (a server that fails requests doesn't meet any SLO, however fast the rest are), p95 TTFT within the TTFT limit, p95 TPOT within the TPOT limit.
- `if "ttft_p95_s" not in entry or entry["errors"]: return False`: an entry without `ttft_p95_s` is one where every request failed (`_compact` then stores only `ok` and `errors`). `or` stops at the first true value ("short-circuit"); `entry["errors"]` counts as true when it is any non-zero number.
- `tpot = entry["tpot_p95_s"]`: `nan` when the step had no TPOT values (1-token outputs, see `_compact`).
- The `return`: p95 TTFT at most `slo.ttft_limit_s(input_tokens)` (seconds), **and** either there is no TPOT to judge (`math.isnan(tpot)`; `nan` can't be tested with `==`, because `nan == nan` is false) or it is within `slo.tpot_limit_s`. Everything is in seconds now; the old version compared against `slo.ttft_ms` with a `* 1000`. `tests/test_stage3.py` checks a step without TPOT, a step with an error, and a step where everything failed.

### Lines 84–105: `judge_capacity`: verdicts and usable capacity from stored numbers

```python
def judge_capacity(cfg: Config, mixes: dict) -> dict:
    """(Re)compute `meets_slo` and `max_rate_meeting_slo` for every shape under the configured SLO.

    The profile keeps the raw percentiles, so changing the SLO never requires
    re-measuring: this recomputes the verdicts from stored numbers. Usable
    capacity = the highest rate such that it and every lower rate met the SLO
    (conservative: a lucky pass above an unlucky fail doesn't count), and never
    more than the closed-loop maximum: above it the queue grows without bound,
    just too slowly for a ~30-request step to show it under a generous TTFT
    limit (seen for 512-token prompts, NOTES.md Stage 4).
    """
    for mix in mixes.values():
        slo = mix_slo(cfg, mix)
        max_ok, all_ok = 0.0, True
        for entry in sorted(mix["open_loop"], key=lambda e: e["rate_per_s"]):   # lowest rate first
            entry["meets_slo"] = _meets_slo(slo, mix["input_tokens"], entry)
            all_ok = all_ok and entry["meets_slo"]
            if all_ok:
                max_ok = entry["rate_per_s"]
        mix["ttft_limit_s"] = round(slo.ttft_limit_s(mix["input_tokens"]), 3)
        mix["max_rate_meeting_slo"] = min(max_ok, mix["max_req_per_s"])
    return mixes
```

- `mixes` is the `mixes` dict of a capacity summary (one entry per request shape, as built in `profile_capacity` below or loaded from a profile file). The function writes the verdicts into it and returns it.
- The first docstring paragraph is the reason this function exists (Stage 4). When the user changed the SLO on 2026-10-09 (fixed 2 s → 5 × idle TTFT), the stored percentiles were enough to re-judge the existing profile; measuring the sweep again would have taken over an hour and, because the laptop varies between sessions, would have changed the numbers too.
- *Usable capacity* (the rest of the docstring): the highest tested rate such that it **and every lower rate** met the SLO. If 0.75 × best fails by noise and 0.9 × best passes, capacity stays at 0.5 × best. Deliberately conservative: an autoscaler that trusted an isolated lucky pass would under-provision.
- And never above the closed-loop maximum (`max_req_per_s`): above it, requests arrive faster than the replica can finish them, so the queue keeps growing. With a generous TTFT limit (5 × idle for a 512-token prompt is about 14 s) a step of ~30 requests ends before the queue has grown enough to break p95, so the 1.2 × best step can "pass". That was seen in the re-judged profile for 512-token prompts (NOTES.md, Stage 4); a pass that cannot last is not capacity.
- The loop, per mix: build its SLO (`mix_slo`); `max_ok` is the best rate so far, `all_ok` whether every step so far met the SLO. For each open-loop entry, lowest rate first: store its verdict in `entry["meets_slo"]`; `all_ok and ...` stays `False` forever after the first failure; while it is still `True`, raise `max_ok` to this entry's rate.
- `sorted(mix["open_loop"], key=lambda e: e["rate_per_s"])`: walk the entries in increasing rate, whatever order they are stored in. The "every lower rate also passed" rule only works in that order. The sweep happens to store them that way, but a profile edited by hand or merged from two runs might not, and then the rule would silently give a wrong capacity. `key=lambda e: e["rate_per_s"]` tells `sorted` to compare entries by their rate. `sorted` returns a new list of the *same* dict objects, so `entry["meets_slo"] = ...` still writes into the profile's entries.
- `mix["ttft_limit_s"]` stores the TTFT limit that was applied (rounded to ms), so a reader of the profile sees what "meets the SLO" meant for this shape without recomputing it.
- `mix["max_rate_meeting_slo"] = min(max_ok, mix["max_req_per_s"])`: the cap described above. `tests/test_stage4.py` checks the recomputation and the cap.

### Lines 108–115: `_line`: one printed line per step

```python
def _line(label: str, step: dict) -> str:
    if not step.get("ok"):
        return f"  {label:22s} all {step.get('requests', 0)} requests failed"
    return (f"  {label:22s} n={step['ok']:3d} {step['req_per_s']:6.2f} req/s {step['output_tok_per_s']:7.1f} tok/s | "
            f"TTFT p50 {step['ttft_s']['p50'] * 1000:6.0f} p95 {step['ttft_s']['p95'] * 1000:6.0f} ms | "
            f"TPOT p50 {step['tpot_s'].get('p50', NAN) * 1000:5.1f} p95 {step['tpot_s'].get('p95', NAN) * 1000:5.1f} ms"
            + (f" | {step['errors']} errors" if step["errors"] else "")
            + (" | LOAD GENERATOR LAGGING: rate not actually delivered" if step["generator_lagging"] else ""))
```

- Formats a step for the terminal: label, number of successful requests, req/s, output tok/s, TTFT p50/p95 in ms, TPOT p50/p95 in ms, and the error count only if there were errors.
- TPOT is read with `.get(..., NAN)`, like in `_compact`: a step with no TPOT prints `nan` instead of crashing (`test_capacity_line_prints_without_tpot` checks it).
- The last line appends a loud warning when `step_summary` flagged the step (`generator_lagging`): the open-loop requests left more than `MAX_LAG_S` late at p95, so the server never saw the intended rate and the step's numbers describe the load generator's limits, not the server's. The capitals make it hard to miss in a long sweep.
- Format specs such as `:6.2f` (width 6, 2 decimals) and `:22s` (pad to 22 characters) align the columns, so a sweep reads as a table.

### Lines 118–129: `session_check`: is the machine the same as when the profile was measured?

```python
SESSION_TOLERANCE = 0.10   # a session more than 10% off the profile's reference throughput gets a warning


def session_check(cfg: Config, url: str) -> dict:
    """Is the machine performing today like it did when the profile was measured?

    This laptop varies ~30% between sessions but only 2-5% within one
    (NOTES.md, Stage 3), so every experiment starts by re-measuring the
    profile's reference point (first request shape, one request at a time) and
    records the ratio. Comparing experiments from sessions whose ratios differ
    is comparing machines, not policies.
    """
```

- `SESSION_TOLERANCE = 0.10`: how far today's reference throughput may be from the profile's before a warning is printed (±10 %).
- `session_check` (Stage 4) answers a question the Stage 3 data raised: the same sweep measured on two days differed by about 30 % (power plan, background load, heat), while drift *within* one run was only 2–5 %. A capacity profile from one day therefore cannot be trusted blindly on another. The fix is cheap: re-measure one known point (the profile's reference step) at the start of each experiment, compare, and save the ratio with the results.
- The last sentence of the docstring is the rule for analysis: if two experiments ran in sessions whose ratios differ, their difference may come from the machine, not from the policies being compared.
- The check was tested on battery power, where the laptop throttles: it measured 78 % of the profile's throughput and printed the warning, as intended (NOTES.md, Stage 4).

### Lines 130–153: `session_check`: measure the reference again and compare

```python
    from pas.profiling.store import load_profile

    ref = load_profile(cfg).get("capacity", {}).get("reference")
    if not ref:
        raise PasError("the profile has no capacity reference point; run: uv run pas profile capacity")
    cp = cfg.profiling.capacity
    backend = get_backend(cfg)
    prompts = PromptFactory(url, backend, cfg.experiment.seed).make_many(ref["input_tokens"], cp.min_requests_per_step)
    print(f"session check: reference shape {ref['input_tokens']}/{ref['output_tokens']} tokens, one request at a time ...")
    step = step_summary(asyncio.run(closed_loop(url, backend, prompts, ref["output_tokens"], 1,
                                                cp.min_step_s, cp.max_step_s, cp.min_requests_per_step)))
    if not step.get("ok"):
        raise PasError("session check: every reference request failed")
    setup = load_profile(cfg)["capacity"].get("setup", {})
    if setup.get("params") not in (None, cfg.backend.params):
        print(f"  note: the profile was measured with backend params {setup['params']}, now {cfg.backend.params}")
    profile_tps = (ref["start"]["output_tok_per_s"] + ref["end"]["output_tok_per_s"]) / 2
    ratio = step["output_tok_per_s"] / profile_tps
    ok = abs(ratio - 1) <= SESSION_TOLERANCE
    print(_line("session reference", step))
    print(f"  {ratio:.0%} of the profile's reference throughput"
          + ("" if ok else "  <- outside ±10%: this machine is not performing like when the profile was measured"))
    return {"profile_output_tok_per_s": profile_tps, "now": _compact(step, cp.min_requests_per_step),
            "ratio": ratio, "within_tolerance": ok}
```

- `load_profile` is imported inside the function (a lazy import); only this function needs it.
- `ref = load_profile(cfg).get("capacity", {}).get("reference")`: the reference point that `profile_capacity` stores (see the summary at the end of this file). The chained `.get(..., {})` returns `None` instead of crashing when the profile has no capacity section; then a `PasError` says how to create one. Profiles measured before Stage 4 have no `reference` entry and need a new sweep (or a hand-added entry).
- `prompts = PromptFactory(...).make_many(ref["input_tokens"], cp.min_requests_per_step)`: 30 prompts (`min_requests_per_step`) of the reference length, built with the same seed as the profile. A fresh factory with the same seed produces the same sequence of prompts, so these are the first 30 of the 120 the profile prepared for that shape (given the same tokenizer).
- `step_summary(asyncio.run(closed_loop(..., 1, min_step_s, max_step_s, min_requests_per_step)))`: one client sending back to back, with the same step-length rules as the sweep, so the step is directly comparable to the stored reference.
- If no request succeeded, fail loudly: there is nothing to compare.
- `setup = load_profile(cfg)["capacity"].get("setup", {})`: `update_profile` (`store.py`) saves, with each profile section, the setup it was measured with (backend kind, image, server parameters). `.get("setup", {})` gives an empty dict for older profiles without it.
- `if setup.get("params") not in (None, cfg.backend.params):`: print a note when the profile was measured with different server parameters than the ones in use now (e.g. `ctx_size` was raised from 8192 to 10240 for the trace replay after the profile was measured). `x not in (None, y)` is true when `x` is neither missing nor equal to `y`, so old profiles without the information print nothing. It is a note, not an error: some parameter changes don't affect speed, and the ratio below shows whether this one did; but a reader comparing numbers should know.
- `profile_tps`: the profile's reference throughput, the average of its start and end reference steps (the sweep measured it twice). Output tokens per second is the compared number because it is the most stable one: at concurrency 1 it is just the decode speed.
- `ratio = now / profile`: e.g. 0.78 means the machine is 22 % slower today. `ok` is true when the ratio is within ±10 %.
- Two printed lines: the step in the usual format, then the ratio (`:.0%` prints 0.78 as `78%`) and, outside the tolerance, a warning. It warns rather than fails, like the drift check: the caller decides; the replay saves the result as `session_check.json` with its results.
- The returned dict holds the profile's number, today's step in compact form, the ratio and the verdict.

### Lines 156–172: `profile_capacity`: preconditions

```python
def profile_capacity(cfg: Config, target: str) -> RunDir:
    """`pas profile capacity`: closed- and open-loop sweeps on one replica."""
    power = require_ac_power(cfg)
    cp = cfg.profiling.capacity
    if 1 not in cp.concurrency:   # checked before measuring anything, not minutes into the sweep
        raise PasError("profiling.capacity.concurrency must include 1 (it is the idle reference for the SLO)")
    backend = get_backend(cfg)
    url = server_url(cfg, target)
    if target == "cluster":
        if not cluster_exists(cfg):
            raise PasError("no cluster; run: uv run pas cluster up")
        apply_model_server(cfg)   # deploy exactly this config
        wait_settled(cfg, 1)      # exactly one replica: the Service then has a single backend
    try:
        httpx.get(url + backend.container_spec().health_path, timeout=5).raise_for_status()
    except httpx.HTTPError as e:
        raise PasError(f"no healthy model server at {url} ({e}); for --target local run: uv run pas serve") from e
```

- `require_ac_power`: refuse to measure on battery (throttled CPU).
- `cp`: the `profiling.capacity` settings.
- `if 1 not in cp.concurrency: raise PasError(...)`: the concurrency-1 step (one request at a time) is the idle TTFT that the scaled SLO is built on (`mix_slo`), so a config without it is rejected. It is checked first, before deploying or measuring anything: a config error should cost seconds, not the minutes of a closed-loop sweep (an earlier version checked it only after the first shape's sweep).
- `url = server_url(cfg, target)`: `"local"` = the single `pas serve` container, `"cluster"` = the Kubernetes Service.
- For the cluster: check it exists, `apply_model_server(cfg)` deploys exactly this config, and `wait_settled(cfg, 1)` waits until **exactly one** replica is Ready. That matters: the Service spreads requests over all ready pods, so with two replicas we would measure two replicas' capacity and call it one.
- The health check: `GET <url>/health` (the path comes from `container_spec()`, the one place launch settings live) with a 5 s timeout; `raise_for_status()` turns a non-2xx answer into an exception. `httpx.HTTPError` covers both "nothing listening" and a bad status. It becomes a `PasError` with a hint; `from e` keeps the original error attached for debugging.

### Lines 174–178: Results folder and prompts

```python
    out = RunDir(cfg, "capacity")
    print(f"capacity profile on {target} ({url}), power={power}, results -> {out.path}")
    factory = PromptFactory(url, backend, cfg.experiment.seed)
    print("preparing prompts of exact token lengths ...")
    prompts = {(i, o): factory.make_many(i, PROMPTS_PER_MIX) for i, o in cp.mixes}
```

- `out = RunDir(cfg, "capacity")`: a new results folder with the resolved config and environment snapshot.
- `factory = PromptFactory(url, backend, cfg.experiment.seed)`: seeded, so the same seed gives the same prompts on every run.
- `prompts = {(i, o): factory.make_many(i, PROMPTS_PER_MIX) for i, o in cp.mixes}`: 120 prompts of exactly `i` input tokens per mix, built *before* any timing (each one takes a few tokenizer calls). The key is the tuple `(i, o)`. `cp.mixes` comes from YAML as a list of lists, and `for i, o in ...` unpacks each pair.

### Lines 180–188: `run_step`: run one load step and record it

```python
    def run_step(mode: str, mix: tuple[int, int], load: Coroutine, **tags) -> dict:
        """Run one load step (`load` = a closed_loop/open_loop coroutine), log it, rest, return its summary."""
        records = asyncio.run(load)
        for r in records:
            out.append_jsonl("requests.jsonl", {"mode": mode, "input_tokens": mix[0], "output_tokens": mix[1], **tags, **r})
        step = {"mode": mode, "input_tokens": mix[0], "output_tokens": mix[1], **tags, **step_summary(records)}
        out.append_jsonl("steps.jsonl", step)
        time.sleep(cp.settle_s)
        return step
```

- A function defined inside `profile_capacity` (a closure): it can use `out` and `cp` from the enclosing function without passing them.
- `load: Coroutine`: the caller passes a *coroutine object*, e.g. `closed_loop(url, backend, ...)`. Calling an `async def` function does not run it; it only creates this object, with all arguments bound. `asyncio.run(load)` then creates an event loop, runs the coroutine to completion, and returns its result (the list of request records). This lets one `run_step` serve both closed and open loop: the caller decides *what* to run, `run_step` handles the bookkeeping.
- `**tags`: extra labels (e.g. `concurrency=4`, or `rate_per_s=...`) added to every record, so each request line in `requests.jsonl` says which step it belongs to.
- `step = {..., **step_summary(records)}`: the step's labels plus its summary (throughput from wall time, latency percentiles). Appended to `steps.jsonl`.
- `time.sleep(cp.settle_s)`: a short idle gap (3 s) so that requests still queued from one step can't leak into the next step's latencies.

### Lines 190–197: The reference step and the step-length rules

```python
    def reference(label: str) -> dict:
        mix = tuple(cp.mixes[0])
        step = run_step("reference", mix, closed_loop(url, backend, prompts[mix], mix[1], 1, *limits), when=label)
        print(_line(f"reference ({label})", step))
        return step

    limits = (cp.min_step_s, cp.max_step_s, cp.min_requests_per_step)   # closed-loop step length rules
    ref_start = reference("start")
```

- `reference(label)`: closed loop, first mix, concurrency 1, with the same step-length rules as every other step, tagged `when="start"` or `"end"`. `tuple(cp.mixes[0])` converts the YAML list into the tuple used as the prompts key.
- `limits` is defined *after* `reference` in the code but before `reference` is first called. That works because a closure looks a name up when it runs, not when it is defined.
- `limits = (cp.min_step_s, cp.max_step_s, cp.min_requests_per_step)`: the closed-loop step rules (passed with `*limits` as `min_s, max_s, min_requests`). A step keeps starting requests while it is younger than `min_step_s` (20 s) **or** fewer than `min_requests_per_step` (30) have been started, but never after `max_step_s` (360 s). So fast settings run for 20 s, and slow settings run until they have 30 requests, up to the cap.
- `ref_start = reference("start")`: measured before anything else.

### Lines 198–209: Per mix: the closed-loop concurrency sweep

```python
    results = {}
    for i, o in cp.mixes:
        mix = (i, o)
        print(f"\nmix: {i} input tokens, {o} output tokens")
        closed = []
        for c in cp.concurrency:
            step = run_step("closed", mix, closed_loop(url, backend, prompts[mix], o, c, *limits), concurrency=c)
            print(_line(f"closed, concurrency {c}", step))
            closed.append({"concurrency": c, **_compact(step, cp.min_requests_per_step)})
        best = max((s.get("req_per_s", 0) for s in closed), default=0)
        if best <= 0:
            raise PasError(f"mix {mix}: no request succeeded in the closed-loop sweep")
```

- `results`: one entry per mix, built below.
- For each mix, for each concurrency `c` in `[1, 2, 4, 8]`: run a closed-loop step with `c` clients and `o` output tokens per request, print it, and keep its compact form tagged with `concurrency`.
- What to expect: throughput rises with concurrency while the server can batch requests together (llama.cpp's `parallel` slots), then flattens; TPOT grows as more requests share the CPU.
- `best = max(... req_per_s ...)`: the highest request rate any concurrency achieved (not necessarily the highest concurrency). `s.get("req_per_s", 0)` treats failed steps as 0, and `default=0` covers an empty list.
- If nothing succeeded, there is no rate to sweep from: fail loudly.

### Lines 210–222: Per mix: the open-loop rate sweep

```python
        slo = mix_slo(cfg, {"input_tokens": i, "closed_loop": closed})
        opened = []
        for f in cp.rate_fractions:
            rate = best * f
            # At least min_requests_per_step arrivals and min_step_s seconds, at most max_step_s.
            arrivals = poisson_arrivals(rate, cfg.experiment.seed, min_s=cp.min_step_s, max_s=cp.max_step_s,
                                        min_count=cp.min_requests_per_step)
            step = run_step("open", mix, open_loop(url, backend, same_shape(arrivals, prompts[mix], o)),
                            rate_per_s=rate, fraction_of_best=f)
            entry = {"rate_per_s": round(rate, 3), "fraction_of_best": f, **_compact(step, cp.min_requests_per_step)}
            ok = _meets_slo(slo, i, entry)
            print(_line(f"open, {rate:.2f} req/s ({f:.0%})", step) + ("" if ok else "  <- misses SLO"))
            opened.append(entry)
```

- `slo = mix_slo(cfg, {...})`: this mix's SLO, built from the closed-loop steps just measured. It is only used for the printout here; the stored verdicts come from `judge_capacity` after all mixes.
- `rate = best * f` for each fraction in `[0.5, 0.75, 0.9, 1.0, 1.2]`. Going beyond 1.0 on purpose shows the overload behaviour: above capacity the queue grows without bound, and TTFT explodes.
- `poisson_arrivals(rate, seed, min_s=..., max_s=..., min_count=...)`: the send times. The schedule gets at least `min_requests_per_step` arrivals (and lasts at least `min_step_s`), but stops at `max_step_s`; at very low rates the cap wins and the step gets fewer requests, which `low_count` then flags. An earlier version sized the step by duration (`30 / rate` seconds); with a fixed seed that produced exactly 23 arrivals at every rate, so every open-loop step fell short of 30. Counting arrivals fixes that.
- The same seed for every step means the same random pattern, just stretched or squeezed by the rate ("common random numbers"), so steps differ only in rate, not in luck, and the run is reproducible.
- `open_loop(url, backend, same_shape(arrivals, prompts[mix], o))`: `same_shape` turns the send times into a list of `Planned` requests, all with this mix's prompts (cycled) and output length `o`; `open_loop` sends each at its time, whether or not earlier ones finished.
- `entry = {...}`: the rate, the fraction of the best rate, and the compact step. This is exactly the form stored in the profile, and `_meets_slo(slo, i, entry)` judges it in that form, so the printed verdict and the stored one (from `judge_capacity`) use the same rule.
- Misses are marked in the printout with `<- misses SLO`.

### Lines 223–230: Per-mix result, the verdicts and the closing reference

```python
        results[f"in{i}_out{o}"] = {
            "input_tokens": i, "output_tokens": o,
            "max_req_per_s": round(best, 3),
            "max_output_tok_per_s": max(s.get("output_tok_per_s", 0) for s in closed),
            "closed_loop": closed, "open_loop": opened,
        }
    judge_capacity(cfg, results)
    ref_end = reference("end")
```

- `results["in128_out128"] = {...}`: the mix's shape, `max_req_per_s` (best closed-loop rate), `max_output_tok_per_s` (best closed-loop token throughput; `s.get(..., 0)` skips failed steps), and the compact closed- and open-loop steps.
- `judge_capacity(cfg, results)`: after all mixes, adds `meets_slo` to every open-loop entry and `ttft_limit_s` and `max_rate_meeting_slo` (the usable capacity) to every mix, with the same function that re-judges a stored profile later. One code path for both, so they cannot disagree.
- `ref_end = reference("end")`: the reference again, after all mixes.

### Lines 232–246: Drift check, summary and profile update

```python
    drift = None
    if ref_start.get("ok") and ref_end.get("ok"):
        drift = ref_end["output_tok_per_s"] / ref_start["output_tok_per_s"] - 1
        print(f"\ndrift check: reference throughput changed by {drift:+.1%} between start and end"
              + ("  <- more than 10%: treat results with care" if abs(drift) > 0.10 else ""))
    summary = {"target": target, "slo": cfg.slo.model_dump(), "mixes": results,
               # The reference point, kept so later sessions can check the machine against it (session_check).
               "reference": {"input_tokens": cp.mixes[0][0], "output_tokens": cp.mixes[0][1],
                             "start": _compact(ref_start, cp.min_requests_per_step),
                             "end": _compact(ref_end, cp.min_requests_per_step)},
               "reference_drift": None if drift is None else round(drift, 4)}
    out.write_json("summary.json", summary)
    path = update_profile(cfg, ["capacity"], summary, out.path)
    print(f"profile updated: {path}")
    return out
```

- `drift`: relative change of reference throughput, end vs start (`+0.05` = 5% faster at the end). Only computed if both reference steps had successful requests; otherwise it stays `None`.
- A change of more than 10% is flagged in the printout: the machine's state changed during the sweep (heat, other load), so comparisons between early and late mixes are unreliable. It warns rather than fails, because the data may still be useful with care.
- `summary`: the target, the SLO used (`cfg.slo.model_dump()` turns the pydantic object into a plain dict, so the profile records which SLO "usable capacity" was judged against), all mixes, the reference point and the rounded drift.
- `"reference"` (Stage 4, see the comment): the reference shape (first mix) and its start and end steps in compact form. `session_check` reads it back in later sessions to see whether the machine still performs the same.
- Written to `summary.json`, then passed as is to `update_profile`, which stores it as the profile file's `capacity` section (replacing only that section, and adding `measured_at`, `source` and the per-section `setup`).
- Returns the results folder.

### Design notes

- **Closed loop finds the ceiling, open loop finds the usable capacity.** A closed loop can't overload the server, so its best rate is an upper bound; only Poisson arrivals reveal where queueing pushes p95 TTFT over the SLO.
- **Enough samples per p95.** `min_requests_per_step` within `[min_step_s, max_step_s]`, and `low_count` where that was impossible. Earlier p95s came from 1–4 requests; a p95 of so few values is close to just the maximum.
- **Conservative capacity.** "Highest rate where it and all lower rates met the SLO", capped at the closed-loop maximum, can't be inflated by one lucky step or by a step too short to show an overload.
- **Everything kept.** Per-request records allow recomputing any metric without re-running an hour of load, and the profile keeps percentiles rather than only verdicts, so `judge_capacity` can re-judge it under a new SLO.
- **One SLO definition.** `SloModel` (`src/pas/slo.py`) is shared with the trace replay, so "meets the SLO" means the same in the capacity profile and in replay results.
- **Sessions are compared, not assumed equal.** `session_check` re-measures the reference point at the start of an experiment; NOTES.md (Stage 3) found ~30 % differences between days.
- **Exactly one replica.** `wait_settled(cfg, 1)` before measuring through the Service; otherwise the Service would spread load over several pods.
- **Drift is reported, not corrected.** The reference pair only tells you whether to trust the run; it cannot fix it.
- **Load generator checked.** Open-loop steps whose requests left late (p95 lag above `MAX_LAG_S`) are flagged `generator_lagging` in the profile and on screen, so a slow generator is not mistaken for a slow server.
- **Limits.** Steps without TPOT (outputs of a single token) are handled everywhere (`_compact`, `_meets_slo`, `_line`). TTFT measured through the Service and kube-proxy includes that small extra hop, which is also what real users see.

## `scripts/stage3/measure_all.py`

**What this file is for.** It runs every Stage 3 measurement in one go: 20 replica startups, then the full capacity sweep of one replica through the Service. It is a script (no functions, no `main`), meant to be started once and left alone for about 1.5 hours, producing the numbers recorded in NOTES.md and the profile file.

**Where it fits.** It calls `profile_startup` (`pas/profiling/startup.py`) and `profile_capacity` (`pas/profiling/capacity.py`) with configs built by `load_config` (`pas/config.py`), the same functions behind `pas profile startup|capacity`. It expects the cluster from `pas cluster up` to be running.

### Lines 1–8: Docstring: what it runs and how to run it

```python
"""Run every Stage 3 measurement in sequence: replica startup, then single-replica capacity.

Takes about 1.5 hours. Keep the laptop plugged in and otherwise idle: anything
else using the CPU becomes part of the numbers. Each step writes its own
results folder and updates profiles/<hardware>/<model>.yaml.

Usage (cluster up):  uv run python scripts/stage3/measure_all.py
"""
```

- States the order (startup, then capacity), the duration (~1.5 h), and the measurement-hygiene rule: plugged in and otherwise idle, because on a laptop any other CPU use becomes part of the numbers.
- Each step writes its own results folder and updates `profiles/<hardware>/<model>.yaml`.
- Usage: with the cluster up, run it with `uv run python ...`.

### Lines 10–15: Imports

```python
import sys

from pas.config import load_config
from pas.deploy.cluster import restore_base_config
from pas.profiling.capacity import profile_capacity
from pas.profiling.startup import profile_startup
```

- `sys`: used once below, to make printed output line-buffered.
- `load_config`: builds a validated config from `base.yaml` plus overrides.
- `restore_base_config`: used at the end to put the cluster back as `base.yaml` describes it (`cluster.py`, page 03).
- The two profilers.

### Lines 17–19: Line-buffered output

```python
# Print each line as soon as it's written, even when output goes to a log file
# (Python otherwise buffers it, and the log looks stuck for minutes).
sys.stdout.reconfigure(line_buffering=True)
```

- When Python's output goes to a terminal, every line appears immediately. When it is redirected to a file (`> data/logs/stage3-measure.log`), Python collects output in a buffer and writes it in blocks of several kilobytes. During the Stage 3 run that made the log look frozen for many minutes while the sweep was progressing fine.
- `sys.stdout.reconfigure(line_buffering=True)` switches the buffering back to "write after every line", so `tail -f` on the log shows progress live. It applies to every `print` in this process, including the profilers'.

### Lines 21–29: The list of steps

```python
steps = [
    # 20 runs: some get excluded when the WSL wall clock jumps (NOTES.md, Stage 3).
    # No "cold page cache" step here: on WSL, Windows caches the virtual disk,
    # so dropping Linux's cache does not produce a real disk read (NOTES.md).
    ("replica startup", lambda: profile_startup(load_config(sets=[
        "experiment.name=stage3", "profiling.startup.runs=20"]))),
    ("capacity of one replica, via the Service", lambda: profile_capacity(load_config(sets=[
        "experiment.name=stage3"]), "cluster")),
]
```

- `steps` is a list of `(title, function)` pairs. Each function is a `lambda` (a small anonymous function), so nothing runs yet; the config is loaded and the profiler started only when the loop calls it.
- Startup: `load_config(sets=[...])` applies the same overrides as `--set` on the command line: `experiment.name=stage3` (it appears in the results folder name) and `profiling.startup.runs=20` (instead of the default 10).
- Why 20 runs: some runs are excluded when the WSL wall clock jumps (NOTES.md, Stage 3), so extra runs keep enough valid ones.
- Why no cold-page-cache step: on WSL, the Linux disk is a virtual disk file that Windows caches in its own RAM, so dropping Linux's page cache does not force a real disk read. The "cold" number would be misleading (NOTES.md).
- Capacity: base settings plus the experiment name, measured through the Service (`"cluster"`).

### Lines 30–36: Run the steps, always restore the cluster

```python
try:
    for i, (title, step) in enumerate(steps, 1):
        print(f"\n=== [{i}/{len(steps)}] {title} ===", flush=True)
        step()
finally:
    restore_base_config()   # leave the cluster as the base config describes it, replica count included
    print("\nall done; cluster restored to the base config", flush=True)
```

- `enumerate(steps, 1)` numbers the steps from 1 for the `[1/2]` header.
- `flush=True`: when the output goes to a log file (as for a long unattended run), Python buffers it; flushing makes each line appear immediately, so you can follow progress with `tail -f`.
- `step()` runs the step.
- `finally`: whether the steps succeed, fail or are interrupted, `restore_base_config()` re-applies the manifests from the **base** config and then sets the replica count to `initial_replicas`, so the cluster is left as `base.yaml` describes it, not as some measurement override left it.
- Why the explicit replica count: this used to call `apply_model_server(load_config())` alone. But `kubectl apply` only changes fields that changed *in the manifest*; a replica count changed with `kubectl scale` (as the profilers do) is not in the manifest's diff, so it stayed. A crash mid-measurement could leave extra replicas holding CPUs. `restore_base_config` is one shared function, used by this script and by `scripts/stage4/replay_fixed.py`, so the restore logic exists once.

### Design notes

- **Overrides, not edited config files.** The stage-specific settings are `sets=[...]` overrides, so `base.yaml` keeps the defaults (one source of truth) and every results folder still records its resolved config.
- **Deferred execution.** The lambdas make the step list pure data; the loop prints a header and runs each in order.
- **Leave things as you found them.** The `finally` restore means an aborted run doesn't leave an odd deployment behind for the next experiment.
- **Platform decision recorded in code.** The missing cold-cache step is explained where it is missing, pointing to NOTES.md.

## `tests/test_stage3.py`

**What this file is for.** Unit tests for the Stage 3 code that can be checked without Docker or a cluster: the statistics, the load-generation helpers, results folders and the AC-power guard, the profile file, the startup-phase arithmetic and log parsing, the emulated startup delay, the exact-length prompt factory, the closed-loop step rules, the clock-jump and generator-lag handling of `step_summary`, the SLO check, number formatting, and the "dirty git tree" check. Each test pins down one behaviour that a measurement silently depends on: if it broke, the experiments would still produce numbers, just wrong ones.

**Where it fits.** Run by `uv run pytest -q` (step 1 of "After changing code" in CLAUDE.md). It imports from `pas.config`, `pas.deploy.manifests`, `pas.loadgen`, `pas.stats`, `pas.results`, `pas.profiling.store`, `pas.profiling.startup`, `pas.profiling.capacity`, `pas.slo`, `pas.prompts`, `pas.client`, `pas.backends` and `pas.util` (for `PasError`). Where real code would touch the outside world (files in the repo, Docker, the server, the clock-driven network), the tests replace that piece with pytest's `monkeypatch` (temporarily swaps an attribute, restored after the test) and `tmp_path` (a fresh temporary directory per test).

### Lines 1–13: Docstring and imports

```python
"""Stage 3 tests: statistics, load-generation helpers, results folders, profile file,
startup-phase arithmetic and log parsing, emulated startup delay. No cluster needed."""

import json
import random
import subprocess

import pytest

from pas.config import load_config, server_url
from pas.deploy.manifests import EMULATED_DELAY_CONTAINER, llm_manifests
from pas.loadgen import poisson_arrivals, step_summary
from pas.stats import percentile, summarize
```

- The docstring lists what is covered and promises "No cluster needed", so these tests run anywhere in seconds.
- `json`, `random`, `subprocess`: used to read JSONL files, to seed a fake tokenizer's randomness, and to fake `subprocess.run`.
- `pytest`: for `pytest.approx` (compare floats with a tolerance; floating-point arithmetic is rarely exact) and `pytest.raises` (assert that code raises).
- The project imports needed by several tests; others import inside the test, close to where they are used.

### Lines 16–20: `test_percentile_matches_linear_interpolation`

```python
def test_percentile_matches_linear_interpolation():
    v = [1.0, 2.0, 3.0, 4.0]
    assert percentile(v, 0) == 1.0 and percentile(v, 100) == 4.0
    assert percentile(v, 50) == 2.5            # halfway between 2 and 3
    assert percentile(v, 25) == pytest.approx(1.75)
```

- `percentile` uses linear interpolation (numpy's default definition): position `k = (n-1) * p / 100`, then interpolate between the neighbours.
- With `[1, 2, 3, 4]`: p0 is the minimum, p100 the maximum, p50 lies halfway between 2 and 3 (2.5), and p25 is at position 0.75, i.e. 1.75.
- Catches an off-by-one in the position formula or a "nearest rank" implementation, which would shift every reported p50/p95 and make results incomparable with numpy or papers.

### Lines 23–27: `test_summarize_ignores_none_and_handles_empty`

```python
def test_summarize_ignores_none_and_handles_empty():
    s = summarize([3.0, None, 1.0, 2.0])
    assert s["n"] == 3 and s["p50"] == 2.0 and s["min"] == 1.0 and s["max"] == 3.0
    assert s["std"] == pytest.approx(1.0)
    assert summarize([]) == {"n": 0}
```

- `None` values are skipped (e.g. TPOT of a failed or one-token request), and `n` counts only real values.
- `std == 1.0` checks the *sample* standard deviation (divide by n−1): for 1, 2, 3 the squared deviations sum to 2, and 2/2 = 1. A population std (divide by n) would give 0.816.
- An empty input returns `{"n": 0}` instead of crashing, which `fmt_summary` and `_compact` rely on.

### Lines 30–36: `test_poisson_arrivals_rate_and_reproducibility`

```python
def test_poisson_arrivals_rate_and_reproducibility():
    a = poisson_arrivals(10, seed=1, min_s=200, max_s=200)
    assert a == poisson_arrivals(10, seed=1, min_s=200, max_s=200)   # same seed, same schedule
    assert all(0 < x < 200 for x in a) and a == sorted(a)
    assert 1800 < len(a) < 2200                                            # ~ rate * duration
    gaps = [b - a_ for a_, b in zip(a, a[1:], strict=False)]
    assert sum(gaps) / len(gaps) == pytest.approx(0.1, rel=0.1)           # mean gap = 1 / rate
```

- `min_s=200, max_s=200` asks for a plain fixed duration of 200 s (no minimum count).
- Same seed, same schedule: the open-loop steps are reproducible.
- All times lie inside `(0, 200)` and are sorted.
- Count ≈ rate × duration = 2000; the bounds 1800–2200 are about ±4.5 standard deviations (a Poisson count's std is √2000 ≈ 45), so a correct generator essentially never fails, while a wrong rate (e.g. using 1/rate as the rate) fails badly.
- The mean gap is ≈ 1/rate = 0.1 s (within 10%). `zip(a, a[1:])` pairs each arrival with the next to get the gaps.

### Lines 39–49: A record helper and `test_step_summary_throughput_uses_wall_time`

```python
def _rec(sent, e2e, tokens=10, ok=True, ttft=0.1, tpot=0.01, wall_offset=1000.0, lag=None):
    return {"sent_at": sent + wall_offset, "sent_mono": sent, "e2e_s": e2e, "ok": ok, "completion_tokens": tokens,
            "prompt_tokens": 5, "ttft_s": ttft, "tpot_s": tpot, "lag_s": lag}


def test_step_summary_throughput_uses_wall_time():
    s = step_summary([_rec(0.0, 1.0), _rec(1.0, 1.0), _rec(0.5, 0.2, ok=False)])
    assert s["requests"] == 3 and s["ok"] == 2 and s["errors"] == 1
    assert s["wall_s"] == pytest.approx(2.0)          # first send at 0, last finish at 2
    assert s["output_tok_per_s"] == pytest.approx(10.0)
    assert step_summary([_rec(0, 1, ok=False)])["ok"] == 0
```

- `_rec(...)`: builds a fake request record with just the fields `step_summary` reads. `sent` is the monotonic send time (`sent_mono`); the wall-clock `sent_at` is the same moment shifted by `wall_offset` (default 1000 s, an arbitrary different origin, as with the real clocks). Giving one record a different `wall_offset` simulates a wall-clock jump. `lag` fills `lag_s` (default `None`, as in a closed-loop record).
- Three records: two successes (sent at 0 and 1, each taking 1 s, 10 tokens) and one failure. `requests == 3`, `ok == 2`, `errors == 1`.
- `wall_s == 2.0`: from the first send (0) to the last *successful* finish (1 + 1). Throughput is total tokens over that wall time: 20 tokens / 2 s = 10 tok/s. This catches a classic bug: dividing by the sum of request durations, or ignoring overlap between concurrent requests, which gives a throughput that doesn't match what the server really delivered per second.
- The last line: an all-failed step returns `ok == 0` rather than dividing by zero.

### Lines 52–55: `test_step_summary_ignores_wall_clock_jumps`

```python
def test_step_summary_ignores_wall_clock_jumps():
    # The second request's wall time jumped back 0.8 s (WSL time sync); monotonic times are fine.
    s = step_summary([_rec(0.0, 1.0), _rec(1.0, 1.0, wall_offset=999.2)])
    assert s["wall_s"] == pytest.approx(2.0)
```

- The same two successful requests as above, but the second one's wall clock reads 0.8 s earlier than it should (`wall_offset=999.2` instead of 1000), as when WSL's time sync pulls the clock back mid-step (NOTES.md, Stage 3).
- The step still lasts 2.0 s: `step_summary` must use only the monotonic `sent_mono`. Computed from `sent_at`, it would come out as 1.2 s, and every throughput number would be inflated by 67%.

### Lines 58–60: `test_step_summary_flags_a_lagging_load_generator`

```python
def test_step_summary_flags_a_lagging_load_generator():
    assert not step_summary([_rec(0, 1, lag=0.001), _rec(1, 1, lag=0.002)])["generator_lagging"]
    assert step_summary([_rec(0, 1, lag=0.5), _rec(1, 1, lag=0.6)])["generator_lagging"]
```

- Lags of 1–2 ms (normal event-loop jitter) must not raise the flag; lags of 0.5–0.6 s (far above `MAX_LAG_S` = 0.1 s) must. Catches the lag being recorded but never acted on, which was the case before this check existed.

### Lines 63–71: `test_slo_check_without_tpot`

```python
def test_slo_check_without_tpot():
    from pas.profiling.capacity import _meets_slo
    from pas.slo import SloModel

    slo = SloModel(load_config(sets=["slo.mode=fixed"]))
    entry = {"errors": 0, "ttft_p95_s": 0.1, "tpot_p95_s": float("nan")}   # 1-token outputs: no TPOT
    assert _meets_slo(slo, 128, entry)
    assert not _meets_slo(slo, 128, {**entry, "errors": 1})
    assert not _meets_slo(slo, 128, {"ok": 0, "errors": 5})                  # every request failed
```

- `SloModel(load_config(sets=["slo.mode=fixed"]))`: the SLO in fixed mode, which needs no measurements (scaled mode would need idle TTFT points from a profile; this test is about the TPOT rule, not about scaling). `--set`-style overrides work in tests too.
- `entry` is a hand-made *compact* entry, the form `_compact` stores in the profile and `_meets_slo` judges since Stage 4. Its `tpot_p95_s` is `nan`, which is what `_compact` stores when every request produced a single token (no gaps between tokens, so no TPOT).
- `_meets_slo(slo, 128, entry)`: with a fast TTFT (100 ms) and no TPOT, a 128-token request shape must meet the SLO instead of failing on the `nan` (any comparison with `nan` is false, so a careless `tpot <= limit` would reject it).
- `{**entry, "errors": 1}` copies the dict with one field changed: a single error must still fail the SLO.
- `{"ok": 0, "errors": 5}` is what `_compact` stores for a step where every request failed (no latency fields at all): it must fail, not crash with `KeyError`.

### Lines 74–78: `test_fmt_summary_never_uses_scientific_notation_for_large_numbers`

```python
def test_fmt_summary_never_uses_scientific_notation_for_large_numbers():
    from pas.stats import fmt_summary

    out = fmt_summary(summarize([2.5, 2.6, 2.7]), scale=1000, unit="ms")
    assert "e+" not in out and "2600ms" in out
```

- Three TTFTs of about 2.6 s, printed in ms (`scale=1000`). The median must appear as `2600ms`, and no number may be written in scientific notation (`2.6e+03`), which `.3g` formatting alone would produce.

### Lines 81–84: `test_server_url_targets`

```python
def test_server_url_targets():
    cfg = load_config()
    assert server_url(cfg, "local") == f"http://localhost:{cfg.backend.local_host_port}"
    assert server_url(cfg, "cluster") == f"http://localhost:{cfg.cluster.llm_host_port}"
```

- `"local"` maps to the `pas serve` container's port and `"cluster"` to the Service's host port. A mix-up would silently measure the wrong server.

### Lines 87–97: `test_emulated_delay_adds_init_container_only_when_set`

```python
def test_emulated_delay_adds_init_container_only_when_set():
    def pod(cfg):
        return next(o for o in llm_manifests(cfg) if o["kind"] == "Deployment")["spec"]["template"]["spec"]

    assert pod(load_config())["initContainers"] == []
    init = pod(load_config(sets=["cluster.emulated_startup_delay_s=45"]))["initContainers"]
    assert len(init) == 1 and init[0]["name"] == EMULATED_DELAY_CONTAINER
    assert init[0]["command"] == ["sh", "-c", "sleep 45"]
    # It must hold the same resources as the server: the point is to emulate a replica that costs while loading.
    main = pod(load_config())["containers"][0]
    assert init[0]["resources"] == main["resources"]
```

- `pod(cfg)`: generates the manifests and returns the pod template of the Deployment (`next(...)` finds the first object of kind `Deployment`).
- With the default config, no init container: normal measurements are not affected.
- With `emulated_startup_delay_s=45`: exactly one init container, the expected name, and the command `sh -c "sleep 45"`.
- It must request the same resources as the server: the point is to emulate a replica that already *costs* while it loads. An init container with no CPU request would make the emulated startup free, and the waste measurement would be wrong.

### Lines 100–111: `test_run_dir_never_overwrites`

```python
def test_run_dir_never_overwrites(tmp_path, monkeypatch):
    from pas import results

    monkeypatch.setattr(results, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(results, "environment_snapshot", lambda cfg: {"stub": True})
    cfg = load_config(sets=["experiment.name=t"])
    a, b = results.RunDir(cfg, "x"), results.RunDir(cfg, "x")    # same second -> must not collide
    assert a.path != b.path and a.path.exists() and b.path.exists()
    assert (a.path / "config.yaml").exists()
    a.append_jsonl("r.jsonl", {"i": 1})
    a.append_jsonl("r.jsonl", {"i": 2})
    assert [json.loads(x)["i"] for x in (a.path / "r.jsonl").read_text().splitlines()] == [1, 2]
```

- `monkeypatch.setattr(results, "REPO_ROOT", tmp_path)`: results folders are created in a temporary directory instead of the real `results/`.
- `environment_snapshot` is replaced by a stub, because the real one calls Docker, PowerShell and hashes the model file.
- Two `RunDir`s created in the same second must get different folders (the second gets a `-2` suffix), so a measurement can never overwrite another's data.
- `config.yaml` is written into every folder (reproducibility), and `append_jsonl` appends lines in order.

### Lines 114–121: `test_require_ac_power`

```python
def test_require_ac_power(monkeypatch):
    from pas import results
    from pas.util import PasError

    monkeypatch.setattr(results, "power_source", lambda: "battery")
    with pytest.raises(PasError):
        results.require_ac_power(load_config())
    assert results.require_ac_power(load_config(sets=["experiment.require_ac_power=false"])) == "battery"
```

- `power_source` is faked to return `"battery"`. Then `require_ac_power` must raise a `PasError`, unless `experiment.require_ac_power=false`, in which case it returns the source.
- Catches the guard silently passing, which would let throttled battery runs (3x worse TTFT, NOTES.md Stage 1) into the results.

### Lines 124–138: `test_update_profile_replaces_only_its_section`

```python
def test_update_profile_replaces_only_its_section(tmp_path, monkeypatch):
    from pas.profiling import store

    monkeypatch.setattr(store, "REPO_ROOT", tmp_path)
    cfg = load_config()
    src = tmp_path / "results" / "run1"
    src.mkdir(parents=True)
    store.update_profile(cfg, ["startup", "warm"], {"x": 1}, src)
    store.update_profile(cfg, ["startup", "cold"], {"x": 2}, src)
    store.update_profile(cfg, ["capacity"], {"y": 3}, src)
    store.update_profile(cfg, ["startup", "warm"], {"x": 4}, src)   # re-measure one condition
    p = store.load_profile(cfg)
    assert p["startup"]["warm"]["x"] == 4 and p["startup"]["cold"]["x"] == 2 and p["capacity"]["y"] == 3
    assert p["startup"]["warm"]["source"] == "results/run1" and p["model"] == cfg.model.name
    assert p["startup"]["warm"]["setup"]["params"] == cfg.backend.params   # each section records its own setup
```

- The profile file is redirected to `tmp_path`, and a fake results folder `results/run1` is created inside it (the profile stores the source path relative to the repo root).
- Three sections are written (`startup.warm`, `startup.cold`, `capacity`), then `startup.warm` is written again, as when re-measuring one condition.
- Afterwards: warm has the new value, cold and capacity are untouched, `source` is the relative folder path, and the top-level `model` is filled in.
- The last line: each section carries its own `setup` (here the backend params it was measured with), not a shared top-level header that only the latest run would describe correctly.
- Catches a bug where updating one condition wipes the other conditions or the capacity results.

### Lines 141–149: `test_empty_profile_file_is_treated_as_empty`

```python
def test_empty_profile_file_is_treated_as_empty(tmp_path, monkeypatch):
    from pas.profiling import store

    monkeypatch.setattr(store, "REPO_ROOT", tmp_path)
    cfg = load_config()
    path = store.profile_path(cfg)
    path.parent.mkdir(parents=True)
    path.write_text("")
    assert store.load_profile(cfg) == {}
```

- Creates an empty profile file in a temporary directory (`write_text("")`). YAML parses an empty file as `None`, so without the `or {}` in `load_profile` this would return `None`, and the next `update_profile` would crash. It must return `{}`, the same as a missing file.

### Lines 152–163: `test_startup_phases_are_consecutive_and_sum_to_total`

```python
def test_startup_phases_are_consecutive_and_sum_to_total():
    from pas.profiling.startup import _phases

    markers = [("a", "x"), ("b", "y")]
    t = {"scale": 100.0, "created": 100.2, "scheduled": 100.3, "init_done": 105.3, "ready": 109.0}
    logs = {"process_start": 106.0, "a": 107.0, "b": 108.5}
    p = _phases(t, logs, markers, first_token_at=109.4)
    assert list(p)[:8] == ["api", "scheduling", "init_emulated_delay", "container_start", "a", "b",
                           "ready_detection", "first_token"]
    assert p["init_emulated_delay"] == pytest.approx(5.0) and p["b"] == pytest.approx(1.5)
    assert sum(p[k] for k in list(p)[:8]) == pytest.approx(p["total_to_first_token"])
    assert p["total_to_ready"] == pytest.approx(9.0)
```

- Made-up milestone times (seconds) with an init phase and two markers, and a first token at 109.4.
- The first 8 phase names must come out in the right order.
- `init_emulated_delay` = 105.3 − 100.3 = 5.0; marker `b` = 108.5 − 107.0 = 1.5: each phase is measured from the *previous* boundary.
- The 8 phases sum to `total_to_first_token` (no gap, no double counting), and `total_to_ready` = 109 − 100 = 9.
- Catches phases measured from the wrong point (e.g. all from the scale time) or a missing phase.

### Lines 166–183: `test_startup_log_parsing`

```python
def test_startup_log_parsing(monkeypatch):
    from pas.profiling import startup
    from pas.util import PasError

    log = ("2026-10-05T20:17:12.128141163Z warn: something\n"
           "2026-10-05T20:17:12.143519089Z I srv load_model: loading model '/models/x.gguf'\n"
           "2026-10-05T20:17:12.914344318Z I srv load_model: initializing, n_slots = 4\n"
           "2026-10-05T20:17:12.937340717Z I srv llama_server: model loaded\n"
           "2026-10-05T20:17:12.937401311Z I srv llama_server: listening on http://0.0.0.0:8080\n")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=log))
    cfg = load_config()
    from pas.backends import get_backend
    markers = get_backend(cfg).startup_log_markers
    times = startup._log_times(cfg, "pod", markers)
    assert times["weights_load"] - times["runtime_init"] == pytest.approx(0.770825, abs=1e-5)
    assert times["process_start"] < times["runtime_init"]
    with pytest.raises(PasError):   # a missing marker must fail loudly, not give a wrong phase
        startup._log_times(cfg, "pod", markers + [("never", "no such line")])
```

- `log`: five lines in the exact format of `kubectl logs --timestamps` for llama-server (nanosecond RFC 3339 timestamps), with real llama-server messages.
- `monkeypatch.setattr(subprocess, "run", ...)`: `startup.py` calls `subprocess.run(...)` through the `subprocess` module, so replacing the module's `run` makes `_log_times` receive this fake log instead of calling kubectl. The lambda accepts any arguments and returns a `CompletedProcess` with exit code 0 and our text as `stdout`.
- It uses the real backend's `startup_log_markers`, so the test also checks that those markers match real llama-server log lines.
- `weights_load − runtime_init` = 12.914344 − 12.143519 = 0.770825 s: proves the nanosecond timestamps are parsed (and truncated to microseconds) correctly.
- `process_start` is the first line (the `warn:` line), before `runtime_init`.
- Adding a marker that never appears must raise `PasError`: a missing marker must fail loudly, not produce a wrong phase.

### Lines 186–197: `test_prompt_factory_reaches_exact_length`

```python
def test_prompt_factory_reaches_exact_length():
    """Fake tokenizer: words count 1 token, except 'information' = 2. The factory must land exactly."""
    from pas.backends import get_backend
    from pas.prompts import PromptFactory

    pf = PromptFactory("http://unused", get_backend(load_config()), seed=3)
    pf._count = lambda client, text: sum(2 if w == "information" else 1 for w in text.split())
    pf.rng = random.Random(3)
    for n in (1, 5, 64, 300):
        assert pf._count(None, pf.make(n)) == n
    prompts = pf.make_many(20, 5)
    assert len(set(prompts)) == 5    # distinct: no shared prefixes for a prefix cache to exploit
```

- A **fake tokenizer**: `pf._count` is replaced on the instance by a lambda that counts words, with `information` counting as 2 tokens. That stands in for real tokenizers, where some words are several tokens, without needing a server. (`"http://unused"` is never contacted: creating an `httpx.Client` doesn't connect.)
- `pf.rng = random.Random(3)`: a fixed random generator, so the test is deterministic.
- For lengths 1, 5, 64 and 300, `make(n)` must produce exactly `n` tokens. The 2-token word forces the factory's fix-up loop (drop or add words) to work.
- `make_many(20, 5)` must return 5 *distinct* prompts: identical prompts would share prefixes a prefix cache could exploit, making requests look cheaper than real ones.

### Lines 200–217: `test_closed_loop_runs_until_min_requests`

```python
def test_closed_loop_runs_until_min_requests(monkeypatch):
    """With fast fake requests, the step must keep going until min_requests were started, even past min_s."""
    import asyncio

    from pas import loadgen
    from pas.client import RequestResult

    async def fake(client, url, backend, prompt, max_tokens):
        await asyncio.sleep(0.01)
        return RequestResult(ok=True, ttft_s=0.001, tpot_s=0.001, e2e_s=0.01, prompt_tokens=1, completion_tokens=2)

    monkeypatch.setattr(loadgen, "stream_completion", fake)
    recs = asyncio.run(loadgen.closed_loop("u", None, ["p"], 2, concurrency=2, min_s=0.0, max_s=5.0, min_requests=25))
    # Exactly 25: the count is checked and incremented with no await in between, so the
    # two clients can't both pass the check for request number 25.
    assert len(recs) == 25
    recs = asyncio.run(loadgen.closed_loop("u", None, ["p"], 2, concurrency=1, min_s=0.0, max_s=0.05, min_requests=10**6))
    assert len(recs) < 10                 # ...but never runs past max_s
```

- A **fake request coroutine** `fake` replaces `loadgen.stream_completion`: it takes the same arguments (the shared HTTP `client` first), waits 10 ms and returns a successful `RequestResult`. It is patched in `loadgen` (where the name is looked up when called), not in `pas.client`, because `loadgen` imported the name into its own namespace. `closed_loop` still builds a real `no_reuse_client()`, but creating one opens no connection, so no server is needed.
- First call: `min_s=0`, `max_s=5`, `min_requests=25`, two clients. The step must keep going until 25 requests were started (time alone would stop it immediately) and then stop. The test asserts exactly 25 (the comment): in `loadgen` the check (`keep_going()`) and the increment (`started += 1`) have no `await` between them, and asyncio only switches between coroutines at an `await`, so the two clients can never both pass the check for request number 25.
- Second call: an impossible `min_requests` with `max_s=0.05`. With 10 ms requests only about 5 fit, so fewer than 10 records: `max_s` is a hard cap.
- This is the regression test for the Stage 3 fix "minimum requests per load step": before it, steps ended by time alone, and some p95 values came from 1–4 requests.

### Lines 220–231: `test_git_dirty_ignores_profiles`

```python
def test_git_dirty_ignores_profiles(monkeypatch):
    from pas import results

    cfg = load_config()
    # Keep the test free of Docker and of hashing the model file.
    monkeypatch.setattr(results.shutil, "which", lambda name: None)
    monkeypatch.setattr(results, "file_sha256", lambda path: "x")
    monkeypatch.setattr(results, "_git", lambda *a: "?? profiles/laptop-cpu/x.yaml" if a[0] == "status" else "abc")
    monkeypatch.setattr(results, "power_source", lambda: "ac")
    assert results.environment_snapshot(cfg)["git_dirty"] is False
    monkeypatch.setattr(results, "_git", lambda *a: " M src/pas/cli.py" if a[0] == "status" else "abc")
    assert results.environment_snapshot(cfg)["git_dirty"] is True
```

- `environment_snapshot` records `git_dirty`: uncommitted changes mean the commit hash alone can't reproduce the run.
- The comment and the next two lines: `shutil.which` is faked to find no program, so `environment_snapshot` skips the Docker call (`docker_version` becomes `None`) and the test runs on a machine without Docker. (`results.shutil` is the `shutil` module itself, so this swaps `shutil.which` everywhere until the test ends, which is harmless here because `power_source`, the other user, is faked too.) `file_sha256` is faked so the test never reads the 500 MB model file.
- `_git` is faked. When `git status --porcelain` shows only an untracked file under `profiles/` (which the profilers themselves write), the tree counts as clean. When a source file is modified (` M src/pas/cli.py`), it counts as dirty.
- `power_source` is faked to `"ac"` because the snapshot calls it (and it would run PowerShell). Only the `/proc` reads still happen for real; they are instant and don't affect `git_dirty`.
- Catches every measurement being marked "dirty" just because a previous measurement updated the profile file.

### Lines 234–239: A step without TPOT still prints

```python
def test_capacity_line_prints_without_tpot():
    from pas.profiling.capacity import _line

    step = {"ok": 2, "errors": 0, "req_per_s": 1.0, "output_tok_per_s": 1.0, "generator_lagging": False,
            "ttft_s": {"p50": 0.1, "p95": 0.2}, "tpot_s": {"n": 0}}
    assert "nan" in _line("x", step)
```

- Builds a minimal successful step whose TPOT summary is empty (`{"n": 0}`), which is what `summarize` returns when every request produced a single token (no gaps between tokens, so no TPOT).
- `_line` must format it without crashing and show `nan` for the missing TPOT. Before this fix it read `step['tpot_s']['p50']` directly and raised `KeyError`; a writer found that while documenting the code.

### Lines 242–252: Open-loop steps reach their minimum request count

```python
def test_poisson_arrivals_reach_min_count_within_max():
    # The bug this guards against: sizing a step by duration gave 23 arrivals when 30 were wanted.
    for rate in (0.1, 0.5, 2.0):
        a = poisson_arrivals(rate, seed=0, min_s=20, max_s=10_000, min_count=30)
        assert len(a) == 30 or (len(a) > 30 and a[-1] < 20)   # exactly 30, unless 20 s holds more
    capped = poisson_arrivals(0.05, seed=0, min_s=1, max_s=50, min_count=30)
    assert len(capped) < 30 and all(x < 50 for x in capped)      # never past max_s, even if short of min_count
    # Common random numbers: the same seed at double the rate is the same schedule, twice as fast.
    slow = poisson_arrivals(1.0, seed=7, min_s=0, max_s=1e9, min_count=20)
    fast = poisson_arrivals(2.0, seed=7, min_s=0, max_s=1e9, min_count=20)
    assert fast == pytest.approx([x / 2 for x in slow])
```

- Guards the bug found in the Stage 3 run: sizing an open-loop step by duration gave every step exactly 23 arrivals when 30 were wanted.
- For three rates, with a huge `max_s`, the schedule must stop at exactly 30 arrivals, unless `min_s` (20 s) already holds more than 30, as at 2 requests/s, where 20 s holds about 40.
- With a cap of 50 s at 0.05 requests/s (about 2.5 expected arrivals), the schedule stays short of 30 and never goes past 50 s: the cap always wins.
- Common random numbers: the same seed at twice the rate must give exactly the same schedule at half the times. That is what makes steps at different rates comparable.

### Lines 255–263: The profile records when its data was measured

```python
def test_profile_records_when_data_was_measured(tmp_path, monkeypatch):
    from pas.profiling import store

    monkeypatch.setattr(store, "REPO_ROOT", tmp_path)
    src = tmp_path / "results" / "run"
    src.mkdir(parents=True)
    (src / "environment.json").write_text(json.dumps({"time_utc": "2026-10-05T12:00:00+00:00"}))
    store.update_profile(load_config(), ["capacity"], {}, src)
    assert store.load_profile(load_config())["capacity"]["measured_at"] == "2026-10-05T12:00:00+00:00"
```

- Writes a fake results folder whose `environment.json` says the measurement started at `2026-10-05T12:00:00+00:00`, then updates a profile section from it.
- The section's `measured_at` must be that time, not "now". This guards against provenance that lies when a profile is rebuilt from old results.

### Design notes

- **No cluster, no server.** Every test replaces the outside world with a small fake (`monkeypatch`, `tmp_path`, fake tokenizer, fake log, fake request), so the suite runs in seconds and can't be flaky because of the machine.
- **Tests guard measurement correctness.** Most of these would not crash if broken; they would produce plausible wrong numbers (wrong percentile, wrong throughput, overwritten results, a missing phase). That is exactly the kind of bug a test must catch.
- **Real formats in fakes.** The log test uses real llama-server lines and the real marker list, so a mismatch between backend and server shows up here.
- **Limit.** `test_git_dirty_ignores_profiles` still reads `/proc/cpuinfo` and `/proc/meminfo`, so it needs Linux; everything else that touches the machine (git, Docker, PowerShell, the model file) is faked.
