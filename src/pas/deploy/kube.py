"""Long-running kubectl helpers: watch pods as they change, reach one specific pod.

Used by the startup profiler now; the scale-down research (which pod to remove,
what happens to its requests) will need the same views of individual pods.
"""

from __future__ import annotations

import json
import queue
import re
import subprocess
import threading

from pas.config import Config
from pas.deploy.manifests import APP_SELECTOR
from pas.deploy.ops import kubectl
from pas.util import PasError, Stamp, now


class PodWatcher:
    """Streams `kubectl get pods --watch` events into a queue, each stamped when it arrives.

    kubectl prints one JSON object per event ({"type": "MODIFIED", "object": <pod>}),
    pretty-printed over many lines, so the stream is decoded object by object.
    A background thread does the reading, so the main code never blocks on it.
    The API server ends a watch after a while (~30-60 min): check `alive`.
    """

    def __init__(self, cfg: Config):
        self.events: queue.Queue[tuple[Stamp, dict]] = queue.Queue()
        self.proc = subprocess.Popen(
            kubectl(cfg, "-n", cfg.cluster.namespace, "get", "pods", "-l", APP_SELECTOR,
                    "--watch", "--output-watch-events", "-o", "json"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        decoder, buf = json.JSONDecoder(), ""
        for line in self.proc.stdout:
            buf += line
            try:
                obj, end = decoder.raw_decode(buf.lstrip())
            except json.JSONDecodeError:
                continue   # object not complete yet: keep reading lines
            self.events.put((now(), obj["object"]))
            buf = buf.lstrip()[end:]

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    def drain(self) -> None:
        """Discard queued events (left over from before a run)."""
        while not self.events.empty():
            self.events.get_nowait()

    def close(self) -> None:
        self.proc.terminate()


class PortForward:
    """`kubectl port-forward` to one specific pod, so we can send requests to *that* replica.

    (Through the Service we couldn't choose which replica answers.)
    """

    def __init__(self, cfg: Config, pod: str, port: int):
        self.proc = subprocess.Popen(
            kubectl(cfg, "-n", cfg.cluster.namespace, "port-forward", f"pod/{pod}", f":{port}"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        line = self.proc.stdout.readline()   # "Forwarding from 127.0.0.1:41234 -> 8080"
        m = re.search(r"127\.0\.0\.1:(\d+)", line)
        if not m:
            self.close()
            raise PasError(f"port-forward to {pod} failed: {line.strip()}")
        self.url = f"http://127.0.0.1:{m.group(1)}"

    def close(self) -> None:
        self.proc.terminate()
