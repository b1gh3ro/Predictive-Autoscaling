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
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from pas.backends import get_backend
from pas.plugins import validate_plugins
from pas.util import PasError

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_CONFIG = REPO_ROOT / "configs" / "base.yaml"


class _Strict(BaseModel):
    # extra="forbid" -> unknown keys are errors (see module docstring).
    model_config = ConfigDict(extra="forbid")


# The schema below declares types and constraints only. Default VALUES live in
# exactly one place, configs/base.yaml, which is always loaded first. Defaults
# repeated here could silently disagree with the YAML.

class ExperimentCfg(_Strict):
    name: str
    seed: int
    results_dir: str
    require_ac_power: bool
    max_generator_lag_s: float = Field(gt=0)
    request_timeout_s: float = Field(gt=0)


class ModelCfg(_Strict):
    name: str
    hf_repo: str
    file: str
    local_dir: str

    @property
    def local_path(self) -> Path:
        return REPO_ROOT / self.local_dir / self.file

    def require_local_path(self) -> Path:
        """The weights file, or a PasError telling the user how to get it."""
        if not self.local_path.exists():
            raise PasError(f"model file missing: {self.local_path}\nrun: uv run pas fetch-model")
        return self.local_path


class BackendCfg(_Strict):
    kind: str
    local_host_port: int
    image: str
    port: int
    # Backend-specific knobs. Each backend validates them with its own schema
    # (see ModelServerBackend.Params), because they differ per server.
    params: dict[str, Any]


class HardwareCfg(_Strict):
    profile: str
    cpus_per_replica: float = Field(gt=0)
    memory_per_replica: str
    cpuset: str | None


class ClusterCfg(_Strict):
    provider: str
    name: str
    namespace: str
    initial_replicas: int = Field(ge=0)
    min_replicas: int = Field(ge=0)
    max_replicas: int = Field(ge=1)
    node_image: str | None
    # Whole seconds: Prometheus durations like "0.5s" are invalid.
    scrape_interval_s: int = Field(ge=1)
    llm_host_port: int
    prometheus_host_port: int
    grafana_host_port: int
    monitoring_chart_version: str
    keda_chart_version: str
    metrics_server_chart_version: str
    emulated_startup_delay_s: float = Field(ge=0)

    @model_validator(mode="after")
    def _replica_bounds(self) -> ClusterCfg:
        """min <= initial <= max, checked after all fields are parsed."""
        if not self.min_replicas <= self.initial_replicas <= self.max_replicas:
            raise ValueError(f"need min_replicas <= initial_replicas <= max_replicas, got "
                             f"{self.min_replicas} / {self.initial_replicas} / {self.max_replicas}")
        return self

    @property
    def context(self) -> str:
        """kubectl context name. Always passed explicitly, so pas never touches another cluster."""
        return f"kind-{self.name}"


class TraceCfg(_Strict):
    name: str
    url: str
    path: str
    window_start_s: float = Field(ge=0)
    window_duration_s: float = Field(gt=0)
    time_compression: float = Field(gt=0)
    rate_scale: float = Field(gt=0)
    duplicate_jitter_s: float = Field(ge=0)
    skip_failed: bool
    spread_within_second: bool
    models: list[str]
    max_input_tokens: int = Field(ge=1)
    max_output_tokens: int = Field(ge=1)


class SloCfg(_Strict):
    mode: Literal["scaled", "fixed"]
    ttft_scale: float = Field(gt=0)
    ttft_ms: float = Field(gt=0)
    tpot_ms: float = Field(gt=0)


class StartupProfilingCfg(_Strict):
    runs: int = Field(ge=1)
    drop_page_cache: bool
    probe_prompt_tokens: int = Field(ge=1)
    probe_output_tokens: int = Field(ge=2)   # >= 2 so TPOT is defined
    ready_timeout_s: float = Field(gt=0)
    max_clock_jump_s: float = Field(gt=0)


class CapacityProfilingCfg(_Strict):
    mixes: list[tuple[int, int]] = Field(min_length=1)   # (input tokens, output tokens)
    concurrency: list[int] = Field(min_length=1)
    rate_fractions: list[float] = Field(min_length=1)
    min_requests_per_step: int = Field(ge=1)
    min_step_s: float = Field(gt=0)
    max_step_s: float = Field(gt=0)
    settle_s: float = Field(ge=0)
    prompts_per_mix: int = Field(ge=1)


class ReactionProfilingCfg(_Strict):
    policies: list[str] = Field(min_length=1)   # autoscaler policies; checked against autoscalers.HPA_POLICIES
    runs: int = Field(ge=1)
    concurrency: int = Field(ge=1)
    input_tokens: int = Field(ge=1)
    output_tokens: int = Field(ge=1)
    load_s: float = Field(gt=0)
    poll_s: float = Field(gt=0)


class ProfilingCfg(_Strict):
    profiles_dir: str
    startup: StartupProfilingCfg
    capacity: CapacityProfilingCfg
    reaction: ReactionProfilingCfg
    session_tolerance: float = Field(gt=0)


class PluginCfg(_Strict):
    """Selects one implementation of a pluggable interface; params holds one block per policy.

    The blocks' contents are checked by pas.plugins (each policy has its own schema).
    """

    policy: str
    params: dict[str, dict[str, Any]]


class Config(_Strict):
    experiment: ExperimentCfg
    model: ModelCfg
    backend: BackendCfg
    hardware: HardwareCfg
    cluster: ClusterCfg
    trace: TraceCfg
    slo: SloCfg
    profiling: ProfilingCfg
    autoscaler: PluginCfg
    victim_selection: PluginCfg
    routing: PluginCfg
    request_action: PluginCfg


def server_url(cfg: Config, target: str) -> str:
    """Base URL of the model server to talk to.

    target "local"   = the single `pas serve` Docker container
    target "cluster" = the Kubernetes Service, which spreads requests over all replicas
    """
    port = {"local": cfg.backend.local_host_port, "cluster": cfg.cluster.llm_host_port}[target]
    return f"http://localhost:{port}"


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
        raise PasError(f"--set expects key.path=value, got {expr!r}")
    path, raw = expr.split("=", 1)
    value: Any = yaml.safe_load(raw)
    for key in reversed(path.strip().split(".")):
        value = {key: value}
    return value


def load_config(files: list[str | Path] = (), sets: list[str] = ()) -> Config:
    """base.yaml, then each override file in order, then each --set; validated."""
    data = yaml.safe_load(BASE_CONFIG.read_text())
    for f in files:
        data = deep_merge(data, yaml.safe_load(Path(f).read_text()) or {})
    for s in sets:
        data = deep_merge(data, parse_set(s))
    cfg = Config.model_validate(data)
    # The free-form blocks get their own schemas: backend.params (per backend) and
    # each plug-in's params (per policy). Checked now, so a typo fails at once.
    get_backend(cfg)
    validate_plugins(cfg)
    return cfg


def dump_config(cfg: Config) -> str:
    """The resolved config as YAML: what gets saved next to every result."""
    return yaml.safe_dump(cfg.model_dump(mode="json"), sort_keys=False)
