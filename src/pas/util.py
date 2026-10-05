"""Small helpers shared across the package: user-facing errors, shell commands, polling."""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable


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
