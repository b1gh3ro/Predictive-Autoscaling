"""Replay a trace window against the real cluster, under the configured autoscaling policy.

What one replay does:
  1. Deploy the config. Policy static: scale to `autoscaler.params.static.replicas`.
     Any other policy: start at `cluster.min_replicas` and switch the autoscaler on,
     either Kubernetes' own (keda, hpa_cpu: an HPA object) or ours (predictive,
     ewma_ucb: controller.py, a thread in this process).
  2. Wait until every replica is Ready, scraped by Prometheus, and idle.
  3. Prepare one unique prompt per trace request, of exactly its recorded
     length (before the clock starts, so it doesn't disturb the replay).
  4. Send every request at its trace time (open loop), forcing its recorded
     output length.
  5. Judge each request against the SLO and record which pod served it.

Cost: with a fixed count, N replicas are held for the whole replay, so
replica-seconds = N x duration. With an autoscaler it is the area under the
"pods that exist" curve (starting, serving and draining pods all hold their
CPUs), read from the cluster once per second during the replay and for the
policy's `tail_s` after it, while the autoscaler still holds extra replicas.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter

from pas.backends import get_backend
from pas.config import Config, server_url
from pas.controller import Controller, GatewayCounters
from pas.deploy.autoscalers import HPA_POLICIES
from pas.deploy.ops import (
    apply_autoscaler,
    prepare_replicas,
    remove_autoscalers,
    require_healthy,
    wait_autoscaler_active,
)
from pas.loadgen import Planned, open_loop, step_summary, ttft_or_giveup
from pas.plugins import params
from pas.policies import build_policy
from pas.profiling.reaction import Poller
from pas.profiling.session import session_check
from pas.prompts import PromptFactory
from pas.results import RunDir, require_ac_power
from pas.slo import SloModel
from pas.stats import fmt_summary, summarize
from pas.trace import describe, load_trace
from pas.util import PasError


def held_replica_seconds(snapshots: list[dict], start: float, end: float) -> float:
    """Area under the number of existing pods between two monotonic times, from once-a-second
    snapshots (profiling.reaction.Poller): each snapshot's count holds until the next one."""
    total = 0.0
    for a, b in zip(snapshots, [*snapshots[1:], {"mono": end}], strict=True):
        total += len(a["pods"]) * max(min(b["mono"], end) - max(a["mono"], start), 0.0)
    return total


def check_kv_capacity(cfg: Config) -> None:
    """Each replica must fit max_concurrency requests of the largest allowed size at once;
    otherwise long requests fail or stall because of the KV-cache size, not the load."""
    backend = get_backend(cfg)
    need = backend.max_concurrency * (cfg.trace.max_input_tokens + cfg.trace.max_output_tokens)
    if backend.kv_capacity_tokens < need:
        raise PasError(f"KV cache too small: {backend.kv_capacity_tokens} token positions per replica, but "
                       f"{backend.max_concurrency} requests x ({cfg.trace.max_input_tokens} + "
                       f"{cfg.trace.max_output_tokens}) tokens may run at once ({need})")


