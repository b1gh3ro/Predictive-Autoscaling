"""The profile file: what we measured about one model on one kind of hardware, machine-readable.

    profiles/<hardware.profile>/<model.name>.yaml

It has one section per measurement (`startup`, `capacity`). Each `pas profile`
command rewrites only its own section and records which results folder the
numbers came from. Autoscalers (capacity per replica, startup time) and the
Phase 3 simulator read this file. It is committed to git; the raw
per-request data in results/ is not.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import yaml

from pas.config import REPO_ROOT, Config


def profile_path(cfg: Config) -> Path:
    return REPO_ROOT / cfg.profiling.profiles_dir / cfg.hardware.profile / f"{cfg.model.name}.yaml"


def load_profile(cfg: Config) -> dict:
    path = profile_path(cfg)
    return (yaml.safe_load(path.read_text()) or {}) if path.exists() else {}   # an empty file loads as None


def update_profile(cfg: Config, section: list[str], data: dict, source: Path) -> Path:
    """Replace one (possibly nested) section of the profile file, keeping everything else.

    section=["startup", "warm_page_cache"] replaces profile["startup"]["warm_page_cache"].
    """
    profile = load_profile(cfg)
    profile.update({"hardware": cfg.hardware.profile, "model": cfg.model.name})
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
    path = profile_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(profile, sort_keys=False))
    return path
