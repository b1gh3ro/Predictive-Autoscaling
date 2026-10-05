"""Run the generated preStop drain script under `sh` against scripted /metrics responses.

The drain hook decides when a replica may be stopped. If it says "idle" too
early, in-flight requests are aborted while the run is labelled "drain",
which silently corrupts scale-down measurements. So its behavior is tested by
executing it, with a fake `curl` on PATH that replays a sequence of responses.
"""

import os
import stat
import subprocess
import textwrap

import pytest

from pas.backends import get_backend
from pas.config import load_config

RUN, WAIT = "llamacpp:requests_processing", "llamacpp:requests_deferred"

FAKE_CURL = textwrap.dedent("""\
    #!/bin/sh
    # Each call serves the next step file; the last step repeats forever.
    n=$(cat "$FAKE/polls"); n=$((n + 1)); echo "$n" > "$FAKE/polls"
    f="$FAKE/step$n"; [ -f "$f" ] || f=$(ls "$FAKE"/step* | sort -V | tail -1)
    rc=$(head -1 "$f"); tail -n +2 "$f"; exit "$rc"
    """)


def metrics(running, waiting, labels=""):
    lines = []
    if running is not None:
        lines.append(f"{RUN}{labels} {running}")
    if waiting is not None:
        lines.append(f"{WAIT}{labels} {waiting}")
    return "# TYPE x gauge\n" + "\n".join(lines) + "\n"


def run_drain(tmp_path, steps, timeout=3.0):
    """steps: list of (curl_exit_code, body). Returns (exit_code or None if still running, polls)."""
    for i, (rc, body) in enumerate(steps, 1):
        (tmp_path / f"step{i}").write_text(f"{rc}\n{body}")
    (tmp_path / "polls").write_text("0")
    curl = tmp_path / "bin" / "curl"
    curl.parent.mkdir()
    curl.write_text(FAKE_CURL)
    curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
    script = get_backend(load_config()).drain_script(settle_s=0, poll_s=0.01)
    env = {**os.environ, "PATH": f"{curl.parent}:{os.environ['PATH']}", "FAKE": str(tmp_path)}
    try:
        rc = subprocess.run(["sh", "-c", script], env=env, timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        rc = None
    return rc, int((tmp_path / "polls").read_text())


def test_waits_until_idle(tmp_path):
    rc, polls = run_drain(tmp_path, [(0, metrics(2, 1)), (0, metrics(1, 0)), (0, metrics(0, 0))])
    assert (rc, polls) == (0, 3)


def test_queued_requests_keep_it_busy(tmp_path):
    rc, polls = run_drain(tmp_path, [(0, metrics(0, 1)), (0, metrics(0, 0))])
    assert (rc, polls) == (0, 2)


def test_transient_failure_does_not_end_drain(tmp_path):
    # HTTP error (22) and timeout (28) mid-drain must be retried, not treated as "gone".
    rc, polls = run_drain(tmp_path, [(0, metrics(2, 0)), (22, ""), (28, ""), (0, metrics(1, 0)), (0, metrics(0, 0))])
    assert (rc, polls) == (0, 5)


def test_connection_refused_means_server_gone(tmp_path):
    rc, polls = run_drain(tmp_path, [(0, metrics(2, 0)), (7, "")])
    assert (rc, polls) == (0, 2)


def test_labelled_series_are_summed(tmp_path):
    body_busy = f'{RUN}{{slot="0"}} 1\n{RUN}{{slot="1"}} 1\n{WAIT}{{model_name="a b"}} 0\n'
    rc, polls = run_drain(tmp_path, [(0, body_busy), (0, metrics(0, 0, labels='{model_name="a b"}'))])
    assert (rc, polls) == (0, 2)


@pytest.mark.parametrize("busy,idle", [("1.0", "0.0"), ("1e+00", "0e+00")])
def test_float_formats(tmp_path, busy, idle):
    rc, polls = run_drain(tmp_path, [(0, metrics(busy, idle)), (0, metrics(idle, idle))])
    assert (rc, polls) == (0, 2)


def test_missing_metric_counts_as_busy(tmp_path):
    # A renamed metric must never look idle: the script keeps waiting (the
    # Kubernetes grace period is what eventually stops it, visibly).
    rc, polls = run_drain(tmp_path, [(0, metrics(None, 0))], timeout=1.0)
    assert rc is None and polls > 5


def test_similar_metric_name_is_not_confused(tmp_path):
    # "..._processing_total" must not be read as "..._processing".
    body = f"{RUN}_total 0\n{RUN} 3\n{WAIT} 0\n"
    rc, polls = run_drain(tmp_path, [(0, body), (0, metrics(0, 0))])
    assert (rc, polls) == (0, 2)
