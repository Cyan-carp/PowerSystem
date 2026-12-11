#!/usr/bin/env python3
"""Targeted real-/proc and CLI checks; run in an owned Linux PID namespace."""

from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import identity
import logs
import test_capacity_pg_wiring as fixture


class RealProcLogGapTests(unittest.TestCase):
    def setUp(self):
        # Never scan the host's process table or use pre-existing data/resources.
        if sys.platform != "linux" or os.getpid() != 1:
            self.skipTest("requires owned unshare --user --map-root-user --mount --pid --fork --mount-proc")
        self.temp = tempfile.TemporaryDirectory(prefix="cap-log-cli-gap-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        fixture._policy(self.root, enabled=False)
        self.policy_path = self.root / "policy.json"
        data = json.loads(self.policy_path.read_text(encoding="utf-8"))
        data["budgets"]["page_size_count"] = 2
        self.policy_path.write_text(json.dumps(data), encoding="utf-8")
        self.log_root = Path(identity.layout_from_root(str(self.root)).log_root)
        self.env = dict(os.environ, CAPACITY_FAKE_ROOT=str(self.root),
                        CAPACITY_DOCKER_FAKE=str(HERE / "testing_fake_docker.py"),
                        CAPACITY_LAYOUT_ROOT=str(self.root), PYTHONDONTWRITEBYTECODE="1",
                        PYTHONUTF8="1")

    def _file(self, name, age_days=8):
        path = self.log_root / name
        path.write_bytes((name + "\n").encode())
        stamp = time.time() - age_days * 86400
        os.utime(path, (stamp, stamp))
        return path

    def _hold_open(self, path):
        process = subprocess.Popen(
            [sys.executable, "-B", "-c",
             "import sys; f=open(sys.argv[1], 'rb'); print('ready', flush=True); sys.stdin.read()",
             str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=self.env)
        def close():
            if process.poll() is None:
                process.communicate(timeout=10)
            else:
                process.communicate()
        self.addCleanup(close)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(10), "holder failed to become ready")
        self.assertEqual(process.stdout.readline().strip(), "ready")
        return process

    def _cli(self, *args):
        run = subprocess.run([sys.executable, "-B", str(HERE / "maintenance.py"), *args,
                              "--policy", str(self.policy_path)], cwd=HERE, env=self.env,
                             capture_output=True, text=True, timeout=60)
        self.assertIn(run.returncode, (0, 2, 4), run.stderr or run.stdout)
        payload = json.loads(run.stdout)
        self.assertNotEqual(payload.get("status"), "error", payload)
        return run.returncode, payload

    def _plan(self):
        for _ in range(20):
            _, plan = self._cli("plan", "--state-dir", str(self.root / "state"))
            if plan.get("scan_complete"):
                path = self.root / "approved-plan.json"
                path.write_text(json.dumps(plan), encoding="utf-8")
                self.assertGreaterEqual(plan["scan_rounds"], 2)
                return plan, path
        self.fail("owned fixture did not finish multi-round scan")

    @staticmethod
    def _resource(payload):
        return next(item for item in payload["resources"] if item.get("kind") == "file_logs")

    def _evidence(self, label, payload):
        target = os.environ.get("CAPACITY_LOG_GAP_EVIDENCE_DIR")
        if target:
            directory = Path(target)
            directory.mkdir(parents=True, exist_ok=True)
            (directory / (label + ".json")).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def test_real_proc_distinguishes_closed_and_open(self):
        closed = self._file("closed.log.1")
        opened = self._file("opened.log.1")
        self._hold_open(opened)
        checker = logs.default_open_checker()
        self.assertIs(checker(str(closed)), False, "real /proc must prove the closed fixture")
        self.assertIs(checker(str(opened)), True)

    def test_unreadable_proc_stays_fail_closed(self):
        with patch.object(logs.os, "scandir", side_effect=PermissionError("owned test denial")):
            self.assertIsNone(logs.linux_open_paths())

    def test_cli_physically_deletes_only_closed_old_rotated_file(self):
        closed = self._file("closed.log.1")
        opened = self._file("opened.log.1")
        recent = self._file("recent.log.1", age_days=0)
        base = self._file("active.log")
        self._hold_open(opened)
        plan, path = self._plan()
        eligible = [item["path"] for item in self._resource(plan)["eligible"]]
        self.assertEqual(eligible, [str(closed)], self._resource(plan))
        _, applied = self._cli("apply", "--state-dir", str(self.root / "state"),
                               "--plan-file", str(path), "--confirm-plan", plan["plan_id"])
        resource = self._resource(applied)
        self.assertEqual(resource["status"], "applied", resource)
        self.assertEqual(resource["deleted"], [str(closed)])
        self.assertFalse(closed.exists())
        for protected in (opened, recent, base):
            self.assertTrue(protected.is_file(), str(protected))
        self._evidence("closed-delete", {"plan": plan, "apply": applied,
                       "physical_check": {"closed_absent": True, "open_recent_base_present": True}})

    def test_cli_reopened_after_approval_is_preserved(self):
        reopened = self._file("reopened.log.1")
        for index in range(3):
            self._file(f"recent-{index}.log.1", age_days=0)
        plan, path = self._plan()
        self.assertEqual([item["path"] for item in self._resource(plan)["eligible"]], [str(reopened)])
        self._hold_open(reopened)
        _, applied = self._cli("apply", "--state-dir", str(self.root / "state"),
                               "--plan-file", str(path), "--confirm-plan", plan["plan_id"])
        resource = self._resource(applied)
        self.assertEqual(resource["deleted"], [])
        self.assertEqual(resource["skipped_apply"], [
            {"path": str(reopened), "reason": "open_state_unverified_or_open"}])
        self.assertTrue(reopened.is_file())
        self._evidence("reopened-protected", {"plan": plan, "apply": applied,
                       "physical_check": {"reopened_present": True}})


if __name__ == "__main__":
    unittest.main()
