"""Replay a trace window against a fixed number of replicas (Stage 4).

What one replay does:
  1. Deploy the config and scale to `autoscaler.params.static.replicas`
     (the "static" policy: no autoscaling yet; autoscalers arrive in Stage 5).
  2. Wait until every replica is Ready, scraped by Prometheus, and idle.
  3. Prepare one unique prompt per trace request, of exactly its recorded
     length (before the clock starts, so it doesn't disturb the replay).
  4. Send every request at its trace time (open loop), forcing its recorded
     output length.
  5. Judge each request against the SLO and record which pod served it.

Cost here is simple: N replicas held for the whole replay, so
replica-seconds = N x duration. With autoscaling (Stage 5) it becomes the
area under the "holding resources" curve.
"""

from __future__ import annotations

import asyncio
from collections import Counter

from pas.backends import get_backend
from pas.config import Config, server_url
from pas.deploy.ops import prepare_replicas, require_healthy
from pas.loadgen import Planned, open_loop, step_summary, ttft_or_giveup
from pas.plugins import params
from pas.profiling.session import session_check
from pas.prompts import PromptFactory
from pas.results import RunDir, require_ac_power
from pas.slo import SloModel
from pas.stats import fmt_summary, summarize
from pas.trace import describe, load_trace
from pas.util import PasError


def replicas_for(cfg: Config) -> int:
    """The replica count to replay with. Only the static policy exists so far (autoscalers: Stage 5)."""
    if cfg.autoscaler.policy != "static":
        raise PasError(f"autoscaler.policy={cfg.autoscaler.policy!r}: replays support only a fixed "
                       "replica count (policy static) so far")
    return params(cfg, "autoscaler").replicas


def check_kv_capacity(cfg: Config) -> None:
    """Each replica must fit max_concurrency requests of the largest allowed size at once;
    otherwise long requests fail or stall because of the KV-cache size, not the load."""
    backend = get_backend(cfg)
    need = backend.max_concurrency * (cfg.trace.max_input_tokens + cfg.trace.max_output_tokens)
    if backend.kv_capacity_tokens < need:
        raise PasError(f"KV cache too small: {backend.kv_capacity_tokens} token positions per replica, but "
                       f"{backend.max_concurrency} requests x ({cfg.trace.max_input_tokens} + "
                       f"{cfg.trace.max_output_tokens}) tokens may run at once ({need})")


def replay_summary(records: list[dict], replicas: int, max_lag_s: float) -> dict:
    """Everything one replay produced, in one dict: load, latency, SLO attainment, placement, cost."""
    n = len(records)
    # The replay's span, from the first send until the LAST request ended, successful or not
    # (step_summary's wall_s stops at the last successful one, which suits throughput, not cost).
    ends = [r["sent_mono"] + r["e2e_s"] for r in records if r.get("e2e_s") is not None]
    makespan = (max(ends) - min(r["sent_mono"] for r in records)) if ends else 0.0
    share = (lambda key: sum(r[key] for r in records) / n) if n else (lambda key: 0.0)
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
        # Static policy: N replicas are held for the whole replay. (Deploying and settling
        # before the clock starts are not counted; they are the same for every replica count.)
        "replica_seconds": replicas * makespan,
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
    print(f"  cost            {s['replica_seconds']:.0f} replica-seconds; goodput {s['goodput_req_per_s']:.2f} req/s")
    print(f"  per pod         {s['requests_per_pod']}")
    if s["generator_lagging"]:
        print("  WARNING: the load generator fell behind the schedule; the trace was not replayed faithfully")


def replay(cfg: Config, target: str, check: bool = False) -> RunDir:
    """`pas replay`: one trace window against a fixed replica count.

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
    if target == "cluster":
        replicas = replicas_for(cfg)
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
          f"{replicas} replica(s) on {target}, power={power}\nresults -> {out.path}")

    print("preparing prompts of exact token lengths ...")
    prompts = PromptFactory(url, backend, cfg.experiment.seed).make_each([r.input_tokens for r in trace])
    plan = [Planned(r.t, prompt, r.output_tokens,
                    tags={"trace_t": r.trace_t, "trace_model": r.model, "log_type": r.log_type, "copy": r.copy,
                          "input_tokens": r.input_tokens, "output_tokens": r.output_tokens})
            for r, prompt in zip(trace, prompts, strict=True)]

    print("replaying ...")

    def judge_and_save(r: dict) -> None:
        # Called as each request ends: a crash mid-replay keeps everything measured so far.
        r.update(slo.judge(r["input_tokens"], r["ttft_s"], r["tpot_s"], completed=r["ok"]))
        out.append_jsonl("requests.jsonl", r)

    records = asyncio.run(open_loop(url, backend, plan, timeout_s=cfg.experiment.request_timeout_s,
                                       on_record=judge_and_save, replicas=replicas))
    summary = replay_summary(records, replicas, cfg.experiment.max_generator_lag_s)
    out.write_json("summary.json", summary)
    _print_summary(summary, session)
    return out
