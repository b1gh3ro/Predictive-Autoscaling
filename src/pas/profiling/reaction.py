"""Autoscaler reaction time: how long Kubernetes' own autoscalers take to add and remove replicas (Stage 5).

Why measure this on a laptop: replicas here barely add capacity (Stage 4),
but the control loop is the same Kubernetes code as on a GPU cluster. These
delays are what the simulator needs to model a reactive autoscaler; how fast
a GPU replica serves comes from elsewhere.

One run, for one policy (keda or hpa_cpu):
  1. Remove any autoscaler, get cluster.min_replicas ready and idle, apply the
     policy, and wait until its HPA is active.
  2. Hold a constant load: `concurrency` clients sending back to back (closed
     loop), so the number of requests in the system is a clean step 0 -> N.
  3. Stop the load (requests still running finish) and keep watching until
     the replicas that were added are gone again.
Meanwhile a background thread reads the HPA, the Deployment and the pods
every `poll_s` (one kubectl call, so one consistent snapshot) and logs each one.

Milestones (the first snapshot where each is true), and the delays between them:
  scale-up    load starts -> [keda only: Prometheus shows the load above the target]
              -> HPA wants more replicas -> new pod exists -> new pod Ready
  scale-down  load ends -> HPA wants fewer -> a pod is deleting (draining) -> back at min
A change seen in snapshot k happened between snapshots k-1 and k, so each time
is known to within poll_s plus one kubectl call (the call time is recorded).
Delays use the monotonic clock (the wall clock can jump; NOTES.md, Stage 3).
Only the comparison with Prometheus, whose timestamps are wall time, needs it.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
import time
from collections import Counter

from pas.backends import get_backend
from pas.config import Config, server_url
from pas.deploy.autoscalers import HPA_POLICIES, K8S_DEFAULT_TOLERANCE, hpa_name
from pas.deploy.manifests import APP
from pas.deploy.monitoring import replica_queries, requests_in_system_query
from pas.deploy.ops import (
    apply_autoscaler,
    is_ready,
    kubectl,
    measurement_session,
    prepare_replicas,
    remove_autoscalers,
    wait_autoscaler_active,
)
from pas.loadgen import closed_loop
from pas.plugins import params
from pas.profiling.store import update_profile
from pas.prom import Prometheus
from pas.prompts import PromptFactory
from pas.results import RunDir, require_ac_power
from pas.stats import fmt_summary, summarize
from pas.util import PasError, Stamp, now, run, wait_until

# After the load ends: the scale-down window, then up to one drain timeout, plus this
# much for HPA syncs, pod shutdown and polling, before the run is declared stuck.
BACK_TO_MIN_MARGIN_S = 180


# ---------------------------------------------------------------- reading the cluster

def quantity(q: str) -> float:
    """A Kubernetes quantity as a number: '2667m' (milli) -> 2.667, '3' -> 3.0."""
    return float(q[:-1]) / 1000 if q.endswith("m") else float(q)


def hpa_metric(status: dict) -> float | None:
    """The metric value the HPA last read: requests per pod (keda) or CPU % of the request (hpa_cpu)."""
    for m in status.get("currentMetrics") or []:
        if m["type"] == "External":
            return quantity(m["external"]["current"]["averageValue"])
        if m["type"] == "Resource":
            return float(m["resource"]["current"]["averageUtilization"])
    return None


def snapshot(items: list[dict], hpa: str) -> dict:
    """The parts of `kubectl get hpa,deployment,pods -o json` that matter here."""
    snap: dict = {"hpa_desired": None, "hpa_current": None, "hpa_metric": None, "spec_replicas": None, "pods": {}}
    for o in items:
        kind, meta = o["kind"], o["metadata"]
        if kind == "HorizontalPodAutoscaler" and meta["name"] == hpa:
            status = o.get("status", {})
            snap.update(hpa_desired=status.get("desiredReplicas"), hpa_current=status.get("currentReplicas"),
                        hpa_metric=hpa_metric(status))
        elif kind == "Deployment" and meta["name"] == APP:
            snap["spec_replicas"] = o["spec"]["replicas"]
        elif kind == "Pod" and meta.get("labels", {}).get("app") == APP:
            # ready excludes a deleting pod: it may still pass its probe, but it is on its way out.
            snap["pods"][meta["name"]] = {"ready": is_ready(o), "deleting": "deletionTimestamp" in meta}
    return snap


class Poller:
    """Takes a snapshot every `poll_s` in a background thread; keeps them all and calls `on_snapshot`."""

    def __init__(self, cfg: Config, on_snapshot=None):
        self.cfg = cfg
        self.on_snapshot = on_snapshot
        self.snapshots: list[dict] = []
        self.failed_calls = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        cmd = kubectl(self.cfg, "-n", self.cfg.cluster.namespace, "get", "hpa,deployment,pods", "-o", "json")
        poll_s = self.cfg.profiling.reaction.poll_s
        while not self._stop.is_set():
            before = now()
            try:
                items = json.loads(run(cmd, echo=False, capture=True).stdout)["items"]
            except (subprocess.CalledProcessError, ValueError):
                self.failed_calls += 1   # e.g. the API server briefly busy: try again next tick
                items = None
            after = now()
            if items is not None:
                snap = snapshot(items, hpa_name(self.cfg))
                # The state was read somewhere during the call: stamp it at the middle.
                snap.update(mono=(before.mono + after.mono) / 2, wall=(before.wall + after.wall) / 2,
                            call_s=after.mono - before.mono)
                self.snapshots.append(snap)
                if self.on_snapshot:
                    self.on_snapshot(snap)
            self._stop.wait(max(0.0, poll_s - (after.mono - before.mono)))

    def start(self) -> None:
        self._thread.start()
        if not wait_until(lambda: bool(self.snapshots), 30, interval_s=0.1):
            raise PasError("could not read the HPA, Deployment and pods with kubectl")

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()


# ---------------------------------------------------------------- analysis (pure functions, unit-tested)

def at_min(snap: dict, min_replicas: int) -> bool:
    """Back where the run started: exactly min_replicas pods, all ready, none draining."""
    pods = snap["pods"].values()
    return len(pods) == min_replicas and all(p["ready"] and not p["deleting"] for p in pods)


def first_above(points: list[tuple[float, float]], after: float, threshold: float) -> float | None:
    """Time of the first (time, value) point at or after `after` whose value exceeds `threshold`."""
    return next((t for t, v in points if t >= after and v > threshold), None)


def milestones(snaps: list[dict], load_start: float, load_end: float, min_replicas: int) -> dict:
    """Monotonic time of each milestone (None: it never happened), plus the peak desired count.

    "New" pods are the ones absent from the first snapshot, which is taken
    before the load starts. The scale-down decision is the first drop below
    the highest count wanted *so far*: an HPA that reads its metric late
    (CPU) may still be scaling up after the load has ended, so the overall
    peak can come after load_end. `last_up` is the last increase.
    """
    initial = set(snaps[0]["pods"]) if snaps else set()

    def first(pred, after: float) -> float | None:
        return next((s["mono"] for s in snaps if s["mono"] >= after and pred(s)), None)

    def new(s: dict) -> list[str]:
        return [n for n in s["pods"] if n not in initial]

    peak = max((s["hpa_desired"] or 0 for s in snaps), default=0)
    scaled = peak > min_replicas
    decision_down = last_up = None
    so_far = 0
    for s in snaps:
        want = s["hpa_desired"]
        if want is None:
            continue
        if want > so_far and so_far:
            last_up = s["mono"]
        if decision_down is None and s["mono"] >= load_end and want < so_far:
            decision_down = s["mono"]
        so_far = max(so_far, want)
    return {
        "peak_desired": peak,
        "decision_up": first(lambda s: (s["hpa_desired"] or 0) > min_replicas, load_start),
        "pod_created": first(lambda s: bool(new(s)), load_start),
        "pod_ready": first(lambda s: any(s["pods"][n]["ready"] for n in new(s)), load_start),
        "all_ready": first(lambda s: sum(p["ready"] for p in s["pods"].values()) >= peak, load_start)
        if scaled else None,
        "last_up": last_up,
        "decision_down": decision_down,
        "deletion": first(lambda s: any(p["deleting"] for p in s["pods"].values()), load_end),
        "back_to_min": first(lambda s: at_min(s, min_replicas), load_end) if scaled else None,
    }


def drain_times(snaps: list[dict]) -> dict[str, float]:
    """{pod: seconds from first seen deleting to first seen gone} for every pod that was removed."""
    deleting: dict[str, float] = {}
    gone: dict[str, float] = {}
    for s in snaps:
        for name, p in s["pods"].items():
            if p["deleting"]:
                deleting.setdefault(name, s["mono"])
        for name in deleting:
            if name not in s["pods"]:
                gone.setdefault(name, s["mono"])
    return {name: gone[name] - t for name, t in deleting.items() if name in gone}


def delays(m: dict, load_start: float, load_end: float, signal: float | None = None) -> dict[str, float | None]:
    """The delays between milestones (seconds; None if either end is missing).

    `signal`: when Prometheus first showed the load above the target (keda only,
    as a monotonic time), which splits the decision delay into metric pipeline
    and waiting for the HPA's next sync.
    """
    def d(a: float | None, b: float | None) -> float | None:
        return b - a if a is not None and b is not None else None

    return {
        "up_signal_s": d(load_start, signal),            # load -> visible in Prometheus (scrape interval)
        "up_sync_s": d(signal, m["decision_up"]),        # visible -> HPA acts (15 s sync period)
        "up_decision_s": d(load_start, m["decision_up"]),    # load -> HPA wants more replicas
        "up_actuation_s": d(m["decision_up"], m["pod_created"]),   # decision -> new pod exists
        "up_startup_s": d(m["pod_created"], m["pod_ready"]),       # new pod -> Ready
        "up_reaction_s": d(load_start, m["pod_ready"]),  # load -> the first extra replica can serve
        "up_full_s": d(load_start, m["all_ready"]),      # load -> all replicas the HPA wanted are ready
        "up_last_after_end_s": d(load_end, m["last_up"]),   # > 0: still scaling up after the load was gone
        "down_decision_s": d(load_end, m["decision_down"]),   # load gone -> HPA wants fewer (window + sync)
        "down_actuation_s": d(m["decision_down"], m["deletion"]),
        "down_total_s": d(load_end, m["back_to_min"]),   # load gone -> extra replicas gone (incl. draining)
    }


# ---------------------------------------------------------------- one run

def _signal_time(cfg: Config, start: Stamp, end_wall: float) -> tuple[float | None, list]:
    """keda: (monotonic time Prometheus first showed the load above the target, the series)."""
    prom = Prometheus(cfg)
    series = prom.query_range(requests_in_system_query(cfg), start.wall - 30, end_wall, step_s=1)
    points = series[0][1] if series else []
    if cfg.autoscaler.policy != "keda":
        return None, points
    # The HPA acts once total / (target x replicas) exceeds 1 by more than its tolerance.
    threshold = params(cfg, "autoscaler").target_per_replica * cfg.cluster.min_replicas * (1 + K8S_DEFAULT_TOLERANCE)
    t = first_above(points, start.wall, threshold)
    return (t - start.offset if t is not None else None), points   # wall -> monotonic


def _one_run(cfg: Config, out: RunDir, prompts: list[str], i: int) -> dict:
    """One load step against one policy; returns the run's milestones and delays."""
    rp = cfg.profiling.reaction
    policy = cfg.autoscaler.policy
    tag = f"run{i:02d}_{policy}"
    min_replicas = cfg.cluster.min_replicas
    remove_autoscalers(cfg)
    prepare_replicas(cfg, min_replicas)   # deployed from cfg, settled, scraped, idle
    out.write_json(f"{tag}_policy.json", apply_autoscaler(cfg))
    wait_autoscaler_active(cfg)
    prom = Prometheus(cfg)
    time.sleep(prom.settle_s)   # let Prometheus and the HPA see the idle state first

    poller = Poller(cfg, on_snapshot=lambda s: out.append_jsonl(f"{tag}_timeline.jsonl", s))
    poller.start()
    try:
        start = now()
        records = asyncio.run(closed_loop(
            server_url(cfg, "cluster"), get_backend(cfg), prompts, rp.output_tokens, rp.concurrency,
            min_s=rp.load_s, max_s=rp.load_s, min_requests=0, timeout_s=cfg.experiment.request_timeout_s))
        ends = [r["sent_mono"] + r["e2e_s"] for r in records if r.get("e2e_s") is not None]
        load_end = max(ends) if ends else now().mono
        print(f"    load done ({len(records)} requests); waiting for scale-down ...")
        p = params(cfg, "autoscaler")
        timeout = p.scale_down_window_s + params(cfg, "request_action").timeout_s + BACK_TO_MIN_MARGIN_S

        def settled() -> bool:   # a snapshot taken after the load: at min, and the HPA wants no more
            last = poller.snapshots[-1]
            return last["mono"] > load_end and at_min(last, min_replicas) and (last["hpa_desired"] or 0) <= min_replicas

        back = wait_until(settled, timeout, interval_s=rp.poll_s)
    finally:
        poller.stop()
    end = now()

    time.sleep(prom.settle_s)   # Prometheus holds data up to a scrape old
    signal, in_system = _signal_time(cfg, start, end.wall)
    holding = prom.query_range(replica_queries(cfg)["holding"], start.wall - 30, end.wall, step_s=1)
    out.write_json(f"{tag}_prom.json", {"requests_in_system": in_system,
                                        "holding": holding[0][1] if holding else []})
    remove_autoscalers(cfg)

    m = milestones(poller.snapshots, start.mono, load_end, min_replicas)
    offsets = [start.offset, end.offset, *(s["wall"] - s["mono"] for s in poller.snapshots)]
    return {
        "run": i, "policy": policy, "back_to_min": back,
        "load_start_wall": start.wall,
        "load_s": load_end - start.mono,
        "requests": len(records), "ok": sum(r["ok"] for r in records),
        "per_pod": dict(Counter(r.get("served_by") or "unknown" for r in records if r["ok"])),
        "milestones": {k: (v - start.mono if isinstance(v, float) else v) for k, v in m.items()},   # s after load start
        "delays_s": delays(m, start.mono, load_end, signal),
        "drain_s": drain_times(poller.snapshots),
        "snapshots": len(poller.snapshots), "failed_calls": poller.failed_calls,
        "call_s": summarize(s["call_s"] for s in poller.snapshots),   # timing resolution beyond poll_s
        "clock_drift_s": max(offsets) - min(offsets),   # wall-clock jumps (affect only the Prometheus split)
    }


