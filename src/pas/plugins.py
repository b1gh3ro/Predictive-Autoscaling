"""Pluggable policies: which implementations exist, and the settings schema of each.

Four config sections choose a policy (see src/pas/interfaces.py for what each
decides):

    autoscaler         how many replicas
    victim_selection   which replica to remove on scale-down
    routing            which replica gets a request
    request_action     what happens to in-flight requests on a removed replica

Each section has `policy: <name>` and `params: {<name>: {...settings...}}`:
one settings block per policy, so switching policy (`--set request_action.policy=abort`)
needs no other edits, and every policy's defaults can live in configs/base.yaml.

`validate_plugins` runs when the config is loaded: an unknown policy name, a
params block for a policy that doesn't exist, or a typo inside a block is an
error immediately, not halfway through an experiment.

To add a policy: write its params schema here and add one line to POLICIES.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from pas.util import PasError

if TYPE_CHECKING:
    from pas.config import Config


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid")   # a misspelled setting is an error


class NoParams(_Params):
    """A policy without settings."""


class StaticParams(_Params):
    replicas: int = Field(ge=1)       # this many replicas for the whole run


class _HpaParams(_Params):
    """Settings shared by the policies that run Kubernetes' HPA."""
    scale_up_window_s: int = Field(ge=0, le=3600)     # HPA behavior.scaleUp.stabilizationWindowSeconds
    scale_down_window_s: int = Field(ge=0, le=3600)   # HPA behavior.scaleDown.stabilizationWindowSeconds
    tail_s: float = Field(ge=0)                       # recording (and cost) continue this long after a replay


class KedaParams(_HpaParams):
    target_per_replica: float = Field(gt=0)           # requests in the system (running + queued) per replica


class HpaCpuParams(_HpaParams):
    target_utilization_pct: int = Field(ge=1, le=100)


class _ControllerParams(_Params):
    """Settings shared by the policies our own controller runs (src/pas/policies.py)."""
    target_per_replica: float = Field(gt=0)           # requests in the system one replica should hold
    scale_down_window_s: float = Field(ge=0)          # act on the highest recommendation of the last N s
    control_period_s: float = Field(gt=0)             # how often the controller decides
    tail_s: float = Field(ge=0)                       # recording (and cost) continue this long after a replay


class PredictiveParams(_ControllerParams):
    variant: str                                      # forecaster feature set (forecast.VARIANTS)
    quantile: float = Field(gt=0, lt=1)               # must be one of forecast.quantiles (a model per quantile)


class EwmaUcbParams(_ControllerParams):
    alpha: float = Field(gt=0, le=1)
    k: float = Field(ge=0)


class OracleParams(_ControllerParams):
    pass


class DrainParams(_Params):
    timeout_s: int = Field(ge=1)      # Kubernetes kills the pod after this long, drained or not
    settle_s: float = Field(ge=0)     # pause before checking: lets kube-proxy stop sending new connections
    poll_s: float = Field(gt=0)       # how often the drain hook checks whether the server is idle


POLICIES: dict[str, dict[str, type[_Params]]] = {
    "autoscaler": {"static": StaticParams, "keda": KedaParams, "hpa_cpu": HpaCpuParams,
                   "predictive": PredictiveParams, "ewma_ucb": EwmaUcbParams, "oracle": OracleParams},
    "victim_selection": {"kubernetes_default": NoParams},
    "routing": {"kube_service": NoParams},
    "request_action": {"drain": DrainParams, "abort": NoParams},
}


def _validate(section: str, policy: str, block: dict) -> _Params:
    """One params block, with errors that name its place in the config (not the schema class)."""
    try:
        return POLICIES[section][policy].model_validate(block)
    except ValidationError as e:
        problems = "; ".join(f"{'.'.join(map(str, err['loc'])) or '(block)'}: {err['msg']}" for err in e.errors())
        raise PasError(f"{section}.params.{policy}: {problems}") from None


def params(cfg: Config, section: str) -> _Params:
    """The validated settings of the policy chosen in `section` (missing block = no settings)."""
    plugin = getattr(cfg, section)
    known = POLICIES[section]
    if plugin.policy not in known:
        raise PasError(f"{section}.policy={plugin.policy!r} is not implemented (available: {', '.join(known)})")
    return _validate(section, plugin.policy, plugin.params.get(plugin.policy, {}))


def validate_plugins(cfg: Config) -> None:
    """Every section names a known policy, and every params block belongs to one and is valid."""
    quantile = cfg.autoscaler.params.get("predictive", {}).get("quantile")
    if quantile is not None and quantile not in cfg.forecast.quantiles:
        raise PasError(f"autoscaler.params.predictive.quantile={quantile} has no model: forecast.quantiles "
                       f"are {cfg.forecast.quantiles}")
    for section, known in POLICIES.items():
        params(cfg, section)
        for name, block in getattr(cfg, section).params.items():
            if name not in known:
                raise PasError(f"{section}.params.{name}: no such policy (available: {', '.join(known)})")
            _validate(section, name, block)
