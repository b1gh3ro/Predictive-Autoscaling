"""SLOs (service-level objectives): when is a request "too slow"?

Two modes (configs/base.yaml, `slo.mode`):

  fixed   TTFT <= slo.ttft_ms and TPOT <= slo.tpot_ms for every request.
  scaled  TTFT <= slo.ttft_scale x (TTFT of the same prompt length on an idle
          replica), and TPOT <= slo.tpot_ms. Chosen for this project
          (NOTES.md, 2026-10-09): on the laptop CPU a 1024-token prompt takes
          ~4.7 s to process even with no other load, so a fixed 2 s target
          would call every long request a violation regardless of the
          autoscaler. A target relative to the unloaded latency measures what
          an autoscaler can actually influence: queueing and interference.
          Serving papers use the same idea ("SLO scale", e.g. DistServe).

The unloaded TTFT comes from the capacity profile: one point per request
shape (prompt length -> median TTFT at concurrency 1), fitted with a straight
line, idle_ttft(n) = a + b * n. On CPU, prefill time is close to linear in
prompt length, so a line fits well (checked in the tests against the profile).
"""

from __future__ import annotations

from pas.config import Config
from pas.util import PasError


def fit_line(points: list[tuple[float, float]]) -> tuple[float, float]:
    """Least-squares straight line y = a + b*x through the points. One point gives a flat line."""
    if not points:
        raise ValueError("no points to fit")
    if len(points) == 1:
        return points[0][1], 0.0
    n = len(points)
    mx = sum(x for x, _ in points) / n
    my = sum(y for _, y in points) / n
    sxx = sum((x - mx) ** 2 for x, _ in points)
    if sxx == 0:
        return my, 0.0
    b = sum((x - mx) * (y - my) for x, y in points) / sxx
    return my - b * mx, b


class SloModel:
    """Per-request latency limits, built from the config (and, in scaled mode, measured idle latencies).

    It keeps only numbers, not the config, so the exact SLO a run was judged
    against can be saved with its results (describe) and rebuilt from them
    later (from_description), even after the config or the profile changed.
    """

    def __init__(self, cfg: Config, idle_ttft_points: list[tuple[float, float]] | None = None):
        self.mode = cfg.slo.mode
        self.tpot_limit_s = cfg.slo.tpot_ms / 1000
        self.ttft_scale = cfg.slo.ttft_scale
        self.fixed_ttft_s = cfg.slo.ttft_ms / 1000
        if self.mode == "scaled":
            if not idle_ttft_points:
                raise PasError("slo.mode=scaled needs idle TTFT measurements; run: uv run pas profile capacity")
            self.idle_a, self.idle_b = fit_line(idle_ttft_points)

    @classmethod
    def from_profile(cls, cfg: Config) -> SloModel:
        """Build from the capacity profile: (prompt tokens, median TTFT at concurrency 1) per shape."""
        from pas.profiling.store import load_profile

        if cfg.slo.mode != "scaled":
            return cls(cfg)
        mixes = load_profile(cfg).get("capacity", {}).get("mixes", {})
        points = [(m["input_tokens"], c["ttft_p50_s"]) for m in mixes.values()
                  for c in m["closed_loop"] if c["concurrency"] == 1 and "ttft_p50_s" in c]
        return cls(cfg, points)

    @classmethod
    def from_description(cls, d: dict) -> SloModel:
        """Rebuild the SLO saved with a run (the output of describe)."""
        slo = cls.__new__(cls)
        slo.mode, slo.tpot_limit_s = d["mode"], d["tpot_limit_s"]
        if slo.mode == "scaled":
            slo.ttft_scale = d["ttft_scale"]
            slo.idle_a, slo.idle_b = d["idle_ttft_s"]["intercept"], d["idle_ttft_s"]["per_input_token"]
        else:
            slo.fixed_ttft_s = d["ttft_limit_s"]
        return slo

    def idle_ttft_s(self, input_tokens: int) -> float:
        """Expected TTFT of a prompt of this length on an idle replica (scaled mode only).

        The line is fitted to the profiled prompt lengths (128-1024 tokens); for
        longer prompts (up to the 2048 clamp) it is an extrapolation.
        """
        if self.mode != "scaled":
            raise PasError("idle TTFT is only modelled in slo.mode=scaled")
        return self.idle_a + self.idle_b * input_tokens

    def ttft_limit_s(self, input_tokens: int) -> float:
        if self.mode == "scaled":
            return self.ttft_scale * self.idle_ttft_s(input_tokens)
        return self.fixed_ttft_s

    def judge(self, input_tokens: int, ttft_s: float | None, tpot_s: float | None,
              completed: bool = True, ttft_scale: float = 1.0) -> dict[str, bool]:
        """Did one request meet its targets?

        A request that did not complete violates both, even if its first token
        arrived (it may have broken mid-stream, e.g. when its replica was
        removed). A missing TPOT on a completed request (1-token output: no
        gaps between tokens) is not judged. `ttft_scale` multiplies the TTFT
        limit (pas analyze uses it to correct for the machine's speed).
        """
        if not completed or ttft_s is None:
            return {"ttft_ok": False, "tpot_ok": False, "slo_ok": False}
        ttft_ok = ttft_s <= self.ttft_limit_s(input_tokens) * ttft_scale
        tpot_ok = tpot_s is None or tpot_s <= self.tpot_limit_s
        return {"ttft_ok": ttft_ok, "tpot_ok": tpot_ok, "slo_ok": ttft_ok and tpot_ok}

    def describe(self) -> dict:
        """The SLO in effect, for saving next to results (from_description reads it back)."""
        if self.mode == "scaled":
            return {"mode": "scaled", "ttft_scale": self.ttft_scale,
                    "idle_ttft_s": {"intercept": self.idle_a, "per_input_token": self.idle_b},
                    "tpot_limit_s": self.tpot_limit_s}
        return {"mode": "fixed", "ttft_limit_s": self.fixed_ttft_s, "tpot_limit_s": self.tpot_limit_s}
