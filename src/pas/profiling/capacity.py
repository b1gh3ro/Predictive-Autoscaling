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


def _line(label: str, step: dict) -> str:
    if not step.get("ok"):
        return f"  {label:22s} all {step.get('requests', 0)} requests failed"
    return (f"  {label:22s} n={step['ok']:3d} {step['req_per_s']:6.2f} req/s {step['output_tok_per_s']:7.1f} tok/s | "
            f"TTFT p50 {step['ttft_s']['p50'] * 1000:6.0f} p95 {step['ttft_s']['p95'] * 1000:6.0f} ms | "
            f"TPOT p50 {step['tpot_s'].get('p50', NAN) * 1000:5.1f} p95 {step['tpot_s'].get('p95', NAN) * 1000:5.1f} ms"
            + (f" | {step['errors']} errors" if step["errors"] else "")
            + (" | LOAD GENERATOR LAGGING: rate not actually delivered" if step["generator_lagging"] else ""))


SESSION_TOLERANCE = 0.10   # a session more than 10% off the profile's reference throughput gets a warning


def session_check(cfg: Config, url: str) -> dict:
    """Is the machine performing today like it did when the profile was measured?

    This laptop varies ~30% between sessions but only 2-5% within one
    (NOTES.md, Stage 3), so every experiment starts by re-measuring the
    profile's reference point (first request shape, one request at a time) and
    records the ratio. Comparing experiments from sessions whose ratios differ
    is comparing machines, not policies.
    """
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
        results[f"in{i}_out{o}"] = {
            "input_tokens": i, "output_tokens": o,
            "max_req_per_s": round(best, 3),
            "max_output_tok_per_s": max(s.get("output_tok_per_s", 0) for s in closed),
            "closed_loop": closed, "open_loop": opened,
        }
    judge_capacity(cfg, results)
    ref_end = reference("end")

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
