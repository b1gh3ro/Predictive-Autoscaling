"""Run every Stage 3 measurement in sequence: startup (warm and cold page cache), then capacity.

Takes about an hour. Keep the laptop plugged in and otherwise idle: anything
else using the CPU becomes part of the numbers. Each step writes its own
results folder and updates profiles/<hardware>/<model>.yaml.

Usage (cluster up):  uv run python scripts/stage3/measure_all.py
"""

from pas.config import load_config
from pas.deploy.cluster import apply_model_server
from pas.profiling.capacity import profile_capacity
from pas.profiling.startup import profile_startup

steps = [
    ("startup, model file cached in RAM", lambda: profile_startup(load_config(sets=[
        "experiment.name=stage3"]))),
    ("startup, model file read from disk", lambda: profile_startup(load_config(sets=[
        "experiment.name=stage3", "profiling.startup.drop_page_cache=true"]))),
    ("capacity of one replica, via the Service", lambda: profile_capacity(load_config(sets=[
        "experiment.name=stage3"]), "cluster")),
]
try:
    for i, (title, step) in enumerate(steps, 1):
        print(f"\n=== [{i}/{len(steps)}] {title} ===", flush=True)
        step()
finally:
    apply_model_server(load_config())   # leave the cluster as the base config describes it
    print("\nall done; cluster restored to the base config", flush=True)
