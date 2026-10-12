"""Session check: is the machine performing today like it did when the profile was measured?

This laptop varies ~30% between sessions but only 2-5% within one (NOTES.md,
Stage 3), so experiments start by re-measuring the profile's reference point
(first request shape, one request at a time) and record the ratio. Comparing
experiments from sessions whose ratios differ is comparing machines, not
policies.
"""

from __future__ import annotations

import asyncio

from pas.backends import get_backend
from pas.config import Config
from pas.loadgen import closed_loop, compact_step, step_line, step_summary
from pas.profiling.store import load_profile
from pas.prompts import PromptFactory
from pas.util import PasError


def session_check(cfg: Config, url: str) -> dict:
    """Measure the profile's reference point now; return the ratio to the profile's throughput."""
    capacity = load_profile(cfg).get("capacity", {})
    ref = capacity.get("reference")
    if not ref:
        raise PasError("the profile has no capacity reference point; run: uv run pas profile capacity")
    cp = cfg.profiling.capacity
    tolerance = cfg.profiling.session_tolerance
    backend = get_backend(cfg)
    prompts = PromptFactory(url, backend, cfg.experiment.seed).make_many(ref["input_tokens"], cp.min_requests_per_step)
    print(f"session check: reference shape {ref['input_tokens']}/{ref['output_tokens']} tokens, one request at a time ...")
    step = step_summary(asyncio.run(closed_loop(url, backend, prompts, ref["output_tokens"], 1,
                                                cp.min_step_s, cp.max_step_s, cp.min_requests_per_step,
                                                timeout_s=cfg.experiment.request_timeout_s)),
                        cfg.experiment.max_generator_lag_s)
    if not step["ok"]:
        raise PasError("session check: every reference request failed")
    setup = capacity.get("setup", {})
    if setup.get("params") not in (None, cfg.backend.params):
        print(f"  note: the profile was measured with backend params {setup['params']}, now {cfg.backend.params}")
    profile_tps = (ref["start"]["output_tok_per_s"] + ref["end"]["output_tok_per_s"]) / 2
    ratio = step["output_tok_per_s"] / profile_tps
    ok = abs(ratio - 1) <= tolerance
    print(step_line("session reference", step))
    print(f"  {ratio:.0%} of the profile's reference throughput"
          + ("" if ok else f"  <- outside ±{tolerance:.0%}: this machine is not performing like when "
                           "the profile was measured"))
    return {"profile_output_tok_per_s": profile_tps, "now": compact_step(step, cp.min_requests_per_step),
            "ratio": ratio, "within_tolerance": ok}
