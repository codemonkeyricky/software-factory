"""Pretend work for the demo line: sleeps, prints progress, fails when the unit says so.

Usage: step.py STATION. The conveyor sets FACTORY_ROOT and FACTORY_UNIT. The unit's
params give "seconds" (default 3) and "always_fails" (default false). The sleep is
scaled by FACTORY_DEMO_SPEED (default 1), so tests can run the demo fast.
"""

import json
import os
import sys
import time
from pathlib import Path

STEPS = 4
DEFAULT_SECONDS = 3


def unit_params(root, unit_id):
    """The params of a unit, from the newest ledger event that sets them."""
    params = {}
    path = Path(root, "ledger", "ledger.jsonl")
    if not path.is_file():
        return params
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue  # a line still being written is skipped
        if event.get("type") == "unit" and event.get("id") == unit_id and "params" in event:
            params = event["params"] or {}
    return params


def main(argv):
    """Work for the unit's seconds, print progress, return 1 when it always fails."""
    station = argv[1] if len(argv) > 1 else "work"
    unit = os.environ.get("FACTORY_UNIT", "unit")
    params = unit_params(os.environ.get("FACTORY_ROOT", "."), unit)
    speed = float(os.environ.get("FACTORY_DEMO_SPEED", "1"))
    pause = float(params.get("seconds", DEFAULT_SECONDS)) * speed / STEPS
    for done in range(1, STEPS + 1):
        time.sleep(pause)
        print(f"FACTORY-PROGRESS {done}/{STEPS} {station} {unit}", flush=True)
    if params.get("always_fails"):
        print(f"{station} failed on purpose for {unit}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
