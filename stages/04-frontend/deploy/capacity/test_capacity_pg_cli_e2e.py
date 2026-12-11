#!/usr/bin/env python3
"""True unified CLI PG plan/apply/resume tests with a controlled subprocess adapter."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import closing
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import identity
import test_capacity_pg_wiring as fixture


FAKE_MODULE = r'''
import hashlib
import json
import os
import pathlib

ROOT = pathlib.Path(os.environ["CAPACITY_FAKE_PG_ROOT"])

def config_fingerprint(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

def _log(entry):
    with (ROOT / "pg-calls.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")

def invoke_pg(config, *, mode, budget=None, confirm_plan=None):
    fingerprint = config_fingerprint(config)
    _log({"mode": mode, "confirm": confirm_plan})
    if mode == "plan":
        counter_path = ROOT / "pg-plan-counter"
        value = int(counter_path.read_text()) if counter_path.exists() else 0
        value += 1
        counter_path.write_text(str(value))
        return {"schema_version": 1, "resource_id": "pg_inbox", "status": "planned",
                "plan_id": "pg-plan-" + str(value), "counts": {"days": 0},
                "budget": {"seconds": 30}, "reclaim": {"os_bytes_released": 0},
                "blocked_reasons": [], "audit_id": "1/2026-12-05/1",
                "config_sha256": fingerprint}
    if mode == "apply":
        marker = ROOT / "pg-partial-once"
        if os.environ.get("CAPACITY_FAKE_PG_PARTIAL") == "1" and not marker.exists():
            marker.write_text("done")
            return {"schema_version": 1, "resource_id": "pg_inbox",
                    "status": "budget_exhausted", "plan_id": confirm_plan,
                    "counts": {"deleted_rows": 4}, "budget": {"seconds": 30},
                    "reclaim": {"os_bytes_released": 0}, "blocked_reasons": [],
                    "audit_id": "1/2026-12-05/1", "config_sha256": fingerprint}
        return {"schema_version": 1, "resource_id": "pg_inbox", "status": "applied",
                "plan_id": confirm_plan, "counts": {"deleted_rows": 8},
                "budget": {"seconds": 30}, "reclaim": {"os_bytes_released": 0},
                "blocked_reasons": [], "audit_id": "1/2026-12-05/1",
                "config_sha256": fingerprint}
    return {"schema_version": 1, "resource_id": "pg_inbox", "status": "blocked",
            "plan_id": confirm_plan, "config_sha256": fingerprint,
            "blocked_reasons": ["unknown_mode"]}
'''


class PgCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-pg-cli-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.policy = fixture._policy(self.root, enabled=True)
        self.module = self.root / "capacity_fake_pg.py"
        self.module.write_text(FAKE_MODULE, encoding="utf-8")
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(exist_ok=True)
        self.old_env = {key: os.environ.get(key) for key in
                        ("CAPACITY_FAKE_ROOT", "CAPACITY_DOCKER_FAKE", "CAPACITY_LAYOUT_ROOT",
                         "CAPACITY_PG_MODULE", "CAPACITY_FAKE_PG_ROOT", "CAPACITY_FAKE_PG_PARTIAL",
                         "PYTHONPATH")}
        os.environ.update({"CAPACITY_FAKE_ROOT": str(self.root),
                           "CAPACITY_DOCKER_FAKE": str(HERE / "testing_fake_docker.py"),
                           "CAPACITY_LAYOUT_ROOT": str(self.root),
                           "CAPACITY_PG_MODULE": "capacity_fake_pg",
                           "CAPACITY_FAKE_PG_ROOT": str(self.root)})
        old_path = os.environ.get("PYTHONPATH")
        os.environ["PYTHONPATH"] = str(self.root) + (os.pathsep + old_path if old_path else "")
        self.addCleanup(self._restore)

    def _restore(self):
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _run(self, *args):
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run([sys.executable, "-B", str(HERE / "maintenance.py"), *args,
                               "--policy", str(self.root / "policy.json")],
                              capture_output=True, text=True, cwd=str(HERE), env=env, timeout=90)

    def test_plan_apply_uses_approved_pg_child_plan_and_resumes_partial(self):
        plan_run = self._run("plan", "--state-dir", str(self.state_dir))
        self.assertEqual(plan_run.returncode, 0, plan_run.stderr or plan_run.stdout[-1500:])
        plan = json.loads(plan_run.stdout)
        pg = next(item for item in plan["resources"] if item["kind"] == "pg_inbox")
        self.assertEqual(pg["status"], "planned")
        self.assertEqual(pg["pg_plan_id"], "pg-plan-1")
        self.assertTrue(pg["requires_execution"])
        plan_file = self.root / "pg-plan.json"
        plan_file.write_text(plan_run.stdout, encoding="utf-8")
        os.environ["CAPACITY_FAKE_PG_PARTIAL"] = "1"
        first = self._run("apply", "--state-dir", str(self.state_dir), "--plan-file", str(plan_file),
                          "--confirm-plan", plan["plan_id"])
        self.assertIn(first.returncode, {0, 4}, first.stderr or first.stdout[-1500:])
        first_payload = json.loads(first.stdout)
        self.assertEqual(first_payload["status"], "partial", first_payload)
        pg_first = next(item for item in first_payload.get("resources", [])
                        if item.get("kind") == "pg_inbox")
        self.assertEqual(pg_first["status"], "partial")
        self.assertEqual(pg_first["counts"], {"deleted_rows": 4})
        calls = [json.loads(line) for line in (self.root / "pg-calls.jsonl").read_text().splitlines()]
        self.assertEqual([call["mode"] for call in calls].count("plan"), 1)
        self.assertEqual(calls[-1]["mode"], "apply")
        self.assertEqual(calls[-1]["confirm"], "pg-plan-1")
        second = self._run("apply", "--state-dir", str(self.state_dir), "--plan-file", str(plan_file),
                           "--confirm-plan", plan["plan_id"])
        self.assertIn(second.returncode, {0, 4}, second.stderr or second.stdout[-1500:])
        second_payload = json.loads(second.stdout)
        pg_second = next((item for item in second_payload.get("resources", [])
                          if item.get("kind") == "pg_inbox"), None)
        self.assertIsNotNone(pg_second, second_payload)
        self.assertEqual(pg_second["status"], "applied", second_payload)
        calls = [json.loads(line) for line in (self.root / "pg-calls.jsonl").read_text().splitlines()]
        self.assertEqual([call["mode"] for call in calls].count("plan"), 1)
        self.assertEqual(calls[-1]["mode"], "apply")
        self.assertEqual(calls[-1]["confirm"], "pg-plan-1")

    def test_schedule_resumes_approved_pg_child_without_replanning(self):
        data = json.loads((self.root / "policy.json").read_text(encoding="utf-8"))
        data["schedule"].update(auto_apply_enabled=True, auto_apply_pg_enabled=True)
        (self.root / "policy.json").write_text(json.dumps(data), encoding="utf-8")
        planned = self._run("plan", "--state-dir", str(self.state_dir))
        self.assertEqual(planned.returncode, 0, planned.stderr or planned.stdout[-1500:])
        plan = json.loads(planned.stdout)
        plan_file = self.root / "pg-plan.json"
        plan_file.write_text(planned.stdout, encoding="utf-8")
        os.environ["CAPACITY_FAKE_PG_PARTIAL"] = "1"
        first = self._run("apply", "--state-dir", str(self.state_dir), "--plan-file", str(plan_file),
                          "--confirm-plan", plan["plan_id"])
        self.assertEqual(json.loads(first.stdout)["resources"][0]["status"], "partial")
        resumed = self._run("schedule", "--state-dir", str(self.state_dir))
        result = json.loads(resumed.stdout)
        calls = [json.loads(line) for line in (self.root / "pg-calls.jsonl").read_text().splitlines()]
        self.assertEqual([call["mode"] for call in calls].count("plan"), 1, calls)
        self.assertEqual(calls[-1], {"mode": "apply", "confirm": "pg-plan-1"})
        self.assertEqual(next(item for item in result["resources"] if item["kind"] == "pg_inbox")["status"], "applied")

    def test_disabled_pg_is_never_called(self):
        data = json.loads((self.root / "policy.json").read_text(encoding="utf-8"))
        data["pg"]["enabled"] = False
        (self.root / "policy.json").write_text(json.dumps(data), encoding="utf-8")
        plan_run = self._run("plan", "--state-dir", str(self.state_dir))
        self.assertIn(plan_run.returncode, {0, 2}, plan_run.stderr)
        self.assertFalse((self.root / "pg-calls.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
