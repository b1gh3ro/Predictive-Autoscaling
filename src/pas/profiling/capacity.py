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

from __future__ import annotations

import asyncio
import time
from collections.abc import Coroutine

import httpx

from pas.backends import get_backend
from pas.config import Config, server_url
from pas.deploy.cluster import apply_model_server, cluster_exists, wait_settled
from pas.loadgen import closed_loop, open_loop, poisson_arrivals, step_summary
from pas.profiling.store import update_profile
from pas.prompts import PromptFactory
from pas.results import RunDir, require_ac_power
from pas.util import PasError

NAN = float("nan")      # shown for TPOT when a step has none (1-token outputs have no gaps between tokens)
PROMPTS_PER_MIX = 120   # distinct prompts prepared per mix (reused in a cycle if a step needs more)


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


def _meets_slo(cfg: Config, step: dict) -> bool:
    """p95 TTFT and p95 TPOT within the SLO, and no errors.

    TPOT is undefined for 1-token outputs (no gaps between tokens); then only TTFT is checked.
    """
    if step.get("ok", 0) == 0 or step["errors"]:
        return False
    tpot_p95 = step["tpot_s"].get("p95")
    return (step["ttft_s"]["p95"] * 1000 <= cfg.slo.ttft_ms
            and (tpot_p95 is None or tpot_p95 * 1000 <= cfg.slo.tpot_ms))


def _line(label: str, step: dict) -> str:
    if not step.get("ok"):
        return f"  {label:22s} all {step.get('requests', 0)} requests failed"
    return (f"  {label:22s} n={step['ok']:3d} {step['req_per_s']:6.2f} req/s {step['output_tok_per_s']:7.1f} tok/s | "
            f"TTFT p50 {step['ttft_s']['p50'] * 1000:6.0f} p95 {step['ttft_s']['p95'] * 1000:6.0f} ms | "
            f"TPOT p50 {step['tpot_s'].get('p50', NAN) * 1000:5.1f} p95 {step['tpot_s'].get('p95', NAN) * 1000:5.1f} ms"
            + (f" | {step['errors']} errors" if step["errors"] else "")
            + (" | LOAD GENERATOR LAGGING: rate not actually delivered" if step["generator_lagging"] else ""))


def profile_capacity(cfg: Config, target: str) -> RunDir:
    """`pas profile capacity`: closed- and open-loop sweeps on one replica."""
    power = require_ac_power(cfg)
    cp = cfg.profiling.capacity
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

    out = RunDir(cfg, "capacity")
    print(f"capacity profile on {target} ({url}), power={power}, results -> {out.path}")
    factory = PromptFactory(url, backend, cfg.experiment.seed)
    print("preparing prompts of exact token lengths ...")
    prompts = {(i, o): factory.make_many(i, PROMPTS_PER_MIX) for i, o in cp.mixes}

    def run_step(mode: str, mix: tuple[int, int], load: Coroutine, **tags) -> dict:
        """Run one load step (`load` = a closed_loop/open_loop coroutine), log it, rest, return its summary."""
        records = asyncio.run(load)
        for r in records:
            out.append_jsonl("requests.jsonl", {"mode": mode, "input_tokens": mix[0], "output_tokens": mix[1], **tags, **r})
        step = {"mode": mode, "input_tokens": mix[0], "output_tokens": mix[1], **tags, **step_summary(records)}
        out.append_jsonl("steps.jsonl", step)
        time.sleep(cp.settle_s)
        return step

    def reference(label: str) -> dict:
        mix = tuple(cp.mixes[0])
        step = run_step("reference", mix, closed_loop(url, backend, prompts[mix], mix[1], 1, *limits), when=label)
        print(_line(f"reference ({label})", step))
        return step

    limits = (cp.min_step_s, cp.max_step_s, cp.min_requests_per_step)   # closed-loop step length rules
    ref_start = reference("start")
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
        opened, max_ok_rate = [], 0.0
        for f in cp.rate_fractions:
            rate = best * f
            # At least min_requests_per_step arrivals and min_step_s seconds, at most max_step_s.
            arrivals = poisson_arrivals(rate, cfg.experiment.seed, min_s=cp.min_step_s, max_s=cp.max_step_s,
                                        min_count=cp.min_requests_per_step)
            step = run_step("open", mix, open_loop(url, backend, prompts[mix], o, arrivals),
                            rate_per_s=rate, fraction_of_best=f)
            ok = _meets_slo(cfg, step)
            print(_line(f"open, {rate:.2f} req/s ({f:.0%})", step) + ("" if ok else "  <- misses SLO"))
            opened.append({"rate_per_s": round(rate, 3), "fraction_of_best": f, "meets_slo": ok,
                           **_compact(step, cp.min_requests_per_step)})
            # Usable capacity = highest rate such that it and every lower rate met the SLO.
            if ok and all(s["meets_slo"] for s in opened):
                max_ok_rate = rate
        results[f"in{i}_out{o}"] = {
            "input_tokens": i, "output_tokens": o,
            "max_req_per_s": round(best, 3),
            "max_output_tok_per_s": max(s.get("output_tok_per_s", 0) for s in closed),
            "max_rate_meeting_slo": round(max_ok_rate, 3),
            "closed_loop": closed, "open_loop": opened,
        }
    ref_end = reference("end")

    drift = None
    if ref_start.get("ok") and ref_end.get("ok"):
        drift = ref_end["output_tok_per_s"] / ref_start["output_tok_per_s"] - 1
        print(f"\ndrift check: reference throughput changed by {drift:+.1%} between start and end"
              + ("  <- more than 10%: treat results with care" if abs(drift) > 0.10 else ""))
    summary = {"target": target, "slo": cfg.slo.model_dump(), "mixes": results,
               "reference_drift": None if drift is None else round(drift, 4)}
    out.write_json("summary.json", summary)
    path = update_profile(cfg, ["capacity"], summary, out.path)
    print(f"profile updated: {path}")
    return out
