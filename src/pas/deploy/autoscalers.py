"""Kubernetes' own autoscalers as policies (Stage 5): the YAML for KEDA and for the plain CPU HPA.

Both end up running the same controller: Kubernetes' Horizontal Pod Autoscaler
(HPA). Every 15 s it reads one metric and sets the Deployment's replica count to

    desired = ceil(current replicas x current value / target)

(for KEDA's per-replica average: ceil(total / target)), unless the ratio is
within 10% of 1 (the tolerance). The two policies differ only in the metric:

  keda     KEDA doesn't scale anything itself. It creates an HPA (named
           keda-hpa-<ScaledObject name>) and serves it our Prometheus query,
           requests running + queued, as an "external metric".
  hpa_cpu  a plain HPA on container CPU, which metrics-server collects from
           the kubelet (not through Prometheus).

`behavior` sets how fast the HPA may move. It is written out in full here
(Kubernetes' default rate limits, windows from the config), so the policy
saved with a result is exactly the one that ran. ops.apply_autoscaler applies
these objects; this module only builds them.
"""

from __future__ import annotations

from pas.config import Config
from pas.deploy.manifests import APP
from pas.deploy.monitoring import PROMETHEUS_IN_CLUSTER, requests_in_system_query
from pas.plugins import params

HPA_POLICIES = ("keda", "hpa_cpu")   # autoscaler policies that run as Kubernetes objects
# Kubernetes' default HPA rate limits: per 15 s, scale up by whichever allows more,
# doubling or +4 pods; scale down by up to 100% (i.e. straight to the recommendation).
K8S_DEFAULT_RATE_PERIOD_S = 15
K8S_DEFAULT_UP_PODS = 4
# The HPA ignores a metric/target ratio within 10% of 1 (cluster-wide controller flag; kept at its default).
K8S_DEFAULT_TOLERANCE = 0.1
# metrics-server needs this in kind: the kubelet's serving certificate is self-signed.
METRICS_SERVER_VALUES = {"args": ["--kubelet-insecure-tls"]}


def hpa_name(cfg: Config) -> str:
    """Name of the HPA object the configured policy runs on (KEDA creates and names its own)."""
    return f"keda-hpa-{APP}" if cfg.autoscaler.policy == "keda" else APP


def _behavior(p) -> dict:
    """HPA `behavior`: stabilization windows from the config, Kubernetes' default rate limits.

    Stabilization window: the HPA acts on the highest (scale-down) or lowest
    (scale-up) recommendation of the last N seconds. A 300 s scale-down window
    means a replica stays at least 5 minutes after the load that needed it is gone.
    """
    period = K8S_DEFAULT_RATE_PERIOD_S
    return {
        "scaleUp": {
            "stabilizationWindowSeconds": p.scale_up_window_s,
            "selectPolicy": "Max",
            "policies": [{"type": "Percent", "value": 100, "periodSeconds": period},
                         {"type": "Pods", "value": K8S_DEFAULT_UP_PODS, "periodSeconds": period}],
        },
        "scaleDown": {
            "stabilizationWindowSeconds": p.scale_down_window_s,
            "policies": [{"type": "Percent", "value": 100, "periodSeconds": period}],
        },
    }


def autoscaler_manifest(cfg: Config) -> dict:
    """The ScaledObject (keda) or HorizontalPodAutoscaler (hpa_cpu) for the configured policy."""
    policy = cfg.autoscaler.policy
    if policy not in HPA_POLICIES:
        raise ValueError(f"autoscaler.policy={policy!r} is not a Kubernetes autoscaler")
    p = params(cfg, "autoscaler")
    c = cfg.cluster
    metadata = {"name": APP, "namespace": c.namespace, "labels": {"app": APP}}
    if policy == "keda":
        return {
            "apiVersion": "keda.sh/v1alpha1",
            "kind": "ScaledObject",
            "metadata": metadata,
            "spec": {
                "scaleTargetRef": {"name": APP},   # the Deployment
                "minReplicaCount": c.min_replicas,
                "maxReplicaCount": c.max_replicas,
                "advanced": {"horizontalPodAutoscalerConfig": {"behavior": _behavior(p)}},
                "triggers": [{
                    "type": "prometheus",
                    # AverageValue: the HPA divides the query's total by the number of
                    # ready pods and compares that with the threshold.
                    "metricType": "AverageValue",
                    "metadata": {
                        "serverAddress": PROMETHEUS_IN_CLUSTER,
                        "query": requests_in_system_query(cfg),   # must return one value: it is a sum
                        "threshold": f"{p.target_per_replica:g}",   # KEDA wants strings here
                    },
                }],
            },
        }
    return {
        "apiVersion": "autoscaling/v2",
        "kind": "HorizontalPodAutoscaler",
        "metadata": metadata,
        "spec": {
            "scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": APP},
            "minReplicas": c.min_replicas,
            "maxReplicas": c.max_replicas,
            "behavior": _behavior(p),
            # Utilization = CPU used / CPU requested (4 cores per pod), averaged over pods.
            "metrics": [{"type": "Resource", "resource": {
                "name": "cpu", "target": {"type": "Utilization", "averageUtilization": p.target_utilization_pct}}}],
        },
    }