def replay_summary(records: list[dict], replicas: int | None, max_lag_s: float,
                   snapshots: list[dict] | None = None, tail_s: float = 0.0) -> dict:
    """Everything one replay produced, in one dict: load, latency, SLO attainment, placement, cost.

    `replicas`: the fixed count, or None for an autoscaled run, whose cost comes from `snapshots`
    and also covers the `tail_s` seconds after the last request ended: replicas an autoscaler
    still holds then (Kubernetes' HPA: for 300 s) are part of what the traffic cost.
    """
    n = len(records)
    # The replay's span, from the first send until the LAST request ended, successful or not
    # (step_summary's wall_s stops at the last successful one, which suits throughput, not cost).
    ends = [r["sent_mono"] + r["e2e_s"] for r in records if r.get("e2e_s") is not None]
    makespan = (max(ends) - min(r["sent_mono"] for r in records)) if ends else 0.0
    share = (lambda key: sum(r[key] for r in records) / n) if n else (lambda key: 0.0)
    if replicas is None:
        first = min(r["sent_mono"] for r in records)
        cost_window = makespan + tail_s
        replica_seconds = held_replica_seconds(snapshots, first, first + cost_window)
    else:
        cost_window = makespan
        replica_seconds = replicas * makespan
    return {
        **step_summary(records, max_lag_s),
        "replicas": replicas,
        # SLO attainment over ALL requests (a failed request counts as a violation).
        "slo_attainment": share("slo_ok"),
        "ttft_attainment": share("ttft_ok"),
        "tpot_attainment": share("tpot_ok"),
        "requests_per_pod": dict(sorted(Counter(r.get("served_by") or "unknown" for r in records if r["ok"]).items())),
        "timeouts": sum("Timeout" in (r.get("error") or "") for r in records),
        # The TTFT percentiles of step_summary cover successful requests only; this one counts
        # failures at their give-up time, so they can't vanish from the tail.
        "ttft_incl_failures_s": summarize(ttft_or_giveup(r) for r in records),
        "makespan_s": makespan,
        # Over the cost window: from the first send to the last request's end, plus the tail
        # of an autoscaled run. (Deploying and settling before the clock starts are not
        # counted; they are the same for every policy.)
        "replica_seconds": replica_seconds,
        "cost_window_s": cost_window,
        "mean_replicas": replica_seconds / cost_window if cost_window else 0.0,
        "goodput_req_per_s": share("slo_ok") * n / makespan if makespan else 0.0,   # requests meeting the SLO
    }


def _print_summary(s: dict, session: dict | None) -> None:
    print(f"\n  requests        {s['ok']}/{s['requests']} ok" + (f", {s['errors']} errors" if s["errors"] else ""))
    print(f"  SLO attainment  {s['slo_attainment']:.1%}  (TTFT {s['ttft_attainment']:.1%}, "
          f"TPOT {s['tpot_attainment']:.1%})")
    if session:
        print(f"  machine         {session['ratio']:.0%} of the profile's reference throughput")
    if s["ok"]:
        print(f"  TTFT            {fmt_summary(s['ttft_s'], 1000, 'ms')}   p99 {s['ttft_s']['p99'] * 1000:.0f}ms"
              "  (successful requests)")
        print(f"  TTFT, all       {fmt_summary(s['ttft_incl_failures_s'], 1000, 'ms')}  "
              f"(failures counted at give-up time; {s['timeouts']} timeouts)")
        print(f"  TPOT            {fmt_summary(s['tpot_s'], 1000, 'ms')}")
    print(f"  cost            {s['replica_seconds']:.0f} replica-seconds (mean {s['mean_replicas']:.2f} replicas); goodput {s['goodput_req_per_s']:.2f} req/s")
    print(f"  per pod         {s['requests_per_pod']}")
    if s["generator_lagging"]:
        print("  WARNING: the load generator fell behind the schedule; the trace was not replayed faithfully")


