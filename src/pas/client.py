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

REQUEST_TIMEOUT_S = 300   # one request may legitimately take minutes (long outputs on CPU)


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
    except httpx.HTTPError as e:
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


async def complete_on_new_connection(base_url: str, backend: ModelServerBackend,
                                     prompt: str, max_tokens: int) -> RequestResult:
    """stream_completion over a brand-new TCP connection.

    Behind a Kubernetes Service, kube-proxy chooses a pod per *connection*, so
    a new connection per request lets the Service balance every request. (The
    opposite of `pas smoke`, which deliberately reuses one connection.)
    """
    async with httpx.AsyncClient(timeout=httpx.Timeout(REQUEST_TIMEOUT_S, connect=5)) as client:
        return await stream_completion(client, base_url, backend, prompt, max_tokens)
