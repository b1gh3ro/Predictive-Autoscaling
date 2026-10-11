"""Stage 4 measurement: replay the default trace window against 1, 2, 3 and 4 fixed replicas, in one session.

Order 1, 2, 3, 4, 4, 3, 2, 1 ("ABBA"): every replica count runs once early and
once late in the session, so a slow steady drift of the machine (heat,
background load) affects all counts alike instead of looking like an effect of
the replica count. Every replay first re-measures the profile's reference point
(session check), so each result also records how fast the machine was at that
moment: this laptop varies ~30% between sessions (NOTES.md, Stage 3).

Takes about 3 hours (8 replays of ~20 min plus checks): run it overnight,
plugged in, Windows power mode "Best performance", nothing else running.

Usage (cluster up):  uv run python scripts/stage4/replay_fixed.py
"""

import sys

from pas.config import load_config
from pas.deploy.cluster import restore_base_config
from pas.replay import replay

# Print each line as soon as it's written, even into a log file.
sys.stdout.reconfigure(line_buffering=True)

COUNTS = [1, 2, 3, 4]               # 4 x 4 CPUs is all the laptop can host
ORDER = COUNTS + COUNTS[::-1]       # ABBA: 1, 2, 3, 4, 4, 3, 2, 1

try:
    for i, n in enumerate(ORDER, 1):
        print(f"\n=== [{i}/{len(ORDER)}] replay with {n} replica(s) ===")
        cfg = load_config(sets=["experiment.name=stage4", f"autoscaler.params.replicas={n}"])
        replay(cfg, "cluster", check=True)
finally:
    restore_base_config()   # leave the cluster as the base config describes it, replica count included
    print("cluster restored to the base config")
