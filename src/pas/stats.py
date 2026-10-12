"""Summary statistics used by every measurement.

One rule for the whole project: never report a single run. Every measured
quantity is summarized as count, mean, spread and percentiles. p50 is the
median ("typical"), p95/p99 are the tail ("the slow 5% / 1%"), which is what
SLOs are written against.
"""

from __future__ import annotations

import math
from collections.abc import Iterable


def percentile(sorted_values: list[float], p: float) -> float:
    """p-th percentile (0-100) of an already sorted list, interpolating linearly between neighbours.

    Same definition as numpy's default ("linear"): with 10 values, p50 lies
    halfway between the 5th and 6th smallest.
    """
    if not sorted_values:
        raise ValueError("percentile of an empty list")
    k = (len(sorted_values) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo)


def summarize(values: Iterable[float]) -> dict[str, float]:
    """n, mean, std, min, p10, p50, p90, p95, p99, max of the non-None values ({"n": 0} if none)."""
    v = sorted(x for x in values if x is not None)
    if not v:
        return {"n": 0}
    mean = sum(v) / len(v)
    # Sample standard deviation (divides by n-1): the usual estimate from a sample.
    std = math.sqrt(sum((x - mean) ** 2 for x in v) / (len(v) - 1)) if len(v) > 1 else 0.0
    out = {"n": len(v), "mean": mean, "std": std, "min": v[0]}
    out.update({f"p{p}": percentile(v, p) for p in (10, 50, 90, 95, 99)})
    out["max"] = v[-1]
    return out


def flat(s: dict[str, float], name: str, percentiles: tuple[int, ...] = (50, 95), digits: int = 4) -> dict:
    """Flatten a summary into named fields: flat(ttft, "ttft") -> {"ttft_p50_s": .., "ttft_p95_s": ..}.

    Missing percentiles (an empty summary, e.g. no TPOT for 1-token outputs)
    become NaN ("not a number"), so the keys are always there.
    """
    return {f"{name}_p{p}_s": round(s.get(f"p{p}", math.nan), digits) for p in percentiles}


def _num(x: float) -> str:
    """3 significant digits, but never scientific notation for large values (2500, not 2.5e+03)."""
    return f"{x:.0f}" if abs(x) >= 100 else f"{x:.3g}"


def fmt_summary(s: dict[str, float], scale: float = 1.0, unit: str = "s") -> str:
    """'p50 1.23s  [p10 1.1 .. p90 1.5]  n=10' for printing tables."""
    if not s.get("n"):
        return "n=0"
    return (f"p50 {_num(s['p50'] * scale)}{unit}  [p10 {_num(s['p10'] * scale)} .. p90 {_num(s['p90'] * scale)}]"
            f"  n={s['n']}")
