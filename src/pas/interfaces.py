"""Pluggable control-plane interfaces.

These four interfaces are where the later architectural work plugs in:

  AutoscalingPolicy  - how many replicas should exist?              (HPA, KEDA, EWMA-UCB, oracle)
  VictimSelector     - on scale-down, WHICH replicas to remove?      (default, least-remaining-work, ...)
  Router             - which replica gets a new request?             (k8s Service, least-loaded, prefix-aware)
  RequestAction      - what happens to requests on a removed replica? (drain now; replay / migrate later)

DESIGN RULE (important for months 5+): a policy decides from `Observation`
snapshots only (it may remember earlier ones). It never calls Kubernetes,
Prometheus or a simulator itself. Two "environments" build Observations and
apply decisions: the real cluster driver and the discrete-event simulator. That is how the
SAME policy code runs in both. If a policy needs a new signal (for example
per-request remaining tokens), add it to Observation and fill it in both
environments. Do not reach around the interface.

STATUS: AutoscalingPolicy is implemented (src/pas/policies.py) and runs in
both environments: the simulator (sim/engine.py) and the real cluster
(controller.py). The other three still have only Kubernetes' behaviours,
selected in config (registry: plugins.py): the ReplicaSet's own victim
choice, the Service's routing, and drain (preStop hook) or abort on
scale-down. The simulator imitates the victim choice and drain; it routes
to the least-loaded replica (sim/engine.py says why).

Why the victim selector and request action are separate interfaces even
though only defaults exist: the field map suggests the biggest recoverable
waste may be scale-down lag. Replicas are "pinned" by long-running requests
and cannot be removed until those finish. Choosing the replica with the least
remaining work, or moving its requests elsewhere, is exactly the change these
hooks allow without rewriting the autoscaler.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum


class ReplicaPhase(StrEnum):
    STARTING = "starting"   # scheduled / loading weights; costs resources, serves nothing
    READY = "ready"         # serving
    DRAINING = "draining"   # removed from routing, finishing in-flight work; still costs resources


@dataclass(frozen=True)
class RequestState:
    """An in-flight request, as far as the control plane can see it."""

    request_id: str
    replica_id: str
    arrival_s: float
    prompt_tokens: int
    generated_tokens: int = 0
    # Known exactly in trace replay and in the simulator. In production it is
    # unknown or predicted, so policies must not rely on it unless they model
    # that uncertainty.
    target_output_tokens: int | None = None


@dataclass(frozen=True)
class ReplicaState:
    replica_id: str
    phase: ReplicaPhase
    created_s: float                  # when resources were allocated (cost starts here)
    ready_s: float | None = None      # when it could first serve (None while STARTING)
    running: int = 0                  # requests in the batch
    waiting: int = 0                  # requests queued on this replica
    kv_usage: float | None = None     # 0..1 if the backend exposes it
    inflight: tuple[RequestState, ...] = ()


@dataclass(frozen=True)
class Observation:
    """Everything a policy may look at, at time `now_s`."""

    now_s: float
    replicas: tuple[ReplicaState, ...]
    # Recent demand signals, computed by the environment from metrics:
    arrival_rate: float = 0.0          # requests/s
    prompt_token_rate: float = 0.0     # input tokens/s
    gen_token_rate: float = 0.0        # output tokens/s
    extra: dict = field(default_factory=dict)  # experimental signals, without changing the schema


class AutoscalingPolicy(ABC):
    period_s: float = 15.0   # how often the environment asks (Kubernetes' HPA: every 15 s)

    @abstractmethod
    def desired_replicas(self, obs: Observation) -> int:
        """Return the target replica count. The environment applies the actuation delays."""


class VictimSelector(ABC):
    @abstractmethod
    def select(self, obs: Observation, n: int) -> list[str]:
        """Choose `n` replica ids to remove."""


class Router(ABC):
    @abstractmethod
    def route(self, obs: Observation, request: RequestState) -> str:
        """Choose a replica id for a new request."""


class RequestActionKind(StrEnum):
    DRAIN = "drain"       # let it finish on the old replica (replica stays alive and paid for)
    ABORT = "abort"       # kill it with the replica (the client sees a broken stream)
    REPLAY = "replay"     # cancel and re-submit elsewhere (recompute prefill plus generated tokens)
    MIGRATE = "migrate"   # move its KV cache to another replica and continue (Llumnix-style)


@dataclass(frozen=True)
class RequestPlan:
    request_id: str
    action: RequestActionKind
    target_replica_id: str | None = None


class RequestAction(ABC):
    @abstractmethod
    def plan(self, obs: Observation, victim_id: str) -> list[RequestPlan]:
        """Decide what to do with each in-flight request on a replica being removed."""
