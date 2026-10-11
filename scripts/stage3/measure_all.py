"""Run every Stage 3 measurement in sequence: replica startup, then single-replica capacity.

Takes about 1.5 hours. Keep the laptop plugged in and otherwise idle: anything
else using the CPU becomes part of the numbers. Each step writes its own
results folder and updates profiles/<hardware>/<model>.yaml.

Usage (cluster up):  uv run python scripts/stage3/measure_all.py
"""

import sys

from pas.config import load_config
from pas.deploy.cluster import restore_base_config
from pas.profiling.capacity import profile_capacity
from pas.profiling.startup import profile_startup

# Print each line as soon as it's written, even when output goes to a log file
# (Python otherwise buffers it, and the log looks stuck for minutes).
sys.stdout.reconfigure(line_buffering=True)

steps = [
    # 20 runs: some get excluded when the WSL wall clock jumps (NOTES.md, Stage 3).
    # No "cold page cache" step here: on WSL, Windows caches the virtual disk,
    # so dropping Linux's cache does not produce a real disk read (NOTES.md).
    ("replica startup", lambda: profile_startup(load_config(sets=[
        "experiment.name=stage3", "profiling.startup.runs=20"]))),
    ("capacity of one replica, via the Service", lambda: profile_capacity(load_config(sets=[
        "experiment.name=stage3"]), "cluster")),
]
try:
    for i, (title, step) in enumerate(steps, 1):
        print(f"\n=== [{i}/{len(steps)}] {title} ===", flush=True)
        step()
finally:
    restore_base_config()   # leave the cluster as the base config describes it, replica count included
    print("\nall done; cluster restored to the base config", flush=True)
