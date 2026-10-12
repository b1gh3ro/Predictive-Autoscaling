"""Minimal parser for the Prometheus text exposition format.

A /metrics endpoint returns plain text like:

    # HELP llamacpp:prompt_tokens_total Number of prompt tokens processed.
    # TYPE llamacpp:prompt_tokens_total counter
    llamacpp:prompt_tokens_total 1234
    vllm:num_requests_waiting{model_name="x"} 3

Two metric types matter for us:
  - counter: only goes up (total tokens). Its *rate* over time (tokens/sec) is
    what you plot or feed to a controller.
  - gauge: a current value that goes up and down (queue depth, running requests).

Prometheus scrapes these periodically and stores the time series. This
parser is only for quick direct checks of one pod (`pas smoke`; later perhaps
a controller reading a pod directly). Unlabeled and labeled samples are summed per metric name,
which is right for a single-model server.
"""

from __future__ import annotations

import re

_SAMPLE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+(\S+)")


def parse_prometheus_text(text: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        m = _SAMPLE.match(line)
        if not m:
            continue
        name, _labels, value = m.groups()
        try:
            out[name] = out.get(name, 0.0) + float(value)
        except ValueError:
            continue
    return out
