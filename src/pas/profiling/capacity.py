"""Per-replica capacity: how much load can ONE replica take, and where does latency break?

For each request shape ("mix" = input tokens, output tokens):
  1. Closed loop at each concurrency (1, 2, 4, ...): throughput and latency
     when N requests are always in flight. Gives the throughput curve and the
     best request rate the replica can sustain.
  2. Open loop (Poisson arrivals) at fractions of that best rate: p95 TTFT and
     p95 TPOT as arrival rate grows. The highest rate that meets the SLO is the
     replica's usable capacity, the number an autoscaler divides demand by.

A reference point (first mix, concurrency 1) is measured at the very start
and at the very end. If they differ by more than profiling.session_tolerance,
the machine drifted during the sweep (heat, background load) and the numbers
in between are suspect. Later experiments re-measure the same point to compare
their session with this one (profiling/session.py).

Everything is recorded per request in requests.jsonl; steps.jsonl and the
profile file hold the summaries.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Coroutine

from pas.backends import get_backend
from pas.config import Config, server_url
from pas.deploy.ops import prepare_replicas, require_healthy
from pas.loadgen import closed_loop, compact_step, open_loop, poisson_arrivals, same_shape, step_line, step_summary
from pas.profiling.store import update_profile
from pas.prompts import PromptFactory
from pas.results import RunDir, require_ac_power
from pas.slo import SloModel
from pas.util import PasError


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


def _meets_slo(slo: SloModel, input_tokens: int, entry: dict) -> bool:
    """A step (compact entry) meets the SLO if p95 TTFT and p95 TPOT are within the limits and nothing failed.

    TPOT is undefined for 1-token outputs (no gaps between tokens; stored as NaN); then only TTFT is checked.
    """
    if "ttft_p95_s" not in entry or entry["errors"]:
        return False
    tpot = entry["tpot_p95_s"]
    return (entry["ttft_p95_s"] <= slo.ttft_limit_s(input_tokens)
            and (math.isnan(tpot) or tpot <= slo.tpot_limit_s))


def judge_capacity(cfg: Config, mixes: dict) -> dict:
    """(Re)compute `meets_slo` and `max_rate_meeting_slo` for every shape under the configured SLO.

    The profile keeps the raw percentiles, so the verdicts can be recomputed
    from stored numbers under a new SLO without re-measuring. Usable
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


def profile_capacity(cfg: Config, target: str) -> RunDir:
    """`pas profile capacity`: closed- and open-loop sweeps on one replica."""
    power = require_ac_power(cfg)
    cp = cfg.profiling.capacity
    if 1 not in cp.concurrency:   # checked before measuring anything, not minutes into the sweep
        raise PasError("profiling.capacity.concurrency must include 1 (it is the idle reference for the SLO)")
    backend = get_backend(cfg)
    url = server_url(cfg, target)
    if target == "cluster":
        # Exactly one replica: the Service then has a single backend. The profile itself is
        # measured on the client side, but the idle check (no leftover requests) reads
        # Prometheus, so it also waits until the replica is being scraped.
        prepare_replicas(cfg, 1, scraped=False)
    require_healthy(cfg, url, "for --target local run: uv run pas serve")
    min_n = cp.min_requests_per_step

    out = RunDir(cfg, "capacity", power=power)
    print(f"capacity profile on {target} ({url}), power={power}, results -> {out.path}")
    factory = PromptFactory(url, backend, cfg.experiment.seed)
    print("preparing prompts of exact token lengths ...")
    prompts = {(i, o): factory.make_many(i, cp.prompts_per_mix) for i, o in cp.mixes}

    def run_step(mode: str, mix: tuple[int, int], load: Coroutine, **tags) -> dict:
        """Run one load step (`load` = a closed_loop/open_loop coroutine), log it, rest, return its summary."""
        records = asyncio.run(load)
        tags = {"mode": mode, "input_tokens": mix[0], "output_tokens": mix[1], **tags}
        for r in records:
            out.append_jsonl("requests.jsonl", {**tags, **r})
        step = {**tags, **step_summary(records, cfg.experiment.max_generator_lag_s)}
        out.append_jsonl("steps.jsonl", step)
        time.sleep(cp.settle_s)
        return step

    def reference(label: str) -> dict:
        mix = tuple(cp.mixes[0])
        step = run_step("reference", mix, closed_loop(url, backend, prompts[mix], mix[1], 1, *limits, timeout_s=timeout), when=label)
        print(step_line(f"reference ({label})", step))
        return step

    limits = (cp.min_step_s, cp.max_step_s, cp.min_requests_per_step)   # closed-loop step length rules
    timeout = cfg.experiment.request_timeout_s
    ref_start = reference("start")
    results = {}
    for i, o in cp.mixes:
        mix = (i, o)
        print(f"\nmix: {i} input tokens, {o} output tokens")
        closed = []
        for c in cp.concurrency:
            step = run_step("closed", mix, closed_loop(url, backend, prompts[mix], o, c, *limits, timeout_s=timeout), concurrency=c)
            print(step_line(f"closed, concurrency {c}", step))
            closed.append({"concurrency": c, **compact_step(step, min_n)})
        best = max((s.get("req_per_s", 0) for s in closed), default=0)
        if best <= 0:
            raise PasError(f"mix {mix}: no request succeeded in the closed-loop sweep")
        slo = mix_slo(cfg, {"input_tokens": i, "closed_loop": closed})
        opened = []
        for f in cp.rate_fractions:
            rate = best * f
            # At least min_requests_per_step arrivals and min_step_s seconds, at most max_step_s.
            arrivals = poisson_arrivals(rate, cfg.experiment.seed, min_s=cp.min_step_s, max_s=cp.max_step_s,
                                        min_count=cp.min_requests_per_step)
            step = run_step("open", mix, open_loop(url, backend, same_shape(arrivals, prompts[mix], o), timeout_s=timeout),
                            rate_per_s=rate, fraction_of_best=f)
            entry = {"rate_per_s": round(rate, 3), "fraction_of_best": f, **compact_step(step, min_n)}
            ok = _meets_slo(slo, i, entry)
            print(step_line(f"open, {rate:.2f} req/s ({f:.0%})", step) + ("" if ok else "  <- misses SLO"))
            opened.append(entry)
        results[f"in{i}_out{o}"] = {
            "input_tokens": i, "output_tokens": o,
            "max_req_per_s": round(best, 3),
            "max_output_tok_per_s": max(s.get("output_tok_per_s", 0) for s in closed),
            "closed_loop": closed, "open_loop": opened,
        }
    judge_capacity(cfg, results)
    ref_end = reference("end")

    drift, tol = None, cfg.profiling.session_tolerance
    if ref_start["ok"] and ref_end["ok"]:
        drift = ref_end["output_tok_per_s"] / ref_start["output_tok_per_s"] - 1
        print(f"\ndrift check: reference throughput changed by {drift:+.1%} between start and end"
              + (f"  <- more than {tol:.0%}: treat results with care" if abs(drift) > tol else ""))
    summary = {"target": target, "slo": cfg.slo.model_dump(), "mixes": results,
               # The reference point, kept so later sessions can check the machine against it (profiling/session.py).
               "reference": {"input_tokens": cp.mixes[0][0], "output_tokens": cp.mixes[0][1],
                             "start": compact_step(ref_start, min_n),
                             "end": compact_step(ref_end, min_n)},
               "reference_drift": None if drift is None else round(drift, 4)}
    out.write_json("summary.json", summary)
    path = update_profile(cfg, ["capacity"], summary, out.path)
    print(f"profile updated: {path}")
    return out
