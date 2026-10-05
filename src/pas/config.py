"""One config system for everything.

How it works:
  1. Load configs/base.yaml.
  2. Deep-merge each override file on top, in order (later files win).
  3. Apply `--set a.b.c=value` overrides from the command line.
  4. Validate the result against the pydantic schema below.

Validation catches typos early: an unknown key such as `slo.ttft_m` is an
error, not a silently ignored setting. A silently ignored setting is the
classic way to run an expensive experiment with the wrong parameters.

The resolved config (after all merging) is what gets saved with each result,
so a run can be reproduced from that single file.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_CONFIG = REPO_ROOT / "configs" / "base.yaml"


class _Strict(BaseModel):
    # extra="forbid" -> unknown keys are errors (see module docstring).
    model_config = ConfigDict(extra="forbid")


class ExperimentCfg(_Strict):
    name: str
    seed: int = 0
    results_dir: str = "results"


class ModelCfg(_Strict):
    name: str
    hf_repo: str
    file: str
    local_dir: str = "data/models"

    @property
    def local_path(self) -> Path:
        return REPO_ROOT / self.local_dir / self.file


class BackendCfg(_Strict):
    kind: str
    image: str
    port: int = 8080
    # Free-form: each backend validates its own params (they differ per server).
    params: dict[str, Any] = Field(default_factory=dict)


class HardwareCfg(_Strict):
    profile: str
    cpus_per_replica: float = 4
    memory_per_replica: str = "1Gi"


class ClusterCfg(_Strict):
    provider: str = "kind"
    name: str = "pas"
    namespace: str = "llm"
    initial_replicas: int = 1
    min_replicas: int = 1
    max_replicas: int = 4
    node_image: str | None = None
    # Whole seconds: Prometheus durations like "0.5s" are invalid.
    scrape_interval_s: int = Field(5, ge=1)
    llm_host_port: int = 8000
    prometheus_host_port: int = 9090
    grafana_host_port: int = 3000
    monitoring_chart_version: str

    @property
    def context(self) -> str:
        """kubectl context name. Always passed explicitly, so pas never touches another cluster."""
        return f"kind-{self.name}"


class TraceCfg(_Strict):
    name: str
    path: str
    window_start_s: float = 0
    window_duration_s: float = 600
    time_compression: float = 1.0
    rate_scale: float = 1.0
    max_input_tokens: int = 2048
    max_output_tokens: int = 512


class SloCfg(_Strict):
    ttft_ms: float
    tpot_ms: float


class PluginCfg(_Strict):
    """Selects one implementation of a pluggable interface, plus its knobs."""

    policy: str
    params: dict[str, Any] = Field(default_factory=dict)


class Config(_Strict):
    experiment: ExperimentCfg
    model: ModelCfg
    backend: BackendCfg
    hardware: HardwareCfg
    cluster: ClusterCfg
    trace: TraceCfg
    slo: SloCfg
    autoscaler: PluginCfg
    victim_selection: PluginCfg
    routing: PluginCfg
    request_action: PluginCfg


def deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge `override` into a copy of `base`. Dicts merge; anything else replaces."""
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def parse_set(expr: str) -> dict:
    """Turn 'a.b.c=3' into {'a': {'b': {'c': 3}}}. The value is parsed as YAML, so 3 -> int, true -> bool."""
    if "=" not in expr:
        raise ValueError(f"--set expects key.path=value, got {expr!r}")
    path, raw = expr.split("=", 1)
    value: Any = yaml.safe_load(raw)
    for key in reversed(path.strip().split(".")):
        value = {key: value}
    return value


def load_config(files: list[str | Path] = (), sets: list[str] = ()) -> Config:
    data = yaml.safe_load(BASE_CONFIG.read_text())
    for f in files:
        data = deep_merge(data, yaml.safe_load(Path(f).read_text()) or {})
    for s in sets:
        data = deep_merge(data, parse_set(s))
    return Config.model_validate(data)


def dump_config(cfg: Config) -> str:
    return yaml.safe_dump(cfg.model_dump(mode="json"), sort_keys=False)
