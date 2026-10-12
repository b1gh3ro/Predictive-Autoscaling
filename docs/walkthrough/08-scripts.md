# Experiment scripts and the docs sync tool

This page covers the two Stage 2 experiment scripts and the tool that keeps
this walkthrough in step with the code. Read `load_spread.py` first (it only
sends requests), then `scaledown_inflight.py` (it changes the cluster), then
`docs_sync.py`, which you will run after every code change.

## `scripts/stage2/load_spread.py`

**What it's for.** It re-runs the Stage 2 load-spread measurement against a
running cluster: N requests at once through the
[Service](00-index.md#concepts-explained-once-here-pages-link-back), then how
many each pod served. It reproduced the uneven 3 / 3 / 6 split of 12 requests
over 3 pods (NOTES.md, Stage 2), an early example of placement imbalance, one
of the waste categories of Phase 4. It only sends requests; it never changes
the cluster.

### Lines 1–12: docstring

```python
"""Send N concurrent requests through the Service and show how they spread over pods.

Each request uses a fresh connection, so kube-proxy picks a pod per request.
Afterwards, per-pod generated-token counters are read from Prometheus.
Reproduces the Stage 2 findings in NOTES.md (uneven 3/3/6 spread; TPOT vs
concurrency when run against a single pod).

Uses the replicas as they are (scale by hand first, e.g. to 3) and changes
nothing in the cluster, so unlike the other scripts it needs no cleanup.

Usage (cluster up):  uv run python scripts/stage2/load_spread.py [N]
"""
```

The "TPOT vs concurrency" part means: scale the Deployment to 1 replica by
hand, then run this script with N = 1, 2, 4.

### Lines 14–27: imports and settings

```python
import asyncio
import statistics
import sys
import time

from pas.backends import get_backend
from pas.backends.base import Metric
from pas.client import no_reuse_client, stream_completion
from pas.config import load_config, server_url
from pas.prom import Prometheus, namespace_selector
from pas.results import require_ac_power

N = int(sys.argv[1]) if len(sys.argv) > 1 else 12
TOKENS = 64
```

Every request asks for exactly `TOKENS` output tokens, so a pod's token count
divided by `TOKENS` is how many requests it served.

### Lines 30–37: setup

```python
async def main() -> None:
    cfg = load_config()
    require_ac_power(cfg)   # its TTFT/TPOT numbers are findings (NOTES.md, Stage 2)
    backend = get_backend(cfg)
    prom = Prometheus(cfg)
    gen = backend.metric_map[Metric.GENERATION_TOKENS_TOTAL]
    per_pod = f"sum by (pod) ({gen}{{{namespace_selector(cfg)}}})"
    url = server_url(cfg, "cluster")
```

- `require_ac_power` first: its TTFT/TPOT numbers back a finding, so it refuses to run on battery like
  every measurement.
- The metric name comes from `backend.metric_map`, never a literal string, so
  the script works unchanged for vLLM later.
- `sum by (pod)`: one total per pod. The tripled braces in the f-string make a
  literal `{namespace="llm"}`.

### Lines 39–53: send N requests at once

```python
    # Wait out any earlier activity first, or tokens from a previous test
    # would be counted as this test's (Prometheus values lag by a scrape).
    await asyncio.sleep(prom.settle_s)
    before = prom.query_by(per_pod, "pod")
    t0 = time.perf_counter()
    async with no_reuse_client(cfg.experiment.request_timeout_s) as client:   # new connection per request: the Service picks a pod for each
        res = await asyncio.gather(*(stream_completion(client, url, backend, f"Request {i}: tell me a story.", TOKENS)
                                     for i in range(N)))
    wall = time.perf_counter() - t0
    ok = [r for r in res if r.ok]
    if not ok:
        sys.exit(f"all {N} requests failed: {res[0].error}")
    print(f"{len(ok)}/{N} ok in {wall:.1f}s; "
          f"TTFT p50={statistics.median(r.ttft_s for r in ok) * 1000:.0f}ms max={max(r.ttft_s for r in ok) * 1000:.0f}ms; "
          f"TPOT p50={statistics.median(r.tpot_s for r in ok) * 1000:.1f}ms")
```

- The first sleep exists because of a measured bug: run right after another
  test, the script counted 800 tokens of the earlier test as its own
  (NOTES.md, "Prometheus lag"). `settle_s` is two scrape intervals plus 2 s.
- `no_reuse_client` matters: the Service balances *connections*, not requests.
  With one kept-alive connection, all N requests would land on one pod.
- `gather` starts all N requests together and waits for all of them.
- The max TTFT shows queueing: a pod that got more requests than it has
  slots makes the extra ones wait.

### Lines 55–62: per-pod counts

```python
    await asyncio.sleep(prom.settle_s)   # let Prometheus scrape the final counters
    after = prom.query_by(per_pod, "pod")
    for pod in sorted(after):
        d = after[pod] - before.get(pod, 0)
        print(f"  {pod}: +{d:.0f} tokens = {d / TOKENS:.0f} requests")


asyncio.run(main())
```

The difference of two counter readings is the work done in between. A pod
that had no counter before (new pod) counts from 0.

## `scripts/stage2/scaledown_inflight.py`

**What it's for.** It reproduces the key Stage 2 finding (NOTES.md, Stage 2):
on scale-down, Kubernetes cuts off in-flight requests unless a preStop
[drain](00-index.md#concepts-explained-once-here-pages-link-back) hook holds
the pod. Measured: abort broke 4 of 6 requests after a 30 s freeze; drain
completed 6 of 6, with the removed pods holding CPUs about 13 s longer. That
extra holding time is exactly the cost the Phase 4 scale-down study measures.
Unlike `load_spread.py`, it changes the cluster, and restores it afterwards.

### Lines 1–12: docstring

```python
"""What happens to in-flight requests when the Deployment scales down?

Starts 6 long requests spread over the pods, scales 3 -> 1 while they run,
prints what Prometheus reports during the drain (pods holding resources vs
Deployment status), then which requests completed or broke.
Reproduces the Stage 2 "scale-down aborts / drains" finding in NOTES.md.

Usage (cluster up):
  uv run python scripts/stage2/scaledown_inflight.py                            # drain (base config)
  uv run python scripts/stage2/scaledown_inflight.py request_action.policy=abort   # compare: abort
Arguments are config overrides (like --set). The cluster is restored to the base config afterwards.
"""
```

### Lines 14–28: imports and settings

```python
import asyncio
import sys
import time

from pas.backends import get_backend
from pas.client import no_reuse_client, stream_completion
from pas.config import load_config, server_url
from pas.deploy.monitoring import replica_queries
from pas.deploy.ops import measurement_session, prepare_replicas, scale
from pas.prom import Prometheus
from pas.results import require_ac_power

N, TOKENS = 6, 400
START, END = 3, 1        # replicas before / after the scale-down
SCALE_AT_S = 4           # seconds after the requests start
```

400 tokens take far longer than 4 s on this laptop, so every request is still
running when the scale-down happens.

### Lines 31–40: setup and deploy

```python
async def main() -> None:
    cfg = load_config(sets=sys.argv[1:])
    require_ac_power(cfg)
    backend = get_backend(cfg)
    prom = Prometheus(cfg)
    q = replica_queries(cfg)
    url = server_url(cfg, "cluster")

    print(f"deploying {START} replicas (request_action={cfg.request_action.policy}); waiting until ready and scraped")
    prepare_replicas(cfg, START)
```

- `require_ac_power`: refuses to run on battery.
- `prepare_replicas` applies the config (so `request_action.policy=abort`
  really removes the preStop hook), scales to 3, and waits until Prometheus
  scrapes every pod and all are idle. Without it, the abort comparison would
  silently run against the drain deployment.
- `replica_queries` is the single home of the replica-count PromQL, shared
  with the dashboard.

### Lines 42–56: start requests, then scale down under them

```python
    t0 = time.perf_counter()
    async with no_reuse_client(cfg.experiment.request_timeout_s) as client:   # new connection per request: spread over the pods
        tasks = [asyncio.create_task(stream_completion(client, url, backend, f"Request {i}: a long story.", TOKENS))
                 for i in range(N)]
        await asyncio.sleep(SCALE_AT_S)
        print(f"t={time.perf_counter() - t0:.1f}s scaling {START} -> {END} with {N} requests in flight "
              f"(request_action={cfg.request_action.policy})")
        scale(cfg, END)
        for _ in range(3):
            await asyncio.sleep(3)
            print(f"t={time.perf_counter() - t0:.0f}s"
                  f"  holding resources={prom.query_scalar(q['holding'])}"
                  f"  draining={prom.query_scalar(q['draining'])}"
                  f"  deployment status.replicas={prom.query_scalar(q['deployment_counted'])}")
        results = await asyncio.gather(*tasks)
```

- `create_task` starts the requests in the background, so the script can
  scale and print while they run; `gather` collects them at the end.
- Which pods Kubernetes removes is its choice, not ours (the ReplicaSet picks
  the victims). Victim selection is one of the research questions for later.
- The printout contrasts `holding` with `deployment_counted`. Deployment
  status stops counting a pod as soon as it starts terminating, while a
  draining pod still holds its CPUs; during a drain they read 3 vs 1
  (NOTES.md, Stage 2 review). Cost must be measured from `holding`.
- Values printed 3 s after the scale may still be stale by one scrape.

### Lines 58–67: report, and restore the cluster

```python
    for i, r in enumerate(results):
        if r.ok and r.completion_tokens == TOKENS:
            print(f"  req {i}: COMPLETED {TOKENS} tokens, e2e {r.e2e_s:.1f}s")
        else:
            print(f"  req {i}: BROKEN after {len(r.chunk_times_s)}/{TOKENS} tokens, e2e {r.e2e_s or 0:.1f}s, "
                  f"err={r.error}")


with measurement_session():
    asyncio.run(main())
```

- A broken request reports how many tokens arrived and when it failed. In
  abort mode the e2e is about 34 s: 4 s, plus the 30 s grace period before the
  SIGKILL, because llama.cpp freezes rather than exits on SIGTERM.
- `measurement_session` restores the base config in a `finally`, so even a
  crash leaves no extra replicas holding CPUs or an abort deployment behind.

## `scripts/docs_sync.py`

**What it's for.** `tests/test_docs_walkthrough.py` fails whenever a code
change makes the walkthrough stale. This tool does the mechanical half of the
fix: it renumbers the `### Lines A–B` headings, and names each chunk whose
code no longer matches so you can update it by hand. Run it after every code
change (step 2 in CLAUDE.md, "After changing code").

### Lines 1–14: docstring

```python
"""Keep docs/walkthrough/ in step with the code after you edit a file.

What it does, for every "## `path`" section of every walkthrough page:
  1. Matches each chunk's code block, line by line, against the source file.
  2. Where everything matches, rewrites the `### Lines A–B` heading numbers
     (they shift whenever lines are added or removed above them).
  3. Where a code block no longer matches the file, it changes nothing in
     that section and prints the first line that differs. Then you update
     that code block and its explanation by hand, and run it again.

Usage:  uv run python scripts/docs_sync.py [PAGE ...]   (then: uv run pytest -q tests/test_docs_walkthrough.py)
        PAGE = page file names (e.g. 03-cli-and-cluster.md) to limit it to those pages,
        so several people (or agents) can each keep their own pages in sync at once.
"""
```

The tool never rewrites code blocks itself: a changed line usually needs a
changed explanation too, and only a person can write that.

### Lines 16–25: page structure as regular expressions

```python
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs" / "walkthrough"
SECTION = re.compile(r"^## `([^`]+)`\s*$", re.MULTILINE)
CHUNK = re.compile(r"^### Lines? (\d+)(?:[–-](\d+))?(\b.*)$", re.MULTILINE)   # "Lines A–B" or "Line A"
ANY_HEADING = re.compile(r"^### ", re.MULTILINE)
CODE = re.compile(r"^```[^\n]*\n(.*?)^```\s*$", re.MULTILINE | re.DOTALL)
```

- `SECTION` and `CODE` are the same patterns the test uses, so the tool and
  the test agree on what a section and a code block are.
- `CHUNK` group 3 captures the rest of the heading (": title"), which is kept
  as it is when the numbers are rewritten. It accepts a hyphen or an en dash.
- `ROOT` comes from the script's own location, so it works from any directory.

### Lines 28–47: match a section's code against its file

```python
def sync_section(rel: str, text: str) -> tuple[str, str | None]:
    """Return (section text with corrected headings, problem message or None)."""
    if not (ROOT / rel).exists():
        return text, f"{rel}: the walkthrough has a section for this file, but the file doesn't exist (renamed or deleted?)"
    source = (ROOT / rel).read_text().splitlines()
    pos = 0            # index into `source` where the next chunk's code must start matching
    out, last = [], 0
    for h in CHUNK.finditer(text):
        nxt = ANY_HEADING.search(text, h.end())   # a chunk ends at the next ### heading of any kind
        body_end = nxt.start() if nxt else len(text)
        shown = [ln.rstrip() for blk in CODE.findall(text[h.end():body_end]) for ln in blk.splitlines() if ln.strip()]
        first = None
        for want in shown:
            while pos < len(source) and not source[pos].strip():
                pos += 1   # skip blank source lines: blank lines are ignored everywhere
            if pos >= len(source) or source[pos].rstrip() != want:
                got = source[pos].rstrip() if pos < len(source) else "<end of file>"
                return text, f"{rel}, chunk '{h.group(0)}': docs show {want!r}, code has {got!r} (line {pos + 1})"
            first = pos if first is None else first
            pos += 1
```

- One cursor `pos` walks the source file once, in step with the chunks, so
  each chunk's real line range falls out of the walk: `first` is where its
  code starts, `pos` where it ends.
- On the first mismatch it returns the section unchanged. Renumbering past a
  mismatch would only produce wrong numbers.
- A section for a file that no longer exists (renamed or deleted) is reported
  as a problem instead of crashing the script.

### Lines 48–58: rewrite the headings

```python
        if first is None:
            continue   # chunk without code: leave its heading alone
        out.append(text[last:h.start()])
        numbers = f"Line {first + 1}" if first + 1 == pos else f"Lines {first + 1}–{pos}"
        out.append(f"### {numbers}{h.group(3)}")
        last = h.end()
    out.append(text[last:])
    rest = [n + 1 for n in range(pos, len(source)) if source[n].strip()]
    if rest:
        return text, f"{rel}: lines {rest[0]}–{rest[-1]} at the end of the file are not in the walkthrough yet"
    return "".join(out), None
```

- The section is rebuilt from slices: unchanged text between headings, plus
  each heading with new numbers. Everything else stays byte for byte.
- `rest` catches code added at the end of a file, which no chunk shows yet.

### Lines 61–87: every page, every section

```python
def main(pages: list[str]) -> int:
    problems = []
    for md in sorted(DOCS.glob("*.md")):
        if pages and md.name not in pages:
            continue
        text = md.read_text()
        heads = list(SECTION.finditer(text))
        parts, last = [], 0
        for i, h in enumerate(heads):
            end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
            new, problem = sync_section(h.group(1), text[h.end():end])
            parts += [text[last:h.end()], new]
            last = end
            if problem:
                problems.append(problem)
        parts.append(text[last:])
        new_text = "".join(parts)
        if new_text != text:
            md.write_text(new_text)
            print(f"renumbered headings in {md.relative_to(ROOT)}")
    for p in problems:
        print("UPDATE BY HAND:", p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
```

- A section runs from its `## path` heading to the next one, so a page can
  hold several files.
- A page is written only if something changed, and the exit code is 1 while
  any chunk needs a hand update, so the tool can gate a script.
- It does not notice a file with no section at all; the test does.