# ---------------------------------------------------------------- the command

def _print_run(r: dict) -> None:
    d = r["delays_s"]

    def f(k: str) -> str:
        return "-" if d[k] is None else f"{d[k]:.1f}s"

    print(f"    up: decision {f('up_decision_s')} (signal {f('up_signal_s')}, sync {f('up_sync_s')}), "
          f"pod {f('up_actuation_s')}, startup {f('up_startup_s')} -> serving {f('up_reaction_s')}, "
          f"all {f('up_full_s')} (peak {r['milestones']['peak_desired']})")
    print(f"    down: decision {f('down_decision_s')}, delete {f('down_actuation_s')}, "
          f"back at min {f('down_total_s')}; drains {[round(x, 1) for x in r['drain_s'].values()]}"
          + ("" if r["back_to_min"] else "  WARNING: did not return to min_replicas"))


def profile_reaction(cfg: Config) -> RunDir:
    """`pas profile reaction`: `runs` load steps per policy, in ABBA order; summary per policy."""
    rp = cfg.profiling.reaction
    unknown = [p for p in rp.policies if p not in HPA_POLICIES]
    if unknown:
        raise PasError(f"profiling.reaction.policies: {unknown} are not Kubernetes autoscalers "
                       f"(available: {', '.join(HPA_POLICIES)})")
    power = require_ac_power(cfg)
    delay = cfg.cluster.emulated_startup_delay_s
    condition = f"emulated_{delay:g}s" if delay else "laptop_startup"
    out = RunDir(cfg, "reaction", power=power)
    print(f"reaction profile: {rp.runs} runs x {rp.policies}, {rp.concurrency} requests for {rp.load_s:g}s, "
          f"condition={condition}, power={power}\nresults -> {out.path}")
    prompts = PromptFactory(server_url(cfg, "cluster"), get_backend(cfg), cfg.experiment.seed).make_many(
        rp.input_tokens, rp.concurrency)
    # ABBA: alternate the order each round, so slow drift of the machine hits both policies alike.
    order = [p for i in range(rp.runs) for p in (rp.policies if i % 2 == 0 else rp.policies[::-1])]
    runs = []
    with measurement_session():   # removes the autoscaler and restores the base config, even after a crash
        for i, policy in enumerate(order):
            pcfg = cfg.model_copy(update={"autoscaler": cfg.autoscaler.model_copy(update={"policy": policy})})
            print(f"  run {i + 1}/{len(order)}: {policy}")
            r = _one_run(pcfg, out, prompts, i)
            out.append_jsonl("runs.jsonl", r)
            _print_run(r)
            runs.append(r)

    summary = {}
    for policy in rp.policies:
        mine = [r for r in runs if r["policy"] == policy]
        summary[policy] = {
            "runs": len(mine),
            "peak_desired": sorted(r["milestones"]["peak_desired"] for r in mine),
            "delays_s": {k: summarize(r["delays_s"][k] for r in mine) for k in mine[0]["delays_s"]},
            "drain_s": summarize(x for r in mine for x in r["drain_s"].values()),
        }
    out.write_json("summary.json", summary)
    for policy, s in summary.items():
        print(f"\n{policy}: median and spread over {s['runs']} runs (peak desired {s['peak_desired']})")
        for k, v in s["delays_s"].items():
            print(f"  {k:18s} {fmt_summary(v)}")
        print(f"  {'drain':18s} {fmt_summary(s['drain_s'])}")
        path = update_profile(cfg, ["reaction", condition, policy], s, out.path)
    print(f"\nprofile updated: {path}")
    return out
