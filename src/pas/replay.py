"""Replay a trace window against a fixed number of replicas (Stage 4).

What one replay does:
  1. Deploy the config and scale to `autoscaler.params.replicas` (the
     "static" policy: no autoscaling yet; autoscalers arrive in Stage 5).
  2. Wait until every replica is Ready and scraped by Prometheus.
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

import httpx
from pydantic import BaseModel, ConfigDict, Field

from pas.backends import get_backend
from pas.config import Config, server_url
from pas.deploy.cluster import apply_model_server, cluster_exists, wait_for_scrape_targets, wait_idle, wait_settled
from pas.loadgen import Planned, open_loop, step_summary
from pas.profiling.capacity import session_check
from pas.prompts import PromptFactory
from pas.results import RunDir, require_ac_power
from pas.slo import SloModel
from pas.stats import fmt_summary, summarize
from pas.trace import describe, load_trace
from pas.util import PasError


class StaticParams(BaseModel):
    """`autoscaler.params` for policy `static`: a fixed replica count."""

    model_config = ConfigDict(extra="forbid")
    replicas: int = Field(ge=1)


def replicas_for(cfg: Config) -> int:
    if cfg.autoscaler.policy != "static":
        raise PasError(f"autoscaler.policy={cfg.autoscaler.policy!r}: Stage 4 replays only with a fixed "
                       "replica count (policy static); autoscalers come in Stage 5")
    return StaticParams.model_validate(cfg.autoscaler.params).replicas


def replay_summary(records: list[dict], replicas: int) -> dict:
    """Everything one replay produced, in one dict: load, latency, SLO attainment, placement, cost."""
    base = step_summary(records)
    n = len(records)
    # The replay's span, from the first send until the LAST request ended, successful or not
    # (step_summary's wall_s stops at the last successful one, which suits throughput, not cost).
    ends = [r["sent_mono"] + r["e2e_s"] for r in records if r.get("e2e_s") is not None]
    makespan = (max(ends) - min(r["sent_mono"] for r in records)) if ends else 0.0
    served = Counter(r.get("served_by") or "unknown" for r in records if r["ok"])
    summary = {
        **base,
        "replicas": replicas,
        # SLO attainment over ALL requests (a failed request counts as a violation).
        "slo_attainment": sum(r["slo_ok"] for r in records) / n if n else 0.0,
        "ttft_attainment": sum(r["ttft_ok"] for r in records) / n if n else 0.0,
        "tpot_attainment": sum(r["tpot_ok"] for r in records) / n if n else 0.0,
        "requests_per_pod": dict(sorted(served.items())),
        "timeouts": sum("Timeout" in (r.get("error") or "") for r in records),
        # TTFT percentiles above cover successful requests only, so they look best exactly when
        # overload is worst. Here a failed request counts with the time it was given up at: a
        # lower bound on its TTFT (it would have been at least that slow).
        "ttft_incl_failures_s": summarize(r["ttft_s"] if r["ok"] else r.get("e2e_s") for r in records),
    }
    if makespan > 0:
        summary["makespan_s"] = makespan
        # Static policy: N replicas are held for the whole replay. (Deploying and settling
        # before the clock starts are not counted; they are the same for every replica count.)
        summary["replica_seconds"] = replicas * makespan
        summary["goodput_req_per_s"] = sum(r["slo_ok"] for r in records) / makespan   # requests meeting the SLO
    return summary


def replay(cfg: Config, target: str, check: bool = False) -> RunDir:
    """`pas replay`: one trace window against a fixed replica count.

    check=True first re-measures the profile's reference point
    (profiling.capacity.session_check) and saves it with the results, so each
    replay records how the machine was performing at that moment. The laptop
    varies ~30% between sessions (NOTES.md, Stage 3). With idle replicas, the
    one-request-at-a-time check behaves like the single replica the profile used.
    """
    power = require_ac_power(cfg)
    backend = get_backend(cfg)
    url = server_url(cfg, target)
    trace = load_trace(cfg)
    if not trace:
        raise PasError("the configured trace window holds no requests; check trace.window_start_s")
    slo = SloModel.from_profile(cfg)
    # Each replica must fit max_concurrency requests of the largest allowed size at once;
    # otherwise long requests fail or stall because of the KV-cache size, not the load.
    need = backend.max_concurrency * (cfg.trace.max_input_tokens + cfg.trace.max_output_tokens)
    if backend.kv_capacity_tokens < need:
        raise PasError(f"KV cache too small: {backend.kv_capacity_tokens} token positions per replica, but "
                       f"{backend.max_concurrency} requests x ({cfg.trace.max_input_tokens} + "
                       f"{cfg.trace.max_output_tokens}) tokens may run at once ({need})")
    if target == "cluster":
        if not cluster_exists(cfg):
            raise PasError("no cluster; run: uv run pas cluster up")
        replicas = replicas_for(cfg)
        apply_model_server(cfg)
        wait_settled(cfg, replicas)
        if not wait_for_scrape_targets(cfg):
            raise PasError("Prometheus is not scraping every replica; the replay would go unrecorded")
        if not wait_idle(cfg):
            raise PasError("replicas are still busy with earlier requests after 15 minutes")
    else:
        replicas = 1
        try:
            httpx.get(url + backend.container_spec().health_path, timeout=5).raise_for_status()
        except httpx.HTTPError as e:
            raise PasError(f"no healthy model server at {url} ({e}); run: uv run pas serve") from e

    session = session_check(cfg, url) if check else None
    out = RunDir(cfg, "replay")
    window = describe(cfg, trace)
    out.write_json("trace_window.json", window)
    out.write_json("slo.json", slo.describe())
    if session:
        out.write_json("session_check.json", session)
    print(f"replay: {window['requests']} requests over {window['replay_duration_s']:g} s "
          f"({window['mean_rate_per_s']:.2f} req/s, peak {window['peak_rate_per_s_10s']:.1f} req/s), "
          f"{replicas} replica(s) on {target}, power={power}\nresults -> {out.path}")

    print("preparing prompts of exact token lengths ...")
    factory = PromptFactory(url, backend, cfg.experiment.seed)
    plan = [Planned(r.t, factory.make(r.input_tokens), r.output_tokens,
                    tags={"trace_t": r.trace_t, "trace_model": r.model, "log_type": r.log_type, "copy": r.copy,
                          "input_tokens": r.input_tokens, "output_tokens": r.output_tokens})
            for r in trace]

    print("replaying ...")
    def judge_and_save(r: dict) -> None:
        # Called as each request ends: a crash mid-replay keeps everything measured so far.
        r.update(slo.judge(r["input_tokens"], r["ttft_s"], r["tpot_s"], completed=r["ok"]))
        out.append_jsonl("requests.jsonl", r)

    records = asyncio.run(open_loop(url, backend, plan, on_record=judge_and_save, replicas=replicas))

    summary = replay_summary(records, replicas)
    out.write_json("summary.json", summary)
    print(f"\n  requests        {summary['ok']}/{summary['requests']} ok"
          + (f", {summary['errors']} errors" if summary.get("errors") else ""))
    print(f"  SLO attainment  {summary['slo_attainment']:.1%}  (TTFT {summary['ttft_attainment']:.1%}, "
          f"TPOT {summary['tpot_attainment']:.1%})")
    if session:
        print(f"  machine         {session['ratio']:.0%} of the profile's reference throughput")
    if summary.get("ok"):
        print(f"  TTFT            {fmt_summary(summary['ttft_s'], 1000, 'ms')}   p99 {summary['ttft_s']['p99'] * 1000:.0f}ms"
              "  (successful requests)")
        print(f"  TTFT, all       {fmt_summary(summary['ttft_incl_failures_s'], 1000, 'ms')}  "
              f"(failures counted at give-up time; {summary['timeouts']} timeouts)")
        print(f"  TPOT            {fmt_summary(summary['tpot_s'], 1000, 'ms')}")
        print(f"  cost            {summary['replica_seconds']:.0f} replica-seconds; "
              f"goodput {summary['goodput_req_per_s']:.2f} req/s")
    print(f"  per pod         {summary['requests_per_pod']}")
    if summary.get("generator_lagging"):
        print("  WARNING: the load generator fell behind the schedule; the trace was not replayed faithfully")
    return out
