"""Load config.yaml into an object, so code reads `cfg.replica.slots` instead of nested brackets.

Overrides are strings like "replica.startup_s=120" (the value is parsed as YAML, so 120 is a
number and [1, 2] a list). The benchmark uses them to run one policy with many settings.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import yaml

ROOT = Path(__file__).resolve().parents[1]      # the project folder


def _to_object(value):
    """Dicts become objects with attributes (also inside lists); plain values stay as they are."""
    if isinstance(value, dict):
        return SimpleNamespace(**{key: _to_object(v) for key, v in value.items()})
    if isinstance(value, list):
        return [_to_object(v) for v in value]
    return value


def load_settings(overrides: list[str] = ()) -> SimpleNamespace:
    data = yaml.safe_load((ROOT / "config.yaml").read_text())
    for override in overrides:
        path, raw = override.split("=", 1)
        *parents, last = path.strip().split(".")
        node = data
        for key in parents:
            node = node[key]                    # a wrong name fails here, loudly
        if last not in node:
            raise KeyError(f"no setting {path!r} in config.yaml")
        node[last] = yaml.safe_load(raw)
    return _to_object(data)


def policy_settings(cfg) -> SimpleNamespace:
    """The settings block of the policy chosen in `policy.name`."""
    return getattr(cfg.policy, cfg.policy.name)
