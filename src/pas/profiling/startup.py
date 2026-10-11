"""Cold-start breakdown: where does the time go between "add a replica" and "it serves a token"?

One run = scale the Deployment from 1 to 2 replicas, follow the new pod until
it has answered two requests, then scale back to 1. Repeated `runs` times,
because single startup measurements varied 3x on this laptop (NOTES.md).

Two sources are combined. Both use the machine's wall clock, so they can be compared:
  1. Kubernetes watch events (pod created, scheduled, init done, running,
     Ready), timestamped by us the moment each event arrives. Kubernetes' own
     timestamps have only 1 s resolution, too coarse for 2 s startups.
  2. The server's log lines, timestamped by the container runtime in
     nanoseconds. The backend says which lines end which phase
     (`startup_log_markers`).

The wall clock can JUMP. WSL re-syncs its clock with Windows now and then,
which once moved it back by ~0.8 s in the middle of a run and produced an
impossible 0.88 s startup (NOTES.md, Stage 3). So every timestamp we take is
paired with the monotonic clock, which never jumps. If (wall - monotonic)
changes during a run, the wall clock jumped: the run is marked invalid and
left out of the statistics.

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

PROBE_PROMPT_TOKENS = 16
MAX_CLOCK_JUMP_S = 0.02   # wall-vs-monotonic drift above this within a run = the wall clock jumped


def stamp() -> tuple[float, float]:
    """(wall-clock time, wall - monotonic offset). The offset only changes if the wall clock jumps."""
    wall = time.time()
    return wall, wall - time.monotonic()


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

    def drain(self) -> None:
        """Discard queued events (left over from before a run)."""
        while not self.events.empty():
            self.events.get_nowait()

    def close(self) -> None:
        self.proc.terminate()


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


def _conditions(pod: dict) -> dict[str, str]:
    return {c["type"]: c["status"] for c in pod["status"].get("conditions", [])}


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


async def _probe(url: str, cfg: Config, prompt: str) -> tuple[tuple[float, float], dict]:
    """Send one request; return (stamp() at sending, result dict)."""
    backend = get_backend(cfg)
    async with httpx.AsyncClient(timeout=httpx.Timeout(REQUEST_TIMEOUT_S, connect=5)) as client:
        sent = stamp()
        res = await stream_completion(client, url, backend, prompt, cfg.profiling.startup.probe_output_tokens)
    if not res.ok:
        raise PasError(f"probe request to new replica failed: {res.error}")
    return sent, res.to_dict()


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
    finally:
        watcher.close()
        scale(cfg, cfg.cluster.initial_replicas)

    all_runs = [json.loads(line) for line in (out.path / "runs.jsonl").read_text().splitlines()]
    runs = [r for r in all_runs if r["valid"]]
    if not runs:
        raise PasError("every run was invalid (wall clock jumped); see runs.jsonl")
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
