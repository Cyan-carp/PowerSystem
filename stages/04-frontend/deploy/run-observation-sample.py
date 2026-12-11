"""Run a fixed observation collector, including a cooldown after failures."""

import os
from pathlib import Path
import sys
import time


COLLECTOR_INTERVALS = {"disk-breakdown": 300, "queue-snapshot": 60}
DASHBOARD = Path("/var/lib/powersystem-capacity/dashboard")
REQUESTS = Path("/run/powersystem-observation-requests")
REQUEST_MAX_AGE_SECONDS = 60


def main():
    name = sys.argv[1]
    interval = COLLECTOR_INTERVALS[name]
    # Do not replay requests left behind while the host unit was unavailable.
    try:
        request_time = (REQUESTS / f"{name}.request").lstat().st_mtime
    except FileNotFoundError:
        return
    if time.time() - request_time >= REQUEST_MAX_AGE_SECONDS:
        return

    attempt = DASHBOARD / f".{name}.attempt"
    DASHBOARD.mkdir(parents=True, exist_ok=True)
    try:
        if time.time() - attempt.stat().st_mtime < interval:
            return
    except FileNotFoundError:
        pass

    attempt.touch()
    script = Path(__file__).with_name(f"{name}.py")
    os.execv(sys.executable, [sys.executable, str(script)])


if __name__ == "__main__":
    main()
