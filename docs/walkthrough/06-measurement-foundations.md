# Measurement foundations: statistics, results folders, prompts, load generation, the profile file

This page covers the Stage 3 building blocks that every measurement stands on. They do not talk to Kubernetes; they decide *how* numbers are produced, saved and summarized. Read them in this order: `src/pas/stats.py` (how a list of measurements becomes count, mean, spread and percentiles), `src/pas/results.py` (the results folder every run writes, with the config and the machine state needed to trust it), `src/pas/prompts.py` (prompts with an exact number of tokens, all different from each other), `src/pas/loadgen.py` (closed-loop and open-loop load, one record per request) and finally `src/pas/profiling/store.py` (the committed YAML profile file the profilers write their summaries into). The two profilers that use all of this, `src/pas/profiling/startup.py` and `src/pas/profiling/capacity.py`, are explained on their own page.

## `src/pas/stats.py`

**What this file is for.** It turns a list of measured values (TTFT of every request, duration of every startup phase, ...) into a small summary: how many values (`n`), their mean, their spread (standard deviation, min, max) and their percentiles (p10, p50, p90, p95, p99). It also formats such a summary as one short line for printed tables. It is the project's answer to "never report one run": nothing is ever reported as a single number.

**Where it fits.** `src/pas/loadgen.py` calls `summarize` in `step_summary` for the TTFT, TPOT, end-to-end and lag distributions of each load step. `src/pas/profiling/startup.py` calls `summarize` for every startup phase over all valid runs and `fmt_summary` to print the phase table. In Stage 4, `src/pas/trace.py` uses `summarize` to describe a trace window (token lengths, inter-arrival spread), and `src/pas/replay.py` and `src/pas/cli.py` (`pas trace stats`) print with `fmt_summary`. The summaries end up in `summary.json` / `steps.jsonl` in the results folder and in the profile file (`profiles/<hardware>/<model>.yaml`), which is why that file has `n`, `mean`, `std`, `min`, `p10` ... `max` under every phase. `tests/test_stage3.py` checks `percentile` and `summarize` directly.

### Lines 1–7: module docstring: the "never one run" rule

```python
"""Summary statistics used by every measurement.

One rule for the whole project: never report a single run. Every measured
quantity is summarized as count, mean, spread and percentiles. p50 is the
median ("typical"), p95/p99 are the tail ("the slow 5% / 1%"), which is what
SLOs are written against.
"""
```

- The docstring states the project-wide rule from `CLAUDE.md` ("repeat measurements and report spread"): one run tells you nothing about how much the next run would differ. NOTES.md has the evidence: early single startup measurements on this laptop varied about 3x, and one smoke test was 3x slower only because the laptop was on battery.
- *Percentiles.* The p-th percentile is the value below which p% of the measurements fall. p50 is the median: half the requests were faster, half slower. It is a better "typical" value than the mean, because one very slow request pulls the mean up but barely moves the median.
- *Why SLOs use the tail.* An SLO (service level objective) such as "p95 TTFT ≤ 2 s" promises that 95% of requests see their first token within 2 s. Users notice the slow requests, and with many requests per user session, almost every user eventually hits the slow 5%. A mean can look fine while the tail is terrible, for example when a queue builds up for a few seconds. That is why the capacity profiler judges SLOs on p95 (`_meets_slo` in `capacity.py`), not on means.

### Lines 9–12: imports

```python
from __future__ import annotations

import math
from collections.abc import Iterable
```

- `from __future__ import annotations`: annotations are stored as strings and not evaluated at import time; used in every module of the project for consistency and cheap imports.
- `import math`: for `floor`, `ceil` and `sqrt`.
- `from collections.abc import Iterable`: the type of "anything you can loop over once" (a list, a generator expression, ...). `summarize` accepts an `Iterable`, so callers can pass `r["ttft_s"] for r in ok` directly without building a list first.

### Lines 15–20: `percentile`: signature and definition

```python
def percentile(sorted_values: list[float], p: float) -> float:
    """p-th percentile (0-100) of an already sorted list, interpolating linearly between neighbours.

    Same definition as numpy's default ("linear"): with 10 values, p50 lies
    halfway between the 5th and 6th smallest.
    """
```

