"""Read data back out of Prometheus over its HTTP API.

Prometheus stores every scraped metric as time series. Three API endpoints are used:
  /api/v1/query        evaluate a PromQL expression *now*, e.g. sum(rate(x[30s]))
  /api/v1/query_range  evaluate it at every step of a time range: a series to save with results
  /api/v1/targets      what Prometheus is scraping, and whether each scrape succeeds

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
        try:
            body = r.json()
        except ValueError as e:   # not JSON (e.g. a proxy error page): same handling as an HTTP error
            raise httpx.HTTPError(f"Prometheus returned no JSON: {e}") from e
        if body.get("status") != "success":
            raise httpx.HTTPError(f"Prometheus error: {body.get('error')}")
        return body["data"]

    def query(self, promql: str, at: float | None = None) -> list[tuple[dict[str, str], float]]:
        """Evaluate an instant query -> [(labels, value), ...]. Empty list = no matching series.

        `at`: evaluate as of this Unix time instead of now (e.g. the end of a past run).
        """
        params = {"query": promql} if at is None else {"query": promql, "time": at}
        result = self._get("/api/v1/query", params)["result"]
        return [(s["metric"], float(s["value"][1])) for s in result]

    def query_by(self, promql: str, label: str, at: float | None = None) -> dict[str, float]:
        """Instant query keyed by one label, e.g. query_by('sum by (pod) (...)', 'pod')."""
        return {labels.get(label, ""): v for labels, v in self.query(promql, at)}

    def query_scalar(self, promql: str, at: float | None = None) -> float | None:
        """Instant query expected to return one series (e.g. a sum). None if there is none."""
        result = self.query(promql, at)
        return result[0][1] if result else None

    def query_range(self, promql: str, start: float, end: float,
                    step_s: float) -> list[tuple[dict[str, str], list[tuple[float, float]]]]:
        """Evaluate at start, start + step, ..., end (Unix times) -> [(labels, [(time, value), ...]), ...].

        Each point is the latest scraped value at or before that time, so a
        step finer than the scrape interval shows *when* a new value became
        visible, to within the step. Prometheus refuses more than 11,000 points per series.
        """
        result = self._get("/api/v1/query_range",
                           {"query": promql, "start": start, "end": end, "step": step_s})["result"]
        return [(s["metric"], [(float(t), float(v)) for t, v in s["values"]]) for s in result]

    def targets(self, scrape_pool_prefix: str) -> dict[str, str]:
        """{pod name: health ('up' / 'down' / 'unknown')} for active targets in matching scrape pools."""
        active = self._get("/api/v1/targets", {"state": "active"})["activeTargets"]
        return {t["labels"].get("pod", "?"): t["health"]
                for t in active if t["scrapePool"].startswith(scrape_pool_prefix)}
