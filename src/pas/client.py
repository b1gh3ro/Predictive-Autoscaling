"""Send one streaming completion and time it from the client side.

Latency definitions used throughout the project:
  TTFT (time to first token): request sent -> first generated token received.
                              Includes queueing + prefill (processing the prompt).
  TPOT (time per output token): average gap between later tokens
                              = (t_last - t_first) / (n_tokens - 1).
                              Reflects decode speed, which slows as the batch grows.
  E2E: request sent -> last byte. Roughly TTFT + (n-1) * TPOT.

The replayer (Stage 4) reuses this function for every request.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

import httpx

from pas.backends.base import ModelServerBackend

@dataclass
class RequestResult:
    ok: bool
    ttft_s: float | None = None
    tpot_s: float | None = None
    e2e_s: float | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    finish_reason: str | None = None
    served_by: str | None = None   # replica that answered, if the backend can tell
    text: str = ""            # the generated output
    # Arrival time (relative to send) of every streamed chunk that carried a token.
    chunk_times_s: list[float] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


async def stream_completion(
    client: httpx.AsyncClient,
    base_url: str,
    backend: ModelServerBackend,
    prompt: str,
    max_tokens: int,
) -> RequestResult:
    path, body = backend.completion_request(prompt, max_tokens, ignore_eos=True)
    res = RequestResult(ok=False)
    # perf_counter is a monotonic clock. Use it for durations, never wall-clock
    # time, which NTP can move backwards mid-request.
    t0 = time.perf_counter()
    try:
        async with client.stream("POST", base_url + path, json=body) as r:
            if r.status_code != 200:
                res.error = f"HTTP {r.status_code}: {(await r.aread())[:200]!r}"
                res.e2e_s = time.perf_counter() - t0
                return res
            async for line in r.aiter_lines():
                chunk = backend.parse_sse_line(line)
                if chunk is None:
                    continue
                now = time.perf_counter() - t0
                if chunk.is_token:
                    res.chunk_times_s.append(now)
                res.served_by = res.served_by or backend.served_by(chunk)
                res.text += chunk.text
                if chunk.finish_reason:
                    res.finish_reason = chunk.finish_reason
                if chunk.completion_tokens is not None:
                    res.completion_tokens = chunk.completion_tokens
                    res.prompt_tokens = chunk.prompt_tokens
                if chunk.done:
                    break
    except (httpx.HTTPError, ValueError) as e:   # ValueError: a malformed JSON event from the server
        # Keep the partial timing: when a request broke, and how many tokens
        # it had received, is data (e.g. work lost to an aborted scale-down).
        res.error = f"{type(e).__name__}: {e}"
        res.e2e_s = time.perf_counter() - t0
        if res.chunk_times_s:
            res.ttft_s = res.chunk_times_s[0]
        return res
    res.e2e_s = time.perf_counter() - t0
    if res.finish_reason is None:
        # Stream closed cleanly but the server never said it was finished.
        res.error = "stream ended without finish_reason"
        res.ttft_s = res.chunk_times_s[0] if res.chunk_times_s else None
        return res
    if res.chunk_times_s:
        res.ttft_s = res.chunk_times_s[0]
        n = res.completion_tokens or len(res.chunk_times_s)
        if n > 1:
            res.tpot_s = (res.chunk_times_s[-1] - res.chunk_times_s[0]) / (n - 1)
    res.ok = True
    return res


def _timeout(read_timeout_s: float) -> httpx.Timeout:
    # A read timeout: the request is given up when no data arrives for this long
    # (config experiment.request_timeout_s). Connecting must succeed within 5 s.
    return httpx.Timeout(read_timeout_s, connect=5)


def no_reuse_client(timeout_s: float) -> httpx.AsyncClient:
    """An HTTP client that opens a NEW connection for every request (for load).

    Behind a Kubernetes Service, kube-proxy chooses a pod per *connection*, so
    a new connection per request lets the Service balance every request.
    max_keepalive_connections=0 closes each connection after its response.
    Build one client per load run and share it: constructing a client costs
    ~20 ms of CPU, which used to block every other request in flight.
    """
    return httpx.AsyncClient(timeout=_timeout(timeout_s), limits=httpx.Limits(max_keepalive_connections=0))


def single_connection_client(timeout_s: float) -> httpx.AsyncClient:
    """An HTTP client that sends everything over ONE connection, so (behind a
    Service) every call reaches the same pod. `pas smoke` uses it to read that
    pod's metrics before and after its request."""
    return httpx.AsyncClient(timeout=_timeout(timeout_s),
                             limits=httpx.Limits(max_connections=1, max_keepalive_connections=1))