- `def percentile(sorted_values: list[float], p: float) -> float:` takes a list that is *already sorted* (sorting is the caller's job, so `summarize` sorts once and asks for five percentiles) and `p` from 0 to 100.
- The docstring says which percentile definition is used. There are several (numpy alone has a dozen methods); they differ for small samples. This one is numpy's default `"linear"`: treat the sorted values as points at positions 0, 1, ..., n-1 and draw straight lines between them. With 10 values, p50 sits at position 4.5, halfway between the 5th and 6th smallest value.

### Lines 21–25: `percentile`: linear interpolation

```python
    if not sorted_values:
        raise ValueError("percentile of an empty list")
    k = (len(sorted_values) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo)
```

- `if not sorted_values: raise ValueError(...)`: the percentile of nothing is undefined; failing loudly is better than returning 0, which would look like a perfect latency. (`summarize` never calls it with an empty list; it returns `{"n": 0}` first.)
- `k = (len(sorted_values) - 1) * p / 100` is the fractional position of the p-th percentile. For n = 4 values (positions 0..3) and p = 50, `k = 3 * 0.5 = 1.5`.
- `lo, hi = math.floor(k), math.ceil(k)`: the two neighbouring whole positions (1 and 2 in the example). If `k` is already a whole number, `lo == hi`.
- The `return` line starts at the lower neighbour and moves the fraction `k - lo` of the way to the upper one: `v[1] + (v[2] - v[1]) * 0.5`. For `[1, 2, 3, 4]` that gives 2.5, the value `tests/test_stage3.py` checks. When `lo == hi` the second term is 0 and the result is exactly `v[lo]`.
- Concept, *tails need many samples*: with 30 requests (the `min_requests_per_step` default), p95 sits at position 27.55, so only one or two measurements lie above it. One unlucky request moves it a lot. With 4 requests, "p95" is basically the maximum. That is why load steps have a minimum request count and steps that missed it are flagged `low_count` in `capacity.py`.

### Lines 28–32: `summarize`: filter, sort, handle "no data"

```python
def summarize(values: Iterable[float]) -> dict[str, float]:
    """n, mean, std, min, p10, p50, p90, p95, p99, max of the non-None values ({"n": 0} if none)."""
    v = sorted(x for x in values if x is not None)
    if not v:
        return {"n": 0}
```

- `def summarize(values: Iterable[float]) -> dict[str, float]:` returns a dict, so the summary can be written straight to JSON or YAML.
- The docstring lists the keys in order. `{"n": 0}` is the shape for "nothing to summarize".
- `v = sorted(x for x in values if x is not None)`: drops missing values and sorts. `None` appears legitimately: a failed request has no TTFT, a one-token answer has no TPOT, closed-loop records have no `lag_s`. The test `x is not None` (instead of `if x`) matters: a real value of `0.0` must be kept.
- `if not v: return {"n": 0}`: an empty sample gets a summary that says so, instead of crashing or inventing numbers. Callers check `n` (see `fmt_summary` below).

### Lines 33–39: `summarize`: mean, sample standard deviation, percentiles

```python
    mean = sum(v) / len(v)
    # Sample standard deviation (divides by n-1): the usual estimate from a sample.
    std = math.sqrt(sum((x - mean) ** 2 for x in v) / (len(v) - 1)) if len(v) > 1 else 0.0
    out = {"n": len(v), "mean": mean, "std": std, "min": v[0]}
    out.update({f"p{p}": percentile(v, p) for p in (10, 50, 90, 95, 99)})
    out["max"] = v[-1]
    return out
```

- `mean = sum(v) / len(v)`: the arithmetic average.
- The comment and the `std` line compute the *sample standard deviation*: the typical distance of a value from the mean. It divides the summed squared distances by `n - 1`, not `n` (Bessel's correction). Reason: the distances are measured from the sample's own mean, which sits closer to the sample's values than the true mean does, so dividing by `n` would underestimate the spread, noticeably for small samples like 5 startup runs. numpy's `std` divides by `n` unless you pass `ddof=1`; Python's `statistics.stdev` divides by `n - 1`, like this line.
- `... if len(v) > 1 else 0.0`: with one value, `n - 1 = 0` and the formula would divide by zero. One value has no measurable spread; `0.0` is a convention here, and `n = 1` in the same dict tells the reader not to trust it.
- `out = {"n": len(v), "mean": mean, "std": std, "min": v[0]}`: the list is sorted, so the minimum is the first element.
- `out.update({f"p{p}": percentile(v, p) for p in (10, 50, 90, 95, 99)})`: a dict comprehension that adds `p10`, `p50`, `p90`, `p95`, `p99`. p10/p90 describe the "normal" range; p95/p99 are the tail that SLOs care about.
- `out["max"] = v[-1]`: the last element of the sorted list. Added last so the dict reads small to large (insertion order is kept by Python dicts, by `json.dumps` and by `yaml.safe_dump(sort_keys=False)`).
- `return out`.

### Lines 42–44: `_num`: format one number for humans

```python
def _num(x: float) -> str:
    """3 significant digits, but never scientific notation for large values (2500, not 2.5e+03)."""
    return f"{x:.0f}" if abs(x) >= 100 else f"{x:.3g}"
```

- `_num(x)` turns one number into a short, readable string. The leading underscore marks it as private to this file (only `fmt_summary` uses it).
- `f"{x:.3g}"`: `.3g` means "3 significant digits, in the shorter of fixed or scientific notation". That is good for small values (`1.23`, `0.0456`), but for 1000 or more it switches to scientific notation: a TTFT of 2.5 s shown in ms would print as `2.5e+03`. Correct, but hard to read in a table.
- `f"{x:.0f}" if abs(x) >= 100 else ...`: so values of 100 or more (positive or negative, hence `abs`) are printed as plain whole numbers with no decimals (`.0f`), e.g. `2500`. At that size a decimal place adds nothing a human needs.

### Lines 47–52: `fmt_summary`: one printable line

```python
def fmt_summary(s: dict[str, float], scale: float = 1.0, unit: str = "s") -> str:
    """'p50 1.23s  [p10 1.1 .. p90 1.5]  n=10' for printing tables."""
    if not s.get("n"):
        return "n=0"
    return (f"p50 {_num(s['p50'] * scale)}{unit}  [p10 {_num(s['p10'] * scale)} .. p90 {_num(s['p90'] * scale)}]"
            f"  n={s['n']}")
```

- `def fmt_summary(s, scale=1.0, unit="s") -> str:` formats a summary from `summarize`. `scale` and `unit` convert for display, e.g. `fmt_summary(s, 1000, "ms")` in `startup.py` prints seconds as milliseconds.
- `if not s.get("n"): return "n=0"`: `.get` returns `None` for a missing key, and `not 0` is also true, so both "no key" and "zero values" print `n=0` instead of raising `KeyError` on `s['p50']`.
- The `return` builds `p50 1.23s  [p10 1.1 .. p90 1.5]  n=10`: the median as the headline, the p10..p90 range as the spread, and the count so the reader knows how much evidence there is. The two f-strings next to each other inside parentheses are joined into one string by Python (implicit concatenation).
- Each number goes through `_num` after scaling, so a 2.6 s median shown in ms prints as `2600ms`, never `2.6e+03ms` (`tests/test_stage3.py` checks this).

### Design notes

- One summary shape (`n, mean, std, min, p10, p50, p90, p95, p99, max`) is used for every quantity in the project, so profiles, `summary.json` files and later analysis code all read the same keys.
- Percentiles and std are computed by hand instead of with numpy to keep the dependency list short; `tests/test_stage3.py` pins the definition (numpy-compatible linear interpolation) so it cannot drift.
- Honest limit: a summary of 5 runs has wide uncertainty. `std` describes the spread of the values, not how well we know the mean or the p95. For tail percentiles on few samples, look at `n` before believing the number.

## `src/pas/results.py`

**What this file is for.** Every measurement run gets its own new folder under `results/`, containing the fully resolved config, a snapshot of the machine and code state (git commit, power source, CPU, Docker version, model file hash, ...) and the raw measurements. It also holds the "plugged in?" check that refuses to measure on battery, and a cached SHA-256 of the model file.

**Where it fits.** `src/pas/profiling/startup.py`, `src/pas/profiling/capacity.py` and (Stage 4) `src/pas/replay.py` all call `require_ac_power(cfg)` first and then create `RunDir(cfg, "startup")` / `RunDir(cfg, "capacity")` / `RunDir(cfg, "replay")`, writing `runs.jsonl`, `requests.jsonl`, `steps.jsonl`, `summary.json` (and for a replay `trace_window.json`, `slo.json`, `session_check.json`) into it. It uses `REPO_ROOT`, `Config` and `dump_config` from `src/pas/config.py` and `PasError` and `run` from `src/pas/util.py`. `tests/test_stage3.py` tests the never-overwrite rule, the battery refusal and the `git_dirty` exclusion of `profiles/`. The `source` field written by `src/pas/profiling/store.py` points back to these folders.

### Lines 1–10: module docstring: the results folder layout

```python
"""Results folders: every measurement is saved with everything needed to reproduce and trust it.

Layout of one run:  results/<YYYYmmdd-HHMMSS>_<kind>_<experiment name>/
  config.yaml         the fully resolved config (base + overrides)
  environment.json    machine state: git commit, power source, CPU, versions, ...
  *.jsonl / *.json    the measurements themselves (one JSON object per line in .jsonl)

Folders are never reused or overwritten: a name that already exists gets a
numeric suffix.
"""
```

- One run lives in `results/<YYYYmmdd-HHMMSS>_<kind>_<experiment name>/`, for example `results/20261008-102002_startup_trial`. The timestamp first means folders sort chronologically in `ls`; `kind` is `startup`, `capacity` or `replay`; the experiment name comes from `experiment.name` in the config (`default` in `configs/base.yaml`).
- `config.yaml` is the *resolved* config (base file plus every `--set` override), so a result can be reproduced without remembering the command line (`CLAUDE.md`: "save the resolved config with every result").
- `environment.json` records the machine and code state, because the same config on a throttled or busy machine gives different numbers.
- `.jsonl` is *JSON Lines*: one complete JSON object per line. Unlike one big JSON array, a file can be appended to one record at a time and read back line by line, and a crash leaves every line written so far intact.
- "never reused or overwritten": a measurement is evidence; overwriting it silently would destroy the evidence a NOTES.md entry refers to.

### Lines 12–23: imports

```python
from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
from datetime import UTC, datetime
from pathlib import Path

from pas.config import REPO_ROOT, Config, dump_config
from pas.util import PasError, run
```

- `hashlib`: SHA-256 of the model file. `json`: writing `.json` / `.jsonl`. `os`: CPU count and load average. `platform`: hostname, kernel, CPU name fallback. `shutil`: `shutil.which` to check whether a program (`powershell.exe`, `docker`) is installed. There is no `import subprocess`: every external command (PowerShell, git, docker) goes through `pas.util.run`, as `CLAUDE.md` requires.
- `from datetime import UTC, datetime`: `datetime.now()` gives local time (used for the folder name, which a human reads); `datetime.now(UTC)` gives an unambiguous UTC time for `environment.json`. `UTC` is a Python 3.11+ alias of `timezone.utc`.
- `from pathlib import Path`: path objects (`/` joins paths, `.exists()`, `.write_text()`).
- `from pas.config import REPO_ROOT, Config, dump_config`: `REPO_ROOT` makes `results/` relative to the repository, not to the current directory; `dump_config` turns the config into YAML.
- `from pas.util import PasError, run`: the project's user-facing error and its command runner.

### Lines 26–39: `RunDir.__init__`: create a fresh folder and save config + environment

```python
class RunDir:
    """One experiment's output folder."""

    def __init__(self, cfg: Config, kind: str):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = REPO_ROOT / cfg.experiment.results_dir / f"{stamp}_{kind}_{cfg.experiment.name}"
        path, n = base, 1
        while path.exists():   # two runs in the same second: never overwrite, add a suffix
            n += 1
            path = base.with_name(f"{base.name}-{n}")
        path.mkdir(parents=True)
        self.path = path
        (path / "config.yaml").write_text(dump_config(cfg))
        self.write_json("environment.json", environment_snapshot(cfg))
```

- `class RunDir:` one object per experiment run; the profilers keep it as `out` and write files through it.
- `stamp = datetime.now().strftime("%Y%m%d-%H%M%S")`: local time to the second, e.g. `20261008-102002`.
- `base = REPO_ROOT / cfg.experiment.results_dir / f"{stamp}_{kind}_{cfg.experiment.name}"`: the intended folder. `results_dir` defaults to `results` in `configs/base.yaml`.
- `path, n = base, 1` and the `while path.exists():` loop: if two runs start within the same second (a test does exactly that), the second gets `...-2`, a third `...-3`. `base.with_name(...)` keeps the parent directory and replaces only the last path component.
- `path.mkdir(parents=True)`: creates `results/` too if needed. No `exist_ok=True` on purpose: if the folder appeared between the check and the `mkdir`, this raises instead of writing into someone else's folder.
- `self.path = path`: callers use `out.path` to print where results go and to read `runs.jsonl` back.
- `(path / "config.yaml").write_text(dump_config(cfg))`: the resolved config, written *before* any measurement, so even a run that crashes in its first second documents what it was trying to do.
- `self.write_json("environment.json", environment_snapshot(cfg))`: the machine state at the start of the run (function explained below).

### Lines 41–49: `write_json` and `append_jsonl`

```python
    def write_json(self, name: str, obj) -> Path:
        p = self.path / name
        p.write_text(json.dumps(obj, indent=2, default=str) + "\n")
        return p

    def append_jsonl(self, name: str, obj) -> None:
        """Append one record as a line. Written as we go, so a crash keeps everything measured so far."""
        with open(self.path / name, "a") as f:
            f.write(json.dumps(obj, default=str) + "\n")
```

- `write_json(name, obj)` writes one JSON document (used for `environment.json` and `summary.json`). `indent=2` makes it readable by humans; `default=str` tells `json.dumps` to convert anything it cannot serialize (a `Path`, a `datetime`) with `str()` instead of raising `TypeError`. The trailing `"\n"` keeps the file a proper text file. It returns the path, for callers that want to print it.
- `append_jsonl(name, obj)` adds one record as one line. `open(..., "a")` opens in *append* mode: new data goes to the end, nothing existing is touched, and the file is created if missing.
- The file is opened and closed for every record. Closing hands the data to the operating system, so if the Python process crashes or is interrupted after 200 of 300 requests, those 200 lines are already in the file (the docstring's "written as we go"). `startup.py` even reads `runs.jsonl` back at the end to compute the summary, so the file, not a Python list, is the source of truth. Opening a file per record costs microseconds, nothing compared with a request that takes seconds.
- No `indent` here: a JSON Lines record must fit on one line.

### Lines 52–58: `power_source`: docstring

```python
def power_source() -> str:
    """'ac', 'battery' or 'unknown'.

    On WSL2 the battery belongs to Windows, so ask Windows (Win32_Battery:
    BatteryStatus 1 = discharging, 2 = on AC). On plain Linux, read
    /sys/class/power_supply. A desktop or server without a battery is 'ac'.
    """
```

- Returns `'ac'`, `'battery'` or `'unknown'`.
- Why it exists (NOTES.md, 2026-10-04 "smoke test x5 on battery"): on battery the laptop's CPU is throttled to save power, and TTFT was about 3x worse and TPOT 1.5x worse than on AC. A measurement taken on battery is not comparable with one taken on AC, so the power source is recorded with every run and, by default, battery runs are refused.
- *WSL2*: this project runs inside WSL2, a Linux virtual machine on Windows. The Linux side cannot see the battery; Windows owns it. So the function asks Windows through PowerShell. `Win32_Battery.BatteryStatus` is a Windows management (WMI/CIM) property; 1 means discharging (on battery) and 2 means on AC.
- On plain Linux the kernel exposes power supplies under `/sys/class/power_supply/`; a desktop or server with no battery is reported as `'ac'`.

### Lines 59–68: `power_source`: asking Windows, else Linux sysfs

```python
    if shutil.which("powershell.exe"):
        out = run(["powershell.exe", "-NoProfile", "-Command", "(Get-CimInstance Win32_Battery).BatteryStatus"],
                  echo=False, capture=True, check=False).stdout.strip()
        if out == "":
            return "ac"   # no battery reported
        return {"1": "battery", "2": "ac"}.get(out, "unknown")
    supplies = list(Path("/sys/class/power_supply").glob("*/online"))
    if not supplies:
        return "ac"
    return "ac" if any(p.read_text().strip() == "1" for p in supplies) else "battery"
```

- `if shutil.which("powershell.exe"):` WSL makes Windows programs callable from Linux, and `which` finds them on `PATH`. If PowerShell is there, we are on WSL and Windows knows the battery state.
- `run([... "(Get-CimInstance Win32_Battery).BatteryStatus"], echo=False, capture=True, check=False)`: runs PowerShell without loading the user's profile (`-NoProfile`, faster and predictable), captures the output instead of printing it, and does not raise if it fails (`check=False`). `.stdout.strip()` removes the trailing newline.
- `if out == "": return "ac"`: a machine without a battery returns nothing.
- `return {"1": "battery", "2": "ac"}.get(out, "unknown")`: a small lookup table. Any other answer (other WMI status codes such as "fully charged", two batteries printing two lines, or an error message) becomes `'unknown'`. Note that `require_ac_power` only refuses `'battery'`, so `'unknown'` is let through with a printed warning and recorded in `environment.json`.
- `supplies = list(Path("/sys/class/power_supply").glob("*/online"))`: on Linux, each power adapter has a file `online` containing `1` (connected) or `0`. Batteries usually have a `status` file instead, so this finds the adapters.
- `if not supplies: return "ac"`: no adapters listed means a machine without power management, i.e. mains powered.
- The last line: `'ac'` if any adapter reports `1`, otherwise `'battery'`. `any(...)` stops at the first `True`.

### Lines 71–80: `require_ac_power`: refuse to measure on battery

```python
def require_ac_power(cfg: Config) -> str:
    """Raise PasError on battery if the config requires AC power. Returns the power source."""
    source = power_source()
    if source == "unknown":
        print("warning: could not tell whether the machine is on battery; recorded as 'unknown'")
    if source == "battery" and cfg.experiment.require_ac_power:
        raise PasError("on battery power: the CPU is throttled and results would not be comparable.\n"
                       "plug in (and set Windows power mode to 'Best performance'), "
                       "or override with --set experiment.require_ac_power=false")
    return source
```

- `source = power_source()` checks the power state now.
- `if source == "unknown": print("warning: ...")`: when the power state cannot be determined, the run is not refused (it might be a perfectly fine machine with an unusual battery report), but the user is told on screen, so a surprising result can be traced back to a possibly throttled CPU.
- `if source == "battery" and cfg.experiment.require_ac_power:` refuses only if we know we are on battery *and* the config demands AC (`experiment.require_ac_power: true` in `configs/base.yaml`).
- `raise PasError(...)`: a clean message (no traceback) that says why (throttled CPU, incomparable results), how to fix it (plug in, Windows power mode "Best performance", the `CLAUDE.md` measurement hygiene rule) and how to override it on purpose (`--set experiment.require_ac_power=false`, e.g. to measure the battery effect itself).
- `return source`: the caller prints it (`power=ac` in the profilers' first line), so the condition of every run is visible on screen as well as in `environment.json`.

### Lines 83–97: `file_sha256`: a cached fingerprint of the model file

```python
def file_sha256(path: Path) -> str:
    """SHA-256 of a file, cached next to it (keyed by size and mtime) because hashing 500 MB takes a moment."""
    st = path.stat()
    cache = path.with_name(path.name + ".sha256")
    key = f"{st.st_size}:{st.st_mtime_ns}"
    if cache.exists():
        cached_key, _, digest = cache.read_text().strip().partition(" ")
        if cached_key == key:
            return digest
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    cache.write_text(f"{key} {h.hexdigest()}\n")
    return h.hexdigest()
```

- A *SHA-256 hash* is a 64-hex-character fingerprint of a file's bytes. Any change to the file, even one bit, gives a completely different hash. Recording it proves which exact model weights a result was measured with (NOTES.md records the model's hash and checks it against Hugging Face's).
- Hashing the ~500 MB model reads the whole file and takes seconds, on every run. So the result is cached in a small file next to the model.
- `st = path.stat()`: file metadata (size, modification time) without reading the content.
- `cache = path.with_name(path.name + ".sha256")`: e.g. `model.gguf.sha256` in the same directory.
- `key = f"{st.st_size}:{st.st_mtime_ns}"`: size plus modification time in nanoseconds. If the file is replaced or edited, at least one of them changes, and the cached hash is ignored. This is the same trick `make` and many build tools use: cheap metadata stands in for an expensive content check.
- `cache.read_text().strip().partition(" ")`: the cache file holds `<key> <digest>`. `partition(" ")` splits at the first space into (before, the space, after); `_` throws the separator away.
- `if cached_key == key: return digest`: a cache hit, no hashing.
- Otherwise `h = hashlib.sha256()` starts a hash, and the file is read in binary mode (`"rb"`) in blocks of `1 << 20` bytes (1 MiB; `<<` shifts bits left, so `1 << 20 = 2**20`). This way memory use stays at 1 MiB instead of loading 500 MB at once.
- `iter(lambda: f.read(1 << 20), b"")` is the two-argument form of `iter`: call the function again and again, and stop when it returns the *sentinel* `b""` (empty bytes, which is what `read` returns at end of file).
- `h.update(block)` feeds each block into the hash; the result is the same as hashing the whole file at once.
- `cache.write_text(f"{key} {h.hexdigest()}\n")` saves the cache; `return h.hexdigest()` returns the hex string.
- Limit: a file changed in a way that keeps the exact size and mtime (only possible deliberately) would fool the cache. That is acceptable for catching accidents, which is the goal.

### Lines 100–101: `_git`: run a git command in the repository

```python
def _git(*args: str) -> str:
    return run(["git", "-C", str(REPO_ROOT), *args], echo=False, capture=True, check=False).stdout.strip()
```

- `git -C <dir>` runs git as if started in `<dir>`, so it works from any current directory.
- It goes through `pas.util.run`, the project's one command runner (`CLAUDE.md`: shell commands go through `pas.util.run`). `echo=False`: do not print the command; `capture=True`: collect its output as a string instead of showing it; `.stdout.strip()` returns that output without the trailing newline.
- `check=False`: if git fails (e.g. not a repository), the result is just an empty string in `environment.json`, not a crash of the measurement.
- Being a separate small function lets `tests/test_stage3.py` replace `_git` with a fake.

### Lines 104–110: `environment_snapshot`: CPU, memory, model path

```python
def environment_snapshot(cfg: Config) -> dict:
    """Everything about the machine and code that could change a measurement."""
    cpu_model = next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                      if line.startswith("model name")), platform.processor())
    mem_kb = next(int(line.split()[1]) for line in Path("/proc/meminfo").read_text().splitlines()
                  if line.startswith("MemTotal"))
    model = cfg.model.local_path
```

- The docstring: "everything about the machine and code that could change a measurement".
- `cpu_model = next((... for line in ... if line.startswith("model name")), platform.processor())`: `/proc/cpuinfo` is a Linux text file with one block per CPU core; the first `model name : ...` line holds the CPU name. `line.split(":", 1)[1].strip()` takes the text after the first colon. `next(generator, default)` returns the first match, or the default if there is none (`platform.processor()`, which is often empty on Linux).
- `mem_kb = next(int(line.split()[1]) for line in /proc/meminfo ... if line.startswith("MemTotal"))`: the line looks like `MemTotal: 16318044 kB`; `split()` splits on whitespace and `[1]` is the number. No default here: every Linux has this line.
- `model = cfg.model.local_path`: path of the model file on this machine (from the config).

### Lines 111–124: `environment_snapshot`: time, git state, power, machine

```python
    return {
        "time_utc": datetime.now(UTC).isoformat(),
        "git_commit": _git("rev-parse", "HEAD"),
        # Uncommitted changes mean the commit alone does not reproduce this run.
        # profiles/ is measurement output, not code, so it doesn't count.
        "git_dirty": any(not line[3:].startswith(f"{cfg.profiling.profiles_dir}/")
                         for line in _git("status", "--porcelain").splitlines()),
        "power_source": power_source(),
        "hostname": platform.node(),
        "kernel": platform.release(),
        "cpu_model": cpu_model,
        "cpu_count": os.cpu_count(),
        "mem_total_gib": round(mem_kb / 2**20, 1),
        "load_avg_1m": os.getloadavg()[0],   # >0 before we start = something else is using the CPU
```

- `"time_utc": datetime.now(UTC).isoformat()`: when the run started, in UTC so it is unambiguous across time zones.
- `"git_commit": _git("rev-parse", "HEAD")`: the exact commit of the code that produced the result.
- `"git_dirty"`: true if there are uncommitted changes, because then the commit alone does not reproduce the run (the comment). `git status --porcelain` prints one line per changed file in a stable, machine-readable format: two status characters, a space, then the path (e.g. ` M src/pas/cli.py` or `?? profiles/laptop-cpu/x.yaml`). So `line[3:]` is the path.
- `not line[3:].startswith(f"{cfg.profiling.profiles_dir}/")`: files under `profiles/` do not count. The profilers themselves write `profiles/<hardware>/<model>.yaml` at the end of every run (`store.py`), so without this exclusion every run after the first would be marked dirty, and the flag would mean nothing. `profiles/` is measurement output, not code. `any(...)` is true if at least one other file is changed. `tests/test_stage3.py` checks both cases.
- `"power_source": power_source()`: recorded even when the check was overridden.
- `"hostname"`, `"kernel"` (`platform.release()`, e.g. the WSL2 kernel version), `"cpu_model"`, `"cpu_count"` (logical CPUs visible to Linux): the hardware identity.
- `"mem_total_gib": round(mem_kb / 2**20, 1)`: kB divided by 2^20 is GiB (`/proc/meminfo`'s "kB" are really KiB, 1024 bytes).
- `"load_avg_1m": os.getloadavg()[0]`: the 1-minute load average, roughly how many processes were running or waiting for CPU on average over the last minute. As the comment says, a clearly non-zero value before we start means something else is using the CPU and would compete with the model server.

### Lines 125–132: `environment_snapshot`: Docker, image, model, emulated delay

```python
        "docker_version": (run(["docker", "version", "--format", "{{.Server.Version}}"],
                               echo=False, capture=True, check=False).stdout.strip()
                           if shutil.which("docker") else None),   # e.g. a GPU node without Docker
        "backend_image": cfg.backend.image,
        "model_file": str(model),
        "model_sha256": file_sha256(model) if model.exists() else None,
        "emulated_startup_delay_s": cfg.cluster.emulated_startup_delay_s,
    }
```

- `"docker_version"`: the Docker server (daemon) version, via `pas.util.run` without printing and without failing (`check=False`: if the daemon is down, the value is just empty). `--format "{{.Server.Version}}"` is a Go template that selects one field.
- `... if shutil.which("docker") else None`: a conditional expression. Docker is only asked if the `docker` program exists on `PATH`; otherwise the value is `None` (JSON `null`). Without this check, a missing program would make the operating system refuse to start it and the whole snapshot (and so the measurement) would crash. That matters for Phase 2, where a GPU node may run the server without Docker (the comment).
- `"backend_image": cfg.backend.image`: the pinned server image (e.g. `ghcr.io/ggml-org/llama.cpp:server-b11382`), per the "pin images and models" rule.
- `"model_file": str(model)` and `"model_sha256": file_sha256(model) if model.exists() else None`: which weights, proven by hash. `None` if the file is not on this machine (e.g. only the cluster has it), instead of crashing.
- `"emulated_startup_delay_s"`: the artificial startup delay (an init container that sleeps, Stage 3) changes every startup number, so it is recorded explicitly even though it is also in `config.yaml`.

### Design notes

- A run folder is self-describing: config, environment and raw data travel together, so a result found months later can be trusted (or distrusted) without anyone's memory. The profile file only holds summaries and points back here via `source`.
- Raw per-request data is appended as it is measured. A crash costs the rest of the run, never the part already measured.
- `power_source` returns `'unknown'` for unusual battery states, and that is not refused, only warned about. If a measurement looks odd, check `environment.json` for it.
- `results/` is not committed to git (it can be large); `profiles/` is. That is the reason for the `git_dirty` exclusion.

## `src/pas/prompts.py`

**What this file is for.** It builds prompts that the model server's own tokenizer counts as *exactly* `n` tokens, and it makes every prompt different. Exact lengths matter because the cost of a request (prefill time, KV-cache memory) depends on its token count; differences matter because a server with prefix caching would make repeated prompts unrealistically cheap.

**Where it fits.** `src/pas/profiling/capacity.py` creates a `PromptFactory` and calls `make_many(i, 120)` for each request shape ("mix") before any load is sent; `src/pas/profiling/startup.py` makes two 16-token probe prompts the same way, and `session_check` in `capacity.py` makes `min_requests_per_step` prompts of the reference shape. It uses the backend's `tokenize_request` and `token_count` (`src/pas/backends/base.py`; for llama.cpp, `POST /tokenize` and `len(response["tokens"])`). The trace replayer (`src/pas/replay.py`, Stage 4) calls `make(r.input_tokens)` once per trace request to reproduce its input length. `tests/test_stage3.py` checks it with a fake tokenizer.

### Lines 1–12: module docstring: why exact token counts and unique prompts

```python
"""Prompts with an exact number of tokens.

A trace says "this request had 812 input tokens". To reproduce its cost we
need a prompt that the model's tokenizer turns into exactly 812 tokens. Words
and tokens don't map 1:1 (a rare word can be several tokens), so we build text
from random common words and then check and trim it with the server's own
tokenizer.

Every prompt starts with a unique, random sequence of words, so no two prompts
share a prefix. That matters once prefix caching is on (vLLM enables it by
default): repeated prompts would hit the cache and look unrealistically cheap.
"""
```

- *Tokens vs words.* A model never sees words or characters; the tokenizer splits text into tokens from a fixed vocabulary (about 150,000 entries for Qwen). Common words are usually one token, rare words several (`"tokenization"` might become `"token" + "ization"`), and a leading space is often part of the token. So "812 words" is not "812 tokens", and the only reliable way to know the count is to ask the same tokenizer the model uses: the server's.
- *Why exact lengths.* Prefill time grows with input tokens, and each token occupies KV-cache memory. A trace (Stage 4) says "this request had 812 input tokens"; to replay its cost we need 812 tokens, not "about 800".
- *Prefix caching.* A server with prefix caching keeps the KV cache of earlier prompts. A new prompt that starts with the same tokens reuses that work and skips most of its prefill, so it looks much cheaper than it would be in production with different user prompts. vLLM enables this by default; in this project llama.cpp runs with `cache_prompt: false` (`configs/base.yaml`) and `--no-cache-prompt`. Unique, random prompts keep measurements honest even when caching is on.

### Lines 14–20: imports

```python
from __future__ import annotations

import random

import httpx

from pas.backends.base import ModelServerBackend
```

- `import random`: the random number generator for picking words.
- `import httpx`: the HTTP client used for the tokenize calls (a synchronous client here; the load generator uses the async one).
- `from pas.backends.base import ModelServerBackend`: the backend interface. Each server has a different tokenize endpoint, so the backend builds the request and parses the answer.

### Lines 22–30: `WORDS`: the vocabulary prompts are built from

```python
# Common English words; for Qwen's tokenizer each is one token when preceded by a space.
WORDS = (  # noqa: SIM905 -- one readable string beats a 120-item list literal
    "time year people way day man thing woman life child world school state family student group country "
    "problem hand part place case week company system program question work government number night point "
    "home water room mother area money story fact month lot right study book eye job word business issue "
    "side kind head house service friend father power hour game line end member law car city community name "
    "president team minute idea kid body information back parent face others level office door health person "
    "art war history party result change morning reason research girl guy moment air teacher force education"
).split()
```

- `WORDS` is a list: one long string of 100 common English nouns, split on whitespace by `.split()`. The comment says why these words: with Qwen's tokenizer, each is one token when it follows a space, so "n words" is a very good first guess for "n tokens".
- The string is written as several adjacent string literals inside parentheses, which Python joins into one string (each piece ends with a space so words don't run together).
- `# noqa: SIM905`: tells the linter (ruff) to skip rule SIM905, which suggests writing a literal list instead of `"...".split()`. The comment gives the reason: one readable string is nicer than a 100-item list of quoted words.
- With 100 words and random choice, the number of possible prompts is astronomically large (100^n for n words), so two prompts being identical, or sharing more than a few leading words, is practically impossible.

### Lines 33–38: `PromptFactory.__init__`

```python
class PromptFactory:
    def __init__(self, base_url: str, backend: ModelServerBackend, seed: int):
        self.base_url = base_url
        self.backend = backend
        self.rng = random.Random(seed)   # seeded: the same seed gives the same prompts (reproducible)
        self._cache: dict[str, int] = {}
```

- `base_url`: the server to tokenize with (the local Docker server or the cluster Service). `backend`: knows that server's tokenize API.
- `self.rng = random.Random(seed)`: a *private, seeded* random number generator. A pseudo-random generator produces a fixed sequence determined by its seed: the same seed gives the same sequence of word choices, so the same experiment builds the same prompts (reproducible), while different prompts within a run still differ because the generator's state moves on. Using its own `Random` object (instead of the global `random.choice`) means no other code calling `random` can shift the sequence. The seed is `experiment.seed` (0 by default).
- `self._cache: dict[str, int] = {}`: remembers token counts per exact text, so the same text is never sent to the tokenizer twice.

### Lines 40–46: `_count`: ask the server's tokenizer

```python
    def _count(self, client: httpx.Client, text: str) -> int:
        if text not in self._cache:
            path, body = self.backend.tokenize_request(text)
            r = client.post(self.base_url + path, json=body, timeout=30)
            r.raise_for_status()
            self._cache[text] = self.backend.token_count(r.json())
        return self._cache[text]
```

- `if text not in self._cache:` only ask the server for texts we have not counted yet.
- `path, body = self.backend.tokenize_request(text)`: for llama.cpp, `("/tokenize", {"content": text})`.
- `r = client.post(self.base_url + path, json=body, timeout=30)`: the HTTP call; `json=` encodes the body as JSON. A 30 s timeout so a hung server fails instead of waiting forever.
- `r.raise_for_status()`: an HTTP error (4xx/5xx) becomes an exception instead of a wrong count.
- `self._cache[text] = self.backend.token_count(r.json())`: the backend extracts the count (llama.cpp: length of the returned token list).
- `return self._cache[text]`.
- The leading underscore marks it as internal; the test replaces it with a fake tokenizer so the logic can be checked without a server.

### Lines 48–53: `make`: a first guess

```python
    def make(self, n_tokens: int) -> str:
        """A unique prompt of exactly n_tokens tokens (as counted by the server's tokenizer)."""
        with httpx.Client() as client:
            words = [self.rng.choice(WORDS) for _ in range(n_tokens)]   # ~1 token per word: a close first guess
            text = " ".join(words)
            n = self._count(client, text)
```

- `make(n_tokens)` returns one prompt of exactly `n_tokens` tokens.
- `with httpx.Client() as client:` one HTTP client for all tokenize calls of this prompt. It keeps the TCP connection open between calls (keep-alive), and the `with` closes it at the end.
- `words = [self.rng.choice(WORDS) for _ in range(n_tokens)]`: `n_tokens` random words. As the comment says, at about one token per word this is already close.
- `text = " ".join(words)` and `n = self._count(client, text)`: build the text and measure it. The guess can be off by a token or two, e.g. because the first word has no space before it and may tokenize differently.

### Lines 54–63: `make`: trim or extend until the count is exact

```python
            # Fix the length one word at a time. Each step changes the count by
            # about one token, so this converges in a few steps.
            while n != n_tokens:
                if n > n_tokens:
                    words.pop()
                else:
                    words.append(self.rng.choice(WORDS))
                text = " ".join(words)
                n = self._count(client, text)
            return text
```

- `while n != n_tokens:` repeat until the server's count is exactly right.
- Too long (`n > n_tokens`): `words.pop()` removes the last word. Too short: append another random word.
- Rebuild the text and count again. The comment explains why this ends quickly: each step changes the count by about one token. Only the *end* of the prompt is changed, so the random beginning (what makes it unique) is kept.
- If one word were two tokens, a step could overshoot (`n` jumps from `n_tokens - 1` to `n_tokens + 1`); the next steps remove it and try another random word, which almost surely lands. `tests/test_stage3.py` checks this with a fake tokenizer where `"information"` counts as 2.
- `return text`.

### Lines 65–67: `make_many`

```python
    def make_many(self, n_tokens: int, count: int) -> list[str]:
        """`count` distinct prompts of n_tokens each (built once, before a measurement, so it isn't timed)."""
        return [self.make(n_tokens) for _ in range(count)]
```

- `count` prompts of `n_tokens` each. They are all different because the generator keeps moving.
- The docstring's point: build prompts *before* a measurement. Each prompt needs a few HTTP calls to the same server we are about to measure; doing it during a load step would add load and time that is not part of the experiment.

### Design notes

- The server's tokenizer is the source of truth for length. That makes the factory correct for any model, at the cost of a few HTTP calls per prompt, paid once before the measurement.
- Reproducibility is "same seed, same model, same tokenizer gives the same prompts". A different model changes the counts, so the trim loop takes different steps and the prompts differ. That is correct: what must stay fixed is the token count.
- The random words are meaningless text. That is fine for cost: prefill and decode do the same work per token regardless of meaning, and output lengths are forced exactly by the client (`ignore_eos`). Features whose cost depends on content (deliberate prefix sharing, studied later) will need prompts built differently.

## `src/pas/loadgen.py`

**What this file is for.** It sends many requests to a model server and records one dict per request (when it was sent, TTFT, TPOT, end-to-end time, token counts, ok/error). It offers the two standard ways to generate load, *closed loop* (a fixed number of clients, each waiting for its previous answer) and *open loop* (requests on a schedule: Poisson arrivals for profiling, recorded arrival times for trace replay), the `Planned` request type that describes one scheduled request, plus `step_summary`, which turns one step's records into throughput and latency percentiles.

**Where it fits.** `src/pas/profiling/capacity.py` uses all of it: `closed_loop` for each concurrency level and for the reference step at start and end, `poisson_arrivals` + `same_shape` + `open_loop` for each fraction of the best rate, and `step_summary` for each step's line in `steps.jsonl` and in the profile file. Requests go through `stream_completion` from `src/pas/client.py` (one streaming request, timed with a monotonic clock), all sent through one shared `no_reuse_client()` per run (an HTTP client that opens a fresh TCP connection for every request). Statistics come from `src/pas/stats.py`. `tests/test_stage3.py` checks the Poisson schedule, `step_summary` and the closed-loop stopping rule; `tests/test_stage4.py` checks that `open_loop` hands over each record as it ends and survives an unexpected error. The Stage 4 trace replayer (`src/pas/replay.py`, page 08) builds one `Planned` per trace request (each with its own prompt length, output length and trace tags) and sends them with `open_loop`, passing `on_record` so each record is written to disk the moment its request ends; `replay_summary` there starts from `step_summary`, and `session_check` in `capacity.py` runs one `closed_loop` step at concurrency 1.

### Lines 1–16: module docstring: closed loop vs open loop

```python
"""Load generation: send many requests and record every one.

Two ways to load a server, which answer different questions:

  closed loop  N clients, each sends its next request as soon as the previous
               one finishes. Load adapts to the server: if it slows down,
               clients wait. Good for "what is the maximum throughput at batch N?".
               It can never overload the server, so it hides queueing.
  open loop    requests arrive on a schedule (e.g. Poisson: random, independent
               arrivals at an average rate), whether or not the server keeps up.
               This is how real users behave, and the only way to see queues
               build up and TTFT explode. The trace replayer (Stage 4) is open loop.

Every request becomes one record (a dict) with its timing, so all metrics can
be recomputed later without re-running anything.
"""
```

- *Closed loop*: N clients, each sends its next request as soon as its previous one finished. At most N requests are ever in flight. If the server slows down, clients simply wait, so the offered load adapts to the server. It answers "what throughput does the server reach with N requests always in flight?", but it can never overload the server, so it never shows queueing: a real queue only forms when requests arrive faster than they are served.
- *Open loop*: requests arrive on a schedule, independent of the server. Real users behave like this: they do not wait for other users' requests to finish. If the arrival rate is above what the server can serve, requests wait in the server's queue and TTFT grows without bound. That is the effect an autoscaler must prevent, so SLO capacity is measured open loop.
- *Poisson arrivals*: many independent users each sending now and then add up to arrivals that are random and independent, at some average rate. That is a Poisson process (explained at `poisson_arrivals`).
- "Every request becomes one record": raw data is kept, so new metrics can be computed later from `requests.jsonl` without re-running hours of load.

### Lines 18–31: imports

```python
from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import cycle

import httpx

from pas.backends.base import ModelServerBackend
from pas.client import RequestResult, no_reuse_client, stream_completion
from pas.stats import summarize
```

- `asyncio`: Python's single-threaded concurrency. Many requests can be "in flight" at once because while one waits for the network (`await`), the event loop runs another. No threads, so no locks are needed.
- `random`: the seeded generator for Poisson gaps. `time`: `time.monotonic()` for schedules, send times and step length (a clock that never jumps), `time.time()` for the wall-clock `sent_at` (comparable with Prometheus and other processes).
- `from collections.abc import Callable`: the type of "something you can call", used to annotate `open_loop`'s `on_record` parameter (`Callable[[dict], None]` = a function taking one dict and returning nothing).
- `from dataclasses import dataclass, field`: for the `Planned` class below (`@dataclass` writes `__init__` and friends from the annotated fields; `field(default_factory=dict)` gives each instance its own fresh empty dict).
- `from itertools import cycle`: `cycle(prompts)` repeats the list forever: p1, p2, ..., pn, p1, p2, ...
- `import httpx`: the HTTP library; imported here only for the type `httpx.AsyncClient` in the worker signatures.
- `ModelServerBackend`, `RequestResult`, `no_reuse_client` and `stream_completion` from the client page; `summarize` from `stats.py`. `no_reuse_client()` builds one HTTP client whose connections are never reused (a new TCP connection per request); `stream_completion(client, ...)` sends one streaming request through a given client.

### Line 34: `MAX_LAG_S`: when is the load generator too slow?

```python
MAX_LAG_S = 0.1   # open loop: if the p95 send delay exceeds this, the generator (not the server) was the bottleneck
```

- A module-level constant (upper-case name by Python convention). In an open-loop step, each request should leave at its scheduled time; `lag_s` is how late it actually left (see `open_loop`). If the 95th percentile of that lag is above 0.1 s, the load generator itself could not keep up, so the server did not receive the load the step claims. `step_summary` turns this into a `generator_lagging` flag.
- Why 0.1 s: it is small next to the gaps between requests at the rates measured on the laptop (several tenths of a second and up), yet far above normal event-loop scheduling noise (around a millisecond). It is a code constant rather than a config value because it judges the measurement tool, not the experiment.

### Lines 37–46: `record`: one request's log line

```python
def record(res: RequestResult, sent: tuple[float, float], **tags) -> dict:
    """One request's log line: our tags + timing. The generated text is dropped (only its length matters).

    `sent` = (wall-clock time, monotonic time) at sending. Wall time lines up
    with server logs and Prometheus; monotonic time is what durations are
    computed from, because the wall clock can jump (NOTES.md, Stage 3).
    """
    d = res.to_dict()
    d.pop("text")
    return {**tags, "sent_at": sent[0], "sent_mono": sent[1], **d}
```

- `sent: tuple[float, float]`: the send moment, read from two clocks at once (made by `_now()` below).
- Why two clocks (docstring): the *wall clock* (`time.time()`, seconds since 1970) is the time of day; it is what server logs and Prometheus use, so it lets us line a request up with them. But the operating system may correct it at any moment, and on WSL2 it was seen stepping back by about 0.5–0.8 s mid-run (NOTES.md, Stage 3). The *monotonic clock* (`time.monotonic()`) only counts forward at a steady rate from an arbitrary starting point, so its values mean nothing on their own, but the difference between two readings is a correct duration. So: wall time to *locate* a request, monotonic time to *measure* with.
- `res.to_dict()` turns the `RequestResult` dataclass into a plain dict (`ok`, `ttft_s`, `tpot_s`, `e2e_s`, `prompt_tokens`, `completion_tokens`, `finish_reason`, `served_by`, `text`, `chunk_times_s`, `error`). `served_by` (Stage 4) is the replica that answered, so every record says which pod served it.
- `d.pop("text")`: the generated text is dropped; with outputs of random words it carries no information, and only its length (`completion_tokens`) matters. It would make `requests.jsonl` much larger.
- `{**tags, "sent_at": sent[0], "sent_mono": sent[1], **d}`: builds one dict from several parts. `**tags` are labels from the caller (e.g. `client=3`, `concurrency=4`, `lag_s=...`), `sent_at` is the wall-clock send time, `sent_mono` the monotonic one, `**d` the measured fields. Later keys win on a name clash, so a tag can never overwrite a measurement.

### Lines 49–50: `_now`: read both clocks

```python
def _now() -> tuple[float, float]:
    return time.time(), time.monotonic()
```

- Returns `(wall, monotonic)` as a tuple, the `sent` argument of `record`. One helper means both load generators take the two readings the same way, back to back (they are microseconds apart).

### Lines 53–61: `closed_loop`: signature and the stopping rule

```python
async def closed_loop(url: str, backend: ModelServerBackend, prompts: list[str], max_tokens: int,
                      concurrency: int, min_s: float, max_s: float, min_requests: int, **tags) -> list[dict]:
    """`concurrency` clients send back-to-back requests.

    Clients keep starting new requests while the step is younger than `min_s`
    or fewer than `min_requests` have been started, but never after `max_s`.
    Requests still running at the end are allowed to finish (and are recorded),
    so the server never sees a request cut off.
    """
```

- `async def`: a coroutine; the caller runs it with `asyncio.run(...)` (`run_step` in `capacity.py`).
- Parameters: `url` (server), `backend`, `prompts` (prepared in advance), `max_tokens` (exact output length), `concurrency` (number of clients N), the stopping rule `min_s`, `max_s`, `min_requests`, and `**tags` copied into every record. It returns the list of records.
- *The stopping rule* (docstring): keep starting requests while the step is younger than `min_s` **or** fewer than `min_requests` have started, but never after `max_s`. Why: a step must be long enough in time (so the server reaches a steady state) and have enough requests (a p95 from 4 requests means nothing, see `stats.py`), but slow configurations must not run forever. Defaults in `configs/base.yaml`: 20 s, 30 requests, 360 s.
- "Requests still running at the end are allowed to finish": the rule only decides whether to *start* another request. Cutting off running requests would leave half-finished work and records without a result.

### Lines 62–69: `closed_loop`: state and `keep_going`

```python
    prompt_iter = cycle(prompts)   # reuses prompts if the list runs out (fine with prompt caching off)
    t0 = time.monotonic()
    started = 0
    records: list[dict] = []

    def keep_going() -> bool:
        elapsed = time.monotonic() - t0
        return elapsed < max_s and (elapsed < min_s or started < min_requests)
```

- `prompt_iter = cycle(prompts)`: each new request takes the next prompt; after the last one it starts over. The comment: reuse is harmless while prompt caching is off (it is, `cache_prompt: false`). `capacity.py` prepares 120 prompts per mix, so reuse only happens in long steps.
- `t0 = time.monotonic()`: the step's start on a clock that cannot jump.
- `started = 0`: how many requests have been started (not finished). `records: list[dict] = []`: finished requests.
- `keep_going()` is a nested function (a *closure*: it can read `t0`, `started`, `min_s`, ... from the enclosing function). `elapsed < max_s and (elapsed < min_s or started < min_requests)` is exactly the docstring's rule: the hard limit first, then "too young or too few".

### Lines 71–81: `closed_loop`: the workers and `gather`

```python
    async def worker(client: httpx.AsyncClient, i: int) -> None:
        nonlocal started
        while keep_going():
            started += 1
            sent = _now()
            res = await stream_completion(client, url, backend, next(prompt_iter), max_tokens)
            records.append(record(res, sent, client=i, **tags))

    async with no_reuse_client() as client:
        await asyncio.gather(*(worker(client, i) for i in range(concurrency)))
    return records
```

- `async def worker(client, i)`: one simulated user, number `i`. `client` is the shared HTTP client (the name `client` now means the HTTP client; the simulated user is a *worker*; the record's `client=i` tag keeps its old name so stored data stays comparable).
- `nonlocal started`: `started += 1` *assigns* to `started`. Without `nonlocal`, Python would treat `started` as a new local variable of `worker` and fail with `UnboundLocalError` on the first `+=`. `nonlocal` says "the variable of the enclosing function". `records.append(...)` needs no such declaration because it changes the list without rebinding the name.
- `while keep_going():` check the rule, then `started += 1` immediately. There is no `await` between the check and the increment, and asyncio only switches between coroutines at an `await`, so the check-and-count is never interrupted by another client: two clients cannot both see "29 started" and both start a 30th. Once `min_s` has passed, the number of started requests stops at exactly `min_requests` (the test asserts exactly 25 for `min_requests=25`). Before `min_s`, clients keep starting requests regardless of the count.
- `sent = _now()`: the send time on both clocks, for the record.
- `res = await stream_completion(client, url, backend, next(prompt_iter), max_tokens)`: send one streaming request and wait for it to finish. The shared client opens a new TCP connection for it; through a Kubernetes Service, a new connection per request lets kube-proxy spread requests over replicas. While this worker waits, the event loop runs the other workers: that is what makes them concurrent.
- `records.append(record(res, sent, client=i, **tags))`: log it, tagged with the worker number.
- `async with no_reuse_client() as client:`: build *one* HTTP client for the whole step and close it (and any open connections) when the block ends, even on an error. Why one shared client: requests used to build their own client each time, and constructing an httpx client costs about 20 ms of CPU. Asyncio runs on one thread, so those 20 ms blocked every other request in flight and delayed the open-loop scheduler: measured lag fell from up to 150 ms to about 4 ms after the change (NOTES.md, Stage 4). The client still opens a new connection per request (it keeps no idle connections), so load balancing is unchanged.
- `await asyncio.gather(*(worker(client, i) for i in range(concurrency)))`: create N worker coroutines sharing the client and run them concurrently; `gather` finishes when all of them have returned, i.e. when every worker has stopped starting requests and its last request is done.
- `return records`: one record per request, failed ones included (`ok: false`).

### Lines 84–102: `poisson_arrivals`: a random but reproducible schedule

```python
def poisson_arrivals(rate_per_s: float, seed: int, *, min_s: float, max_s: float,
                     min_count: int = 0) -> list[float]:
    """Send times (seconds from start) of a Poisson process: gaps are exponentially distributed with mean 1/rate.

    Arrivals continue until the schedule is at least `min_s` long AND has at
    least `min_count` arrivals, but never past `max_s` (the same stopping rule
    as closed_loop). For a fixed duration, pass min_s = max_s.

    The same seed gives the same sequence of gaps at every rate, only scaled
    in time ("common random numbers"): steps at different rates then differ
    only in rate, not in luck, which makes them directly comparable.
    """
    rng = random.Random(seed)
    t, out = 0.0, []
    while True:
        t += rng.expovariate(rate_per_s)
        if t >= max_s or (t >= min_s and len(out) >= min_count):
            return out
        out.append(t)
```

- Returns the send times, in seconds from the start, of a Poisson process with average `rate_per_s`.
- The keyword-only arguments (after `*`) set when the schedule ends, with the same rule as `closed_loop`: keep adding arrivals until the schedule is at least `min_s` long *and* has at least `min_count` arrivals, but never past `max_s`. For a plain fixed duration, pass `min_s = max_s`.
- Why by count: steps used to be sized by duration (about `30 / rate` seconds). With a fixed seed, every step then got the same 23 arrivals instead of 30, which was found during the Stage 3 run. A tail percentile needs a minimum *number* of requests, so the count is what's guaranteed.
- The docstring's "common random numbers": the same seed gives the same sequence of gaps at every rate, only scaled in time (half the rate = every gap twice as long). Steps at different rates then differ only in rate, not in luck, so comparing them is fairer. The test checks that doubling the rate exactly halves every arrival time.
- *Poisson process*: arrivals that are independent of each other and happen at a constant average rate. Its defining property is that the gaps between arrivals follow an *exponential distribution* with mean `1/rate`: many short gaps, occasional long ones, and it is *memoryless* (how long since the last arrival tells you nothing about when the next comes). So arrivals come in random bursts, unlike a metronome, and bursts are what create queues.
- `rng = random.Random(seed)`: seeded, so the same call gives the same schedule (the test checks this). Different load steps are then comparable run to run.
- `t, out = 0.0, []`: current time and the list of arrival times.
- `t += rng.expovariate(rate_per_s)`: draw the next gap. `expovariate(lambd)` takes the rate λ (not the mean) and returns an exponentially distributed number with mean `1/λ`: at 10 requests/s, gaps average 0.1 s.
- `if t >= max_s or (t >= min_s and len(out) >= min_count): return out`: the stopping rule above, checked before each new arrival is added. Otherwise `out.append(t)`. With only a duration (`min_s = max_s`, no `min_count`), the number of arrivals is itself random, about `rate * duration` (the test expects 1800 to 2200 for 10/s over 200 s).

### Lines 105–112: `Planned`: one request on the schedule

```python
@dataclass(frozen=True)
class Planned:
    """One request to send at a planned time."""

    offset: float                  # seconds from the start of the schedule
    prompt: str
    max_tokens: int                # output length to force (ignore_eos)
    tags: dict = field(default_factory=dict)   # extra fields copied into its record (e.g. trace metadata)
```

- `Planned` (Stage 4) describes one request of an open-loop schedule: *when* to send it and *what* to send. Before Stage 4, `open_loop` took one list of send times plus one prompt list and one output length for all requests, which was enough for capacity profiling (every request in a step has the same shape) but not for a trace, where every request has its own prompt and output length.
- `@dataclass(frozen=True)`: `frozen` makes instances read-only after creation (assigning to a field raises an error), so a schedule cannot be changed by accident while it is being sent.
- `offset: float`: when to send, in seconds from the start of the schedule.
- `prompt: str`: the prompt text (built with the exact token count by `PromptFactory`).
- `max_tokens: int`: the output length to force; the server is asked to ignore end-of-sequence tokens, so the answer has exactly this many tokens (see `completion_request` in `backends/base.py`).
- `tags: dict = field(default_factory=dict)`: extra fields copied into this request's record, e.g. the trace row's original timestamp and token counts, so analysis can relate a measured request back to the trace. `default_factory=dict` creates a new empty dict per instance; a plain `= {}` default would be one dict shared by all instances, the classic mutable-default bug (dataclasses refuse it).

### Lines 115–118: `same_shape`: a schedule for capacity profiling

```python
def same_shape(arrivals: list[float], prompts: list[str], max_tokens: int) -> list[Planned]:
    """A schedule where every request has the same shape (capacity profiling), cycling through prompts."""
    prompt_iter = cycle(prompts)
    return [Planned(t, next(prompt_iter), max_tokens) for t in arrivals]
```

- Turns the old style of input (send times from `poisson_arrivals`, a pool of prompts of one length, one output length) into a list of `Planned`, so `capacity.py` keeps working with the new `open_loop`.
- `prompt_iter = cycle(prompts)` repeats the prompt pool if there are more arrivals than prompts; `next(prompt_iter)` takes the next one. Reusing a prompt is fine because prompt caching is off (`cache_prompt: false`), so a repeated prompt costs the server the same as a new one.
- The list comprehension makes one `Planned` per arrival time `t`, without tags.

### Lines 121–133: `open_loop`: signature and the lag check

```python
async def open_loop(url: str, backend: ModelServerBackend, plan: list[Planned],
                    on_record: Callable[[dict], None] | None = None, **tags) -> list[dict]:
    """Send each planned request at its time (seconds from now), regardless of how the server is doing.

    `lag_s` records how late each request actually left compared with its
    schedule. Large lags mean the *load generator* couldn't keep up, which
    would make the measurement wrong, so step_summary flags it (MAX_LAG_S).

    `on_record` is called with each record as soon as its request ends, so a
    caller can write it to disk immediately: a crash 19 minutes into a replay
    then keeps 19 minutes of data. Any unexpected error inside one request
    becomes a failed record for that request instead of ending the whole run.
    """
```

- Like `closed_loop`, but instead of a concurrency it takes `plan`, a list of `Planned` requests in time order: from `same_shape(poisson_arrivals(...), ...)` in capacity profiling, or one per trace request in `replay.py`. `**tags` are labels added to every record of this call (e.g. `replicas=2` in a replay; `capacity.py` passes none here and adds its labels in `run_step` instead).
- `on_record: Callable[[dict], None] | None = None`: an optional *callback*, a function the caller hands in for `open_loop` to call later. It is called with each record the moment that request ends. `replay.py` passes a function that judges the record against the SLO and appends it to `requests.jsonl`; `capacity.py` passes nothing. It comes before `**tags`, so it can only be given by name (`on_record=...`) and is never mistaken for a tag.
- "regardless of how the server is doing": the next request is sent on time even if earlier ones are still running, so the number in flight is not bounded.
- Why records go out one by one (docstring): a replay lasts about 20 minutes. When records were only written after `open_loop` returned, a crash at minute 19 (a lost cluster, a Ctrl-C) lost everything. Now each finished request is on disk already.
- *Lag of the load generator*: the generator itself is a program on the same laptop. If it is slow (the event loop is busy parsing many streams, or the CPU is saturated by the model server), a request scheduled for t = 10.0 s may leave at 10.3 s. Then the server saw a smoother, lighter load than intended, and the measurement is wrong without the server being at fault. So each record carries `lag_s`, `step_summary` reports its distribution and sets `generator_lagging` when the p95 lag exceeds `MAX_LAG_S`, and `capacity.py` prints a warning on that step's line.

### Lines 134–147: `open_loop`: one scheduled request

```python
    t0 = time.monotonic()
    records: list[dict] = []

    async def one(client: httpx.AsyncClient, p: Planned) -> None:
        sent = _now()
        lag = sent[1] - t0 - p.offset
        try:
            res = await stream_completion(client, url, backend, p.prompt, p.max_tokens)
        except Exception as e:   # deliberately broad: one bad request must not lose the others
            res = RequestResult(ok=False, error=f"{type(e).__name__}: {e}", e2e_s=time.monotonic() - sent[1])
        rec = record(res, sent, sched_offset_s=p.offset, lag_s=lag, **tags, **p.tags)
        records.append(rec)
        if on_record:
            on_record(rec)
```

- `t0 = time.monotonic()`, `records = []`: as in `closed_loop`.
- `async def one(client, p)`: sends one planned request through the shared HTTP `client`, scheduled for `p.offset` seconds after `t0`.
- `sent = _now()`: both clocks at the moment the request actually starts.
- `lag = sent[1] - t0 - p.offset`: `sent[1]` is the monotonic reading, the same clock as `t0`, so `sent[1] - t0` is how long after the start the request really left; minus its scheduled offset, that is how late it is. It is measured when this task actually began running, so it also includes any delay of the event loop in starting it.
- `res = await stream_completion(client, url, backend, p.prompt, p.max_tokens)`: this request's own prompt and output length, on a new connection.
- `try: ... except Exception as e:`: `stream_completion` already turns the expected failures (HTTP errors, timeouts, a malformed server event) into a failed `RequestResult`. Anything else, a bug or an error nobody foresaw, would otherwise escape from this task; `asyncio.gather` below would then raise it and the whole run (every other request's record with it) would end. Catching every `Exception` here is normally bad style, because it can hide bugs; it is deliberate (the comment) because the error is not hidden: it becomes a failed record that says exactly what happened.
- `RequestResult(ok=False, error=f"{type(e).__name__}: {e}", e2e_s=time.monotonic() - sent[1])`: the failed record names the exception's class and message (e.g. `RuntimeError: unexpected`), and `e2e_s` is how long after sending it failed, on the monotonic clock like every other duration.
- `rec = record(res, sent, sched_offset_s=p.offset, lag_s=lag, **tags, **p.tags)`: the schedule, the lag, the call-wide tags and this request's own tags are saved with the measurement. If a call-wide tag and a request tag had the same name, Python would raise `TypeError` (a keyword given twice), so a clash cannot pass silently.
- `records.append(rec)`: kept for the return value, as before.
- `if on_record: on_record(rec)`: hand the record to the caller's callback right away, if one was given (`None` is false, so without a callback nothing happens). The callback runs on the event loop, so it should be quick; appending one line to a file is.

### Lines 149–155: `open_loop`: the scheduler

```python
    async with no_reuse_client() as client:
        tasks = []
        for p in plan:
            await asyncio.sleep(max(0.0, t0 + p.offset - time.monotonic()))
            tasks.append(asyncio.create_task(one(client, p)))
        await asyncio.gather(*tasks)
    return records
```

- `async with no_reuse_client() as client:`: one HTTP client for the whole schedule, shared by every request and closed at the end, as in `closed_loop` (that is where the ~20 ms per-request construction cost, and the lag it caused, are explained).
- `tasks = []` collects the running requests.
- `for p in plan:` in time order (the plan must be sorted by `offset`; a request listed after a later one would simply be sent late and show up as lag).
- `await asyncio.sleep(max(0.0, t0 + p.offset - time.monotonic()))`: sleep until this request's time. Sleeping (instead of a busy loop) gives the event loop to the requests already in flight. If we are already late, `max(0.0, ...)` makes it a zero sleep, which still yields once to the event loop.
- `tasks.append(asyncio.create_task(one(client, p)))`: `create_task` schedules the coroutine to run concurrently and returns at once, *without waiting for the request*. That is the core of the open loop: the scheduler moves on to the next arrival while this request runs. (Contrast with `closed_loop`, where each client `await`s its request before starting the next.) Keeping the task objects in a list also stops Python from garbage-collecting them mid-flight.
- `await asyncio.gather(*tasks)`: after the last arrival, wait for all requests still running. Since `one` catches its own errors, no task can make `gather` fail.
- `return records`. The records are in completion order, not send order (the test checks this: a fast request is handed to `on_record` before a slow one sent at the same time); `sched_offset_s` and `sent_at` give the order if needed.

### Lines 158–167: `step_summary`: elapsed time of the step, and the lag

```python
def step_summary(records: list[dict]) -> dict:
    """Throughput and latency of one load step (all records of one setting)."""
    ok = [r for r in records if r["ok"]]
    if not ok:
        return {"requests": len(records), "ok": 0}
    # Monotonic times only: a wall-clock jump during the step must not distort its duration.
    start = min(r["sent_mono"] for r in records)
    end = max(r["sent_mono"] + r["e2e_s"] for r in ok)
    wall = end - start
    lag = summarize(r.get("lag_s") for r in records)   # open loop only
```

- `ok = [r for r in records if r["ok"]]`: successful requests. Latency statistics use only these.
- `if not ok: return {"requests": len(records), "ok": 0}`: nothing succeeded, so there is no throughput or latency to report; callers check `ok` (`_compact`, `_line` and `_meets_slo` in `capacity.py`).
- The comment: every time used here comes from the monotonic clock. `sent_mono` is the monotonic send time and `e2e_s` was measured with a monotonic clock too (in `client.py`), so the two can be added. The wall-clock `sent_at` is deliberately not used: if the wall clock jumps by a second in the middle of a 20 s step (as seen on WSL2, NOTES.md Stage 3), a duration computed from it would be 5% wrong, and so would every rate below. `tests/test_stage3.py` checks this with a fake 0.8 s backwards jump.
- `start = min(r["sent_mono"] for r in records)`: the first send, over all records (failed ones also loaded the server).
- `end = max(r["sent_mono"] + r["e2e_s"] for r in ok)`: when the last successful request finished (send time plus its end-to-end duration).
- `wall = end - start`: the step's elapsed real time. (The name `wall` means "elapsed time as a wall clock would show it", as opposed to summed request durations; it is computed from the monotonic clock.)
- *Throughput over elapsed time*: rates below divide by this elapsed time, not by summed request durations. That is what "requests per second" means for a server: how much work it completed per second of real time. It includes the start (clients ramping up) and the end (last requests finishing while other clients are idle), which slightly understates the steady-state rate; longer steps make that edge effect smaller.
- `lag = summarize(r.get("lag_s") for r in records)`: the open-loop lag distribution. `r.get` returns `None` for closed-loop records, which have no lag, and `summarize` drops `None`, so closed-loop steps get `{"n": 0}` (the comment). It is stored in a variable because it is used twice below.

### Lines 168–181: `step_summary`: throughput, latency distributions and the lag flag

```python
    return {
        "requests": len(records),
        "ok": len(ok),
        "errors": len(records) - len(ok),
        "wall_s": wall,
        "req_per_s": len(ok) / wall,
        "output_tok_per_s": sum(r["completion_tokens"] for r in ok) / wall,
        "prompt_tok_per_s": sum(r["prompt_tokens"] for r in ok) / wall,
        "ttft_s": summarize(r["ttft_s"] for r in ok),
        "tpot_s": summarize(r["tpot_s"] for r in ok),
        "e2e_s": summarize(r["e2e_s"] for r in ok),
        "lag_s": lag,
        "generator_lagging": lag.get("p95", 0) > MAX_LAG_S,
    }
```

- `"requests"`, `"ok"`, `"errors"`: counts. Errors are kept visible; a step with errors fails the SLO check in `capacity.py`.
- `"wall_s"`: the duration computed above.
- `"req_per_s"`: completed requests per second.
- `"output_tok_per_s"`: generated tokens per second, the main throughput number for LLM serving (decode work). `"prompt_tok_per_s"`: input tokens per second (prefill work).
- `"ttft_s"`, `"tpot_s"`, `"e2e_s"`: full `summarize` distributions (n, mean, std, percentiles) of time to first token, time per output token and end-to-end time, over successful requests. These are the SLO metrics.
- `"lag_s": lag`: the lag distribution computed above.
- `"generator_lagging": lag.get("p95", 0) > MAX_LAG_S`: `True` if the load generator sent its requests too late (p95 lag above 0.1 s), meaning the step did not really deliver its intended arrival rate. `lag.get("p95", 0)`: a closed-loop step's summary is just `{"n": 0}` with no `p95` key, so the default 0 makes the flag `False` there. `capacity.py` stores the flag in the profile and prints a warning; `tests/test_stage3.py` checks both outcomes.

### Design notes

- Closed loop measures maximum throughput; open loop measures what users see at a given arrival rate. `capacity.py` uses the first to find the best rate and the second to find the highest rate that still meets the SLO (the replica's usable capacity, what an autoscaler divides demand by).
- One fresh TCP connection per request, through one shared HTTP client per run: realistic behind a Kubernetes Service, at the price of a TCP connection setup on every request (included in each request's TTFT, small next to prefill). The shared client avoids the ~20 ms of CPU per request that building a client used to cost.
- Robustness for long runs: `open_loop` hands out each record as soon as it exists (`on_record`) and turns any unexpected per-request error into a failed record, so one bad request or a crash late in a replay no longer costs the whole run.
- The load generator shares the laptop's CPU with the model server. Its own slowness shows up as `lag_s` and the `generator_lagging` flag (open loop) and cannot be fully excluded on one machine; in Phase 2 the generator should run on a different machine from the GPU server.
- Two clocks per request: `sent_at` (wall) to line requests up with server logs and Prometheus, `sent_mono` (monotonic) for every duration. Closed-loop steps are not checked for generator lag: there the clients wait for the server by design, so there is no schedule to fall behind.
- Scale-down relevance: the `sent_at` / `e2e_s` per request is what later analysis needs to tell which requests were running on a replica when it was chosen as a scale-down victim.

## `src/pas/profiling/store.py`

**What this file is for.** It reads and writes the *profile file*: one YAML file per (hardware, model) pair, `profiles/<hardware.profile>/<model.name>.yaml`, with the summarized results of each kind of measurement (`startup`, `capacity`). Each `pas profile ...` command replaces only its own section, so the file accumulates everything known about that model on that hardware.

**Where it fits.** `src/pas/profiling/startup.py` writes `["startup", <condition>]` (e.g. `startup.warm_page_cache`) and `src/pas/profiling/capacity.py` writes `["capacity"]`, each at the end of a run. It is already read in Stage 4: `SloModel.from_profile` in `src/pas/slo.py` fits the scaled SLO from the `capacity` section, and `session_check` in `capacity.py` re-measures the stored `capacity.reference` point. Later, autoscalers (capacity per replica, startup time) and the Phase 3 simulator will read it too. The file is committed to git, which is why `results.py` ignores `profiles/` when deciding whether the working tree is dirty. `tests/test_stage3.py` checks that updates replace only their own section, that each section records its own `setup`, and that `measured_at` comes from the results folder. The current file is `profiles/laptop-cpu/qwen2.5-0.5b-instruct.yaml`.

### Lines 1–10: module docstring

```python
"""The profile file: what we measured about one model on one kind of hardware, machine-readable.

    profiles/<hardware.profile>/<model.name>.yaml

It has one section per measurement (`startup`, `capacity`). Each `pas profile`
command rewrites only its own section and records which results folder the
numbers came from. Autoscalers (capacity per replica, startup time) and the
Phase 3 simulator read this file. It is committed to git; the raw
per-request data in results/ is not.
"""
```

- The path pattern: `hardware.profile` (`laptop-cpu` today; later e.g. `a100-80g`) and `model.name` (`qwen2.5-0.5b-instruct`) from the config. One file per pair, because capacity and startup depend on both.
- "One section per measurement": `startup` and `capacity` are separate top-level keys, and a command rewrites only its own one. Re-measuring startup does not erase capacity numbers.
- "records which results folder the numbers came from": each section has a `source` path, so any number in the profile can be traced back to its raw data, config and `environment.json`.
- Committed vs not: the profile is small and is what other code reads, so it is versioned; raw per-request data in `results/` can be large and stays out of git.

### Lines 12–20: imports

```python
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import yaml

from pas.config import REPO_ROOT, Config
```

- `json`: reads the results folder's `environment.json` (for `measured_at`). `datetime` and `UTC`: the fallback timestamp. `Path`: the file path type.
- `import yaml`: PyYAML, the same library used for `configs/base.yaml`. YAML is used (rather than JSON) because people will read and diff this file.
- `REPO_ROOT, Config` from `src/pas/config.py`: the repository root (so the file location doesn't depend on the current directory) and the config type.

### Lines 23–29: `profile_path` and `load_profile`

```python
def profile_path(cfg: Config) -> Path:
    return REPO_ROOT / cfg.profiling.profiles_dir / cfg.hardware.profile / f"{cfg.model.name}.yaml"


def load_profile(cfg: Config) -> dict:
    path = profile_path(cfg)
    return (yaml.safe_load(path.read_text()) or {}) if path.exists() else {}   # an empty file loads as None
```

- `profile_path(cfg)`: `REPO_ROOT / "profiles" / "laptop-cpu" / "qwen2.5-0.5b-instruct.yaml"` with the defaults. `profiling.profiles_dir` is the same setting `results.py` uses for the `git_dirty` exclusion, so the two can't disagree.
- `load_profile(cfg)`: the parsed file as a dict, or `{}` if it does not exist yet (the first measurement creates it).
- `yaml.safe_load` only builds plain data (dicts, lists, strings, numbers). The non-safe loader can construct arbitrary Python objects from tags in the file, which is never needed here.
- `yaml.safe_load(...) or {}`: an existing but *empty* file is a valid YAML document with no content, and `safe_load` returns `None` for it (the comment). `None or {}` evaluates to `{}` (`or` returns its right side when the left side is false-like), so an empty file behaves like a missing one instead of crashing `update_profile` on `None.update`. `tests/test_stage3.py` checks this.

### Lines 32–36: `update_profile`: signature

```python
def update_profile(cfg: Config, section: list[str], data: dict, source: Path) -> Path:
    """Replace one (possibly nested) section of the profile file, keeping everything else.

    section=["startup", "warm_page_cache"] replaces profile["startup"]["warm_page_cache"].
    """
```

- `section` is a list of keys, a *path* into the nested YAML. `["capacity"]` replaces the whole top-level `capacity` section; `["startup", "warm_page_cache"]` replaces only one condition inside `startup`, so a cold-cache and a warm-cache measurement can sit side by side (the docstring's example).
- `data` is the summary to store, `source` the `RunDir` path it came from. It returns the profile's path so the caller can print it.

### Lines 37–38: `update_profile`: load, then refresh the header

```python
    profile = load_profile(cfg)
    profile.update({"hardware": cfg.hardware.profile, "model": cfg.model.name})
```

- `profile = load_profile(cfg)`: start from what is already in the file. This is what "keeping everything else" means: read, modify one part, write the whole file back.
- `profile.update({...})`: the top-level header holds only what is the same for every section by definition: the hardware profile and the model name, which are also what the file's path is made of. Everything that could differ between sections (backend, params, CPUs) is stored inside each section instead (next chunk).

### Lines 39–54: `update_profile`: walk the nested path and replace one section

```python
    parent = profile
    for key in section[:-1]:
        parent = parent.setdefault(key, {})
    env = source / "environment.json"   # written by RunDir when the measurement started
    measured_at = (json.loads(env.read_text())["time_utc"] if env.exists()
                   else datetime.now(UTC).isoformat(timespec="seconds"))
    parent[section[-1]] = {
        "measured_at": measured_at,   # when the data was measured, not when this file was written
        "source": str(source.relative_to(REPO_ROOT)),   # results folder holding the raw data
        # The setup THIS section was measured with. Stored per section, because
        # sections can be re-measured separately with different settings.
        "setup": {"backend": cfg.backend.kind, "image": cfg.backend.image, "params": cfg.backend.params,
                  "cpus_per_replica": cfg.hardware.cpus_per_replica,
                  "emulated_startup_delay_s": cfg.cluster.emulated_startup_delay_s},
        **data,
    }
```

- `parent = profile`, then `for key in section[:-1]: parent = parent.setdefault(key, {})`: walk down through all keys except the last. `setdefault(key, {})` returns the existing sub-dict, or inserts an empty one and returns it, so missing levels are created. For `["startup", "warm_page_cache"]`, `parent` ends at `profile["startup"]`. For `["capacity"]` the loop does nothing and `parent` stays the whole profile.
- `parent[section[-1]] = {...}`: replace (not merge) the final section. Old numbers of the same section disappear completely, so a stale value from a previous measurement can never survive next to new ones.
- `measured_at` comes from the results folder's own `environment.json` (`time_utc`, written by `RunDir` when the measurement started). It is when the data was **measured**, not when the profile file was written. These differ whenever a profile is rebuilt from existing results, which is exactly what happened at the end of Stage 3, and a provenance field that says "today" for three-day-old data would mislead. Times are UTC (e.g. `2026-10-08T17:20:34.609584+00:00` for the committed startup section; `isoformat()` keeps microseconds), so they don't depend on the machine's time zone (that run's folder name says `102034`, local time). If the folder has no `environment.json`, the current UTC time is the fallback, cut to whole seconds by `timespec="seconds"`.
- `"source": str(source.relative_to(REPO_ROOT))`: the results folder as a repository-relative path (e.g. `results/20261008-102002_startup_trial`), so it stays valid on another machine or after moving the repo. (`relative_to` raises `ValueError` if the folder is outside the repository.)
- `"setup": {...}`: the settings this section was measured with: backend kind, pinned image, backend params (such as `threads`, `parallel`, `ctx_size`, `cache_prompt`), `cpus_per_replica` and the emulated startup delay. Why per section (the comment): `startup` and `capacity` are measured by separate commands, possibly days apart and with different settings. If capacity was measured with `parallel: 4` and startup later with `parallel: 8`, each section now says which one it used; a single shared header could only describe the latest run and would mislabel the older section. `tests/test_stage3.py` checks that the params land in the section.
- `**data`: then all the summary fields.

### Lines 55–58: `update_profile`: write the file

```python
    path = profile_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(profile, sort_keys=False))
    return path
```

- `path.parent.mkdir(parents=True, exist_ok=True)`: create `profiles/laptop-cpu/` if needed; no error if it exists.
- `path.write_text(yaml.safe_dump(profile, sort_keys=False))`: write the whole profile back. `sort_keys=False` keeps insertion order (header first, then sections, and `n, mean, std, min, p10 ... max` in summaries) instead of alphabetical order, so the file reads naturally.
- `return path`.

### Design notes

- Read-modify-write of one file with one section per measurement is simple and diff-friendly: `git diff profiles/` shows exactly which numbers a new measurement changed.
- Because the file is rewritten from parsed data, any hand-written comments in it are lost on the next update. Put commentary in NOTES.md instead.
- The write is not atomic (a crash during `write_text` could leave a truncated file). It is small and committed to git, so `git checkout` recovers it.
- `startup` keys by condition (`warm_page_cache`, `cold_page_cache`, `..._emulated_45s`), so a scale-up policy can later pick the startup time that matches its real situation. This is exactly the per-condition data the scale-up/scale-down decision will need.
