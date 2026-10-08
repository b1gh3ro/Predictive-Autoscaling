"""Results folders: every measurement is saved with everything needed to reproduce and trust it.

Layout of one run:  results/<YYYYmmdd-HHMMSS>_<kind>_<experiment name>/
  config.yaml         the fully resolved config (base + overrides)
  environment.json    machine state: git commit, power source, CPU, versions, ...
  *.jsonl / *.json    the measurements themselves (one JSON object per line in .jsonl)

Folders are never reused or overwritten: a name that already exists gets a
numeric suffix.
"""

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

    def write_json(self, name: str, obj) -> Path:
        p = self.path / name
        p.write_text(json.dumps(obj, indent=2, default=str) + "\n")
        return p

    def append_jsonl(self, name: str, obj) -> None:
        """Append one record as a line. Written as we go, so a crash keeps everything measured so far."""
        with open(self.path / name, "a") as f:
            f.write(json.dumps(obj, default=str) + "\n")


def power_source() -> str:
    """'ac', 'battery' or 'unknown'.

    On WSL2 the battery belongs to Windows, so ask Windows (Win32_Battery:
    BatteryStatus 1 = discharging, 2 = on AC). On plain Linux, read
    /sys/class/power_supply. A desktop or server without a battery is 'ac'.
    """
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


def _git(*args: str) -> str:
    return run(["git", "-C", str(REPO_ROOT), *args], echo=False, capture=True, check=False).stdout.strip()


def environment_snapshot(cfg: Config) -> dict:
    """Everything about the machine and code that could change a measurement."""
    cpu_model = next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                      if line.startswith("model name")), platform.processor())
    mem_kb = next(int(line.split()[1]) for line in Path("/proc/meminfo").read_text().splitlines()
                  if line.startswith("MemTotal"))
    model = cfg.model.local_path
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
        "docker_version": (run(["docker", "version", "--format", "{{.Server.Version}}"],
                               echo=False, capture=True, check=False).stdout.strip()
                           if shutil.which("docker") else None),   # e.g. a GPU node without Docker
        "backend_image": cfg.backend.image,
        "model_file": str(model),
        "model_sha256": file_sha256(model) if model.exists() else None,
        "emulated_startup_delay_s": cfg.cluster.emulated_startup_delay_s,
    }
