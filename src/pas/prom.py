"""Read data back out of Prometheus over its HTTP API.

Prometheus stores every scraped metric as time series. Two API endpoints are used:
  /api/v1/query    evaluate a PromQL expression *now*, e.g. sum(rate(x[30s]))
  /api/v1/targets  what Prometheus is scraping, and whether each scrape succeeds

(pas/metrics.py is different: it reads one server's /metrics page directly,
without Prometheus.)
"""

from __future__ import annotations

import httpx

from pas.config import Config


def namespace_selector(cfg: Config) -> str:
    """PromQL label matcher for series from the model-server namespace, e.g. namespace="llm"."""
    return f'namespace="{cfg.cluster.namespace}"'


class Prometheus:
    def __init__(self, cfg: Config, timeout_s: float = 5):
        self.base = f"http://localhost:{cfg.cluster.prometheus_host_port}"
        self.timeout_s = timeout_s
        # How long to wait before trusting a counter: Prometheus holds values as of its
        # last scrape (up to one interval old); two intervals plus slack guarantees a
        # scrape that happened entirely after whatever we are waiting for.
        self.settle_s = cfg.cluster.scrape_interval_s * 2 + 2

    def _get(self, path: str, params: dict) -> dict:
        r = httpx.get(self.base + path, params=params, timeout=self.timeout_s)
        r.raise_for_status()
        body = r.json()
        if body.get("status") != "success":
            raise httpx.HTTPError(f"Prometheus error: {body.get('error')}")
        return body["data"]

    def query(self, promql: str) -> list[tuple[dict[str, str], float]]:
        """Evaluate an instant query -> [(labels, value), ...]. Empty list = no matching series."""
        result = self._get("/api/v1/query", {"query": promql})["result"]
        return [(s["metric"], float(s["value"][1])) for s in result]

    def query_by(self, promql: str, label: str) -> dict[str, float]:
        """Instant query keyed by one label, e.g. query_by('sum by (pod) (...)', 'pod')."""
        return {labels.get(label, ""): v for labels, v in self.query(promql)}

    def query_scalar(self, promql: str) -> float | None:
        """Instant query expected to return one series (e.g. a sum). None if there is none."""
        result = self.query(promql)
        return result[0][1] if result else None

    def targets(self, scrape_pool_prefix: str) -> dict[str, str]:
        """{pod name: health ('up' / 'down' / 'unknown')} for active targets in matching scrape pools."""
        active = self._get("/api/v1/targets", {"state": "active"})["activeTargets"]
        return {t["labels"].get("pod", "?"): t["health"]
                for t in active if t["scrapePool"].startswith(scrape_pool_prefix)}