def replay(cfg: Config, target: str, check: bool = False) -> RunDir:
    """`pas replay`: one trace window against the cluster under the configured policy
    (or, with target local, against the single `pas serve` replica).

    check=True first re-measures the profile's reference point (session check)
    and saves it with the results, so each replay records how the machine was
    performing at that moment: the laptop varies ~30% between sessions
    (NOTES.md, Stage 3). With idle replicas, the one-request-at-a-time check
    behaves like the single replica the profile used.
    """
    power = require_ac_power(cfg)
    backend = get_backend(cfg)
    url = server_url(cfg, target)
    trace = load_trace(cfg)
    if not trace:
        raise PasError("the configured trace window holds no requests; check trace.window_start_s")
    slo = SloModel.from_profile(cfg)
    check_kv_capacity(cfg)
    policy = cfg.autoscaler.policy
    autoscaled = target == "cluster" and policy != "static"
    own_policy = None
    if autoscaled:
        replicas = None
        if policy not in HPA_POLICIES:
            if policy == "oracle":
                raise PasError("autoscaler.policy=oracle needs the future: it exists only in the simulator")
            own_policy = build_policy(cfg)   # now, so a missing forecaster stops the run before it starts
        remove_autoscalers(cfg)     # only one thing may set the replica count
        prepare_replicas(cfg, cfg.cluster.min_replicas)
    elif target == "cluster":
        replicas = params(cfg, "autoscaler").replicas
        prepare_replicas(cfg, replicas)
    else:
        replicas = 1
        require_healthy(cfg, url, "run: uv run pas serve")

    session = session_check(cfg, url) if check else None
    out = RunDir(cfg, "replay", power=power)
    window = describe(cfg, trace)
    out.write_json("trace_window.json", window)
    out.write_json("slo.json", slo.describe())
    if session:
        out.write_json("session_check.json", session)
    print(f"replay: {window['requests']} requests over {window['replay_duration_s']:g} s "
          f"({window['mean_rate_per_s']:.2f} req/s, peak {window['peak_rate_per_s_10s']:.1f} req/s), "
          f"{f'policy {policy}' if autoscaled else f'{replicas} replica(s)'} on {target}, power={power}\n"
          f"results -> {out.path}")

    print("preparing prompts of exact token lengths ...")
    prompts = PromptFactory(url, backend, cfg.experiment.seed).make_each([r.input_tokens for r in trace])
    plan = [Planned(r.t, prompt, r.output_tokens,
                    tags={"trace_t": r.trace_t, "trace_model": r.model, "log_type": r.log_type, "copy": r.copy,
                          "input_tokens": r.input_tokens, "output_tokens": r.output_tokens})
            for r, prompt in zip(trace, prompts, strict=True)]

    counters = GatewayCounters()

    def judge_and_save(r: dict) -> None:
        # Called as each request ends: a crash mid-replay keeps everything measured so far.
        counters.finished(r.get("completion_tokens") or 0)
        r.update(slo.judge(r["input_tokens"], r["ttft_s"], r["tpot_s"], completed=r["ok"]))
        out.append_jsonl("requests.jsonl", r)

    def send() -> list[dict]:
        return asyncio.run(open_loop(url, backend, plan, timeout_s=cfg.experiment.request_timeout_s,
                                     on_record=judge_and_save, on_send=lambda p: counters.arrived(p.tags["input_tokens"]),
                                     replicas=replicas, policy=policy))

    if not autoscaled:
        print("replaying ...")
        records, snapshots = send(), None
    else:
        # The cluster is read once a second for the whole run: the pods that exist are the cost.
        poller = Poller(cfg, on_snapshot=lambda snap: out.append_jsonl("timeline.jsonl", snap))
        poller.start()
        controller = None
        try:
            if policy in HPA_POLICIES:
                out.write_json("policy.json", apply_autoscaler(cfg))
                wait_autoscaler_active(cfg)
                time.sleep(cfg.cluster.scrape_interval_s * 2)   # let the HPA see the idle state first
            else:
                controller = Controller(cfg, own_policy, counters, lambda: poller.snapshots[-1]["pods"],
                                        on_decision=lambda d: out.append_jsonl("decisions.jsonl", d))
                controller.start()
            print(f"replaying under policy {policy} ...")
            records = send()
            tail_s = params(cfg, "autoscaler").tail_s
            print(f"requests done; recording the autoscaler for {tail_s:g} s more (what it still holds is cost) ...")
            time.sleep(tail_s)
        finally:
            try:
                if controller:
                    controller.stop()        # raises the error that ended its loop, if one did
            finally:                         # either way, leave no autoscaler and no thread behind
                remove_autoscalers(cfg)
                poller.stop()
        snapshots = poller.snapshots
    summary = replay_summary(records, replicas, cfg.experiment.max_generator_lag_s, snapshots,
                             params(cfg, "autoscaler").tail_s if autoscaled else 0.0)
    out.write_json("summary.json", summary)
    _print_summary(summary, session)
    return out
