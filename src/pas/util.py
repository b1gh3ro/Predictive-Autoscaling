"""Small helpers shared across the package: user-facing errors, shell commands, polling."""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import httpx


class Stamp(NamedTuple):
    """A moment, read from two clocks at once.

    wall  time.time(): comparable with timestamps from other programs (server
          logs, Prometheus), but it can jump when the system clock is corrected
          (WSL re-syncs with Windows; NOTES.md, Stage 3).
    mono  time.monotonic(): never jumps, so durations are computed from it.
    """

    wall: float
    mono: float

    @property
    def offset(self) -> float:
        """wall - mono. Constant unless the wall clock jumped, so a change in it reveals a jump."""
        return self.wall - self.mono


def now() -> Stamp:
    return Stamp(time.time(), time.monotonic())


class PasError(Exception):
    """An expected failure with a message meant for the user (missing model, wrong cluster, ...).

    `pas` prints the message and exits with status 1, without a Python traceback.
    Unexpected bugs still raise ordinary exceptions and show the full traceback.
    """


def run(cmd: list[str], *, input: str | None = None, check: bool = True,
        echo: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    """Run a command.

    echo     print the command first, so you can see (and copy) what pas does.
    capture  collect stdout/stderr as text (for commands whose output we parse)
             instead of letting them stream to the terminal.
    check    raise CalledProcessError if the command fails.
    """
    if echo:
        print("  $ " + " ".join(cmd))
    # Flush our own output first, or (when redirected to a file) it appears
    # after the subprocess's output, which writes straight to the file.
    sys.stdout.flush()
    return subprocess.run(cmd, input=input, text=True, check=check, capture_output=capture)


def download(url: str, path: Path) -> None:
    """Download `url` to `path`, streaming 1 MiB at a time (never the whole file in RAM).

    It writes to `<path>.part` and renames at the end; rename is atomic, so a
    half-downloaded file can never be mistaken for a complete one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    print(f"downloading {url}")
    with httpx.stream("GET", url, follow_redirects=True, timeout=60) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for block in r.iter_bytes(1 << 20):
                f.write(block)
    tmp.rename(path)
    print(f"saved {path} ({path.stat().st_size / 1e6:.0f} MB)")


def wait_until(check: Callable[[], bool], timeout_s: float, interval_s: float,
               retry_on: tuple[type[BaseException], ...] = ()) -> bool:
    """Call `check()` every `interval_s` until it returns True (-> True) or `timeout_s` passes (-> False).

    Exceptions listed in `retry_on` count as "not yet", for example a server
    that isn't listening yet. Any other exception propagates.
    """
    # monotonic: a clock that never jumps backwards, unlike wall-clock time.
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if check():
                return True
        except retry_on:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval_s)
