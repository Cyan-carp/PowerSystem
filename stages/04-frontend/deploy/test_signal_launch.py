#!/usr/bin/env python3
"""Launch one restore case as a child whose SIGINT is catchable, and report its pid.

Invoked as a script by `test_restore_signal.sh`. The body lives in main() so the file can
also be imported by `unittest discover -p "test_*.py"` without spawning anything: there is
nothing to assert here, only a fixture to launch.
"""
import os
import subprocess
import sys
import unittest


def main():
    case = os.path.join(os.environ["R6_CASE_DIR"], "test_signal_case.sh")
    child = subprocess.Popen(["bash", case], env=os.environ.copy())
    with open(os.environ["R6_LAUNCH_PID_FILE"], "w", encoding="utf-8") as handle:
        handle.write(str(child.pid))
        handle.flush()
        os.fsync(handle.fileno())
    code = child.wait()
    status = os.environ.get("R6_LAUNCH_STATUS", "")
    if status:
        with open(status, "w", encoding="utf-8") as handle:
            handle.write(str(code))
            handle.flush()
            os.fsync(handle.fileno())
    return code


class LaunchFixtureTests(unittest.TestCase):
    def test_launcher_is_run_as_a_script(self):
        self.skipTest("launcher for the SIGINT fixture; run test_restore_signal.sh")


if __name__ == "__main__":
    sys.exit(main())
