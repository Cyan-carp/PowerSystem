"""Test-only sitecustomize: hold a python child before the named command runs."""

import os
import sys
import time

target = os.environ.get("R6_HOLD_COMMAND", "")
command = sys.argv[1] if len(sys.argv) > 1 else ""
if target and (target == "any" or target == command):
    path = os.environ.get("R6_HOLD_PID_FILE", "")
    if path:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
            handle.flush()
            os.fsync(handle.fileno())
    release = os.environ.get("R6_HOLD_RELEASE", "")
    deadline = time.monotonic() + 30
    while release and not os.path.exists(release) and time.monotonic() < deadline:
        time.sleep(0.02)
