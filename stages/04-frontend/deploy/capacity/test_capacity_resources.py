#!/usr/bin/env python3
"""P0 resource identity/path/plan tests using only a private temp tree."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import identity
import report


def _default_policy_dict() -> dict:
    return json.loads((HERE / "policy.json").read_text(encoding="utf-8"))


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-resources-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.capacity = self.root / "capacity"
        self.state = self.root / "state"
        self.capacity.mkdir()
        self.logs = self.root / "logs"
        self.logs.mkdir()
        for name in ("releases", "backups", "simulator", "pg", "containers", "docker"):
            (self.root / name).mkdir()
        now = time.time()
        self.old = self.logs / "old.log"
        self.old.write_bytes(b"old-log")
        os.utime(self.old, (now - 8 * 86400, now - 8 * 86400))
        self.new = self.logs / "new.log"
        self.new.write_bytes(b"new-log")
        os.utime(self.new, (now - 2 * 86400, now - 2 * 86400))
        self.unknown = self.logs / "unknown.txt"
        self.unknown.write_bytes(b"unknown")
        os.utime(self.unknown, (now - 8 * 86400, now - 8 * 86400))
        self.escape = None
        try:
            outside = self.root / "outside.log"
            outside.write_bytes(b"outside")
            self.escape = self.logs / "escape.log"
            self.escape.symlink_to(outside)
        except OSError:
            self.escape = None

        self.machine = hashlib.sha256(b"p0-test-machine").hexdigest()
        self.fs_id = str(os.stat(self.capacity).st_dev)
        self.policy_path = self.root / "policy.json"
        data = _default_policy_dict()
        data["identity"] = {
            "hostname": platform.node(),
            "machine_id_sha256": self.machine,
            "capacity_root": str(self.capacity),
            "filesystem_id": self.fs_id,
        }
        data["state"]["state_dir"] = str(self.state)
        roots = {
            "application_logs": self.logs,
            "runtime_releases": self.root / "releases",
            "backup_sets": self.root / "backups",
            "simulator_generated": self.root / "simulator",
            "pg_inbox": self.root / "pg",
            "container_logs": self.root / "containers",
            "build_cache": self.root / "docker",
        }
        for resource in data["resources"]:
            resource["root"] = str(roots[resource["resource_id"]])
        self.policy_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.policy = identity.load_policy(self.policy_path)
        self.probe = identity.HostProbe(
            hostname=platform.node(),
            machine_id_sha256=self.machine,
            filesystem_id=self.fs_id,
            platform_name=platform.system(),
        )

    def _simulator_report(self, *, valid=True, retention_seconds=604800, run_budget=None):
        db = self.root / "simulator" / "outbox.sqlite"
        with closing(sqlite3.connect(db)) as connection:
            if valid:
                connection.executescript("""
                    CREATE TABLE generated(device_id TEXT, seq INTEGER, ts_ms INTEGER,
                                           PRIMARY KEY(device_id, seq));
                    CREATE INDEX generated_retention_idx ON generated(ts_ms, device_id, seq);
                    CREATE TABLE outbox(device_id TEXT, seq INTEGER);
                    CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
                """)
        layout = identity.ProjectLayout(
            root=str(self.root), production_stack=str(self.root / "stack"),
            releases=str(self.root / "releases"), log_root=str(self.logs),
            backup_root=str(self.root / "backups"), simulator_root=str(db.parent),
            verified_resources=frozenset({"simulator_generated"}),
        )
        raw = {**self.policy.raw, "retention": {
            **self.policy.raw["retention"], "generated": {"duration_seconds": retention_seconds},
        }}
        policy = dataclasses.replace(self.policy, raw=raw, resources=tuple(
            spec for spec in self.policy.resources if spec.resource_id == "simulator_generated"
        ))
        return report.build_report(policy, probe=self.probe, layout=layout, run_budget=run_budget)["resources"][0]

    def test_simulator_report_default_budget_uses_valid_sqlite_batch(self):
        result = self._simulator_report()
        self.assertEqual(result["status"], "no_op", result)
        self.assertEqual(result["report"]["batch"], 500)

    def test_simulator_report_retention_rounds_up_without_early_expiry(self):
        result = self._simulator_report(retention_seconds=8 * 86400 + 1)
        self.assertEqual(result["report"]["days"], 9)

    def test_simulator_missing_schema_is_local_block_not_report_crash(self):
        result = self._simulator_report(valid=False)
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(result["reason"], "simulator_ledger_report_failed")

    def test_simulator_report_does_not_start_with_no_entry_budget(self):
        from budget import RunBudget
        run = RunBudget.from_policy(self.policy, now=time.monotonic())
        run.entries = run.max_entries
        result = self._simulator_report(run_budget=run)
        self.assertTrue(result["budget_exhausted"], result)

    def test_identity_verified_and_paths_checked(self):
        check = identity.verify_identity(self.policy, probe=self.probe)
        self.assertEqual(check.status, "host_path_verified", check.reasons)
        self.assertTrue(check.host_path_verified)
        self.assertFalse(check.project_resources_verified)
        self.assertFalse(check.blocked)

    def test_plan_previews_old_log_only_and_never_deletes(self):
        before = {str(p.relative_to(self.root)) for p in self.root.rglob("*")}
        result = report.build_report(self.policy, probe=self.probe, mode="plan")
        after = {str(p.relative_to(self.root)) for p in self.root.rglob("*")}
        self.assertEqual(before, after)
        self.assertFalse(self.state.exists())
        self.assertEqual(result["apply"]["status"], "requires_confirm")
        self.assertEqual(result["actions"], [])
        logs = next(item for item in result["resources"] if item["resource_id"] == "application_logs")
        preview_paths = [item["path"] for item in logs["candidates_preview"]]
        self.assertIn(str(self.old), preview_paths)
        self.assertNotIn(str(self.new), preview_paths)
        self.assertGreaterEqual(logs["protected"].get("retention_not_reached", 0), 1)
        self.assertGreaterEqual(logs["skipped"].get("extension_not_allowed", 0), 1)
        self.assertEqual(logs["candidates_preview"][0]["decision"], "defer_p1")

    def test_plan_is_repeatable_read_only(self):
        first = report.build_report(self.policy, probe=self.probe, mode="plan")
        second = report.build_report(self.policy, probe=self.probe, mode="plan")
        self.assertEqual(first["content_digest"], second["content_digest"])
        self.assertFalse(self.state.exists())

    def test_budget_exhaustion_reported_without_writes(self):
        data = json.loads(self.policy_path.read_text(encoding="utf-8"))
        data["budgets"]["max_rows_per_round_count"] = 1
        self.policy_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        policy = identity.load_policy(self.policy_path)
        result = report.build_report(policy, probe=self.probe, mode="plan")
        logs = next(item for item in result["resources"] if item["resource_id"] == "application_logs")
        self.assertIsNotNone(logs["budget_exhausted"])

    def test_hostname_filesystem_and_machine_mismatch_block_plan(self):
        bad_host = dataclasses.replace(self.probe, hostname="not-the-policy-host")
        self.assertEqual(identity.verify_identity(self.policy, probe=bad_host).status, "mismatch")
        bad_fs = dataclasses.replace(self.probe, filesystem_id="other-fs")
        self.assertEqual(identity.verify_identity(self.policy, probe=bad_fs).status, "mismatch")
        bad_machine = dataclasses.replace(self.probe, machine_id_sha256=hashlib.sha256(b"other").hexdigest())
        self.assertEqual(identity.verify_identity(self.policy, probe=bad_machine).status, "mismatch")
        blocked = report.build_report(self.policy, probe=bad_host, mode="plan")
        self.assertEqual(blocked["status"], "blocked")

    def test_missing_machine_pin_fails_closed(self):
        data = json.loads(self.policy_path.read_text(encoding="utf-8"))
        del data["identity"]["machine_id_sha256"]
        self.policy_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        policy = identity.load_policy(self.policy_path)
        check = identity.verify_identity(policy, probe=self.probe)
        self.assertEqual(check.status, "host_path_unverified")
        self.assertTrue(check.blocked)

    def test_symlink_entry_is_skipped(self):
        if self.escape is None:
            self.skipTest("symlink creation not permitted on this host")
        result = report.build_report(self.policy, probe=self.probe, mode="plan")
        logs = next(item for item in result["resources"] if item["resource_id"] == "application_logs")
        self.assertGreaterEqual(logs["skipped"].get("symlink", 0), 1)
        self.assertNotIn(str(self.escape), [item["path"] for item in logs["candidates_preview"]])

    def test_apply_is_rejected_and_creates_no_state(self):
        completed = subprocess.run(
            [sys.executable, "-B", str(HERE / "maintenance.py"), "apply", "--policy", str(self.policy_path)],
            capture_output=True,
            text=True,
            cwd=str(HERE),
            timeout=30,
        )
        self.assertEqual(completed.returncode, 3, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["status"], "rejected")
        self.assertFalse(self.state.exists())

    def test_state_override_inside_resource_is_rejected(self):
        completed = subprocess.run(
            [
                sys.executable, "-B", str(HERE / "maintenance.py"), "plan",
                "--policy", str(self.policy_path),
                "--state-dir", str(self.logs / "state"),
            ],
            capture_output=True,
            text=True,
            cwd=str(HERE),
            timeout=30,
        )
        self.assertEqual(completed.returncode, 2)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["status"], "error")

    def test_cli_report_runs_with_verified_local_fixture(self):
        machine = identity.machine_id_sha256()
        if machine is None:
            self.skipTest("host machine id unavailable for CLI identity test")
        data = json.loads(self.policy_path.read_text(encoding="utf-8"))
        data["identity"]["machine_id_sha256"] = machine
        data["identity"]["filesystem_id"] = str(os.stat(self.capacity).st_dev)
        self.policy_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        env = dict(os.environ)
        env["CAPACITY_DOCKER_BIN"] = "__missing_docker_for_isolated_test__"
        completed = subprocess.run(
            [sys.executable, "-B", str(HERE / "maintenance.py"), "report", "--policy", str(self.policy_path)],
            capture_output=True,
            text=True,
            cwd=str(HERE),
            timeout=30,
            env=env,
        )
        self.assertEqual(completed.returncode, 2, completed.stderr or completed.stdout)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["mode"], "report")
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["identity"]["status"], "host_path_verified")
        self.assertEqual(payload["apply"]["status"], "requires_confirm")
        self.assertFalse(self.state.exists())

    def test_default_policy_reports_blocked_not_claimed_verified(self):
        default = identity.load_policy(HERE / "policy.json")
        result = report.build_report(default, mode="report")
        self.assertIn(result["status"], {"blocked", "normal", "warning", "critical", "emergency"})
        if result["identity"]["status"] != "verified":
            self.assertTrue(result["identity"]["blocked"])

    def test_identity_blocked_does_not_scan_resources(self):
        bad = dataclasses.replace(self.probe, hostname="not-the-policy-host")
        result = report.build_report(self.policy, probe=bad, mode="plan")
        logs = next(item for item in result["resources"] if item["resource_id"] == "application_logs")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(logs["status"], "blocked")
        self.assertNotIn("rows_seen", logs)
        self.assertEqual(logs.get("candidates_preview", []), [])
        self.assertIsNone(result["disk"]["total_bytes"])

    def test_resource_root_regular_file_blocks_only_that_resource(self):
        data = json.loads(self.policy_path.read_text(encoding="utf-8"))
        for resource in data["resources"]:
            if resource["resource_id"] == "application_logs":
                resource["root"] = str(self.old)
        self.policy_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        policy = identity.load_policy(self.policy_path)
        check = identity.verify_identity(policy, probe=self.probe)
        self.assertEqual(check.status, "host_path_verified")
        self.assertFalse(check.blocked)
        self.assertEqual(check.resources["application_logs"]["status"], "rejected")
        self.assertEqual(check.resources["application_logs"]["reason"], "root_not_directory")
        result = report.build_report(policy, probe=self.probe, mode="plan")
        logs = next(item for item in result["resources"] if item["resource_id"] == "application_logs")
        self.assertEqual(logs["status"], "blocked")
        self.assertEqual(logs["reason"], "root_not_directory")
        self.assertFalse(logs["scanned"])
        self.assertFalse(result["identity"]["blocked"])
        for resource in result["resources"]:
            if resource["resource_id"] != "application_logs":
                self.assertNotEqual(resource["reason"], "identity_unverified_no_scan")
        self.assertFalse(result["coverage"]["all_resources_scanned"])
        self.assertIn({"resource_id": "application_logs", "status": "blocked",
                       "reason": "root_not_directory"}, result["coverage"]["unscanned"])

    def test_project_ownership_is_not_claimed_by_path_existence(self):
        result = report.build_report(self.policy, probe=self.probe, mode="plan")
        logs = next(item for item in result["resources"] if item["resource_id"] == "application_logs")
        self.assertEqual(logs["project_ownership"], "unverified")
        self.assertFalse(result["identity"]["project_resources_verified"])
        self.assertEqual(logs["status"], "scanned")

    def test_over_limit_uses_observed_allowed_lower_bound(self):
        self.old.write_bytes(b"x" * 32)
        os.utime(self.old, (time.time() - 8 * 86400, time.time() - 8 * 86400))
        data = json.loads(self.policy_path.read_text(encoding="utf-8"))
        data["retention"]["file_logs"]["limit_bytes"] = 10
        self.policy_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        policy = identity.load_policy(self.policy_path)
        result = report.build_report(policy, probe=self.probe, mode="plan")
        logs = next(item for item in result["resources"] if item["resource_id"] == "application_logs")
        self.assertTrue(logs["over_limit"])
        self.assertEqual(logs["limit_status"], "over_limit")
        self.assertGreaterEqual(logs["allowed_observed_bytes_lower_bound"], 32)

    def test_truncated_scan_reports_lower_bound_not_complete_total(self):
        data = json.loads(self.policy_path.read_text(encoding="utf-8"))
        data["retention"]["file_logs"]["limit_bytes"] = 1
        data["budgets"]["max_rows_per_round_count"] = 1
        self.policy_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        policy = identity.load_policy(self.policy_path)
        result = report.build_report(policy, probe=self.probe, mode="plan")
        logs = next(item for item in result["resources"] if item["resource_id"] == "application_logs")
        self.assertFalse(logs["scan_complete"])
        self.assertEqual(logs["total_status"], "lower_bound")
        self.assertEqual(logs["limit_status"], "unknown_truncated")
        self.assertLessEqual(logs["rows_seen"], 1)

    def test_state_cannot_be_ancestor_or_filesystem_root(self):
        data = json.loads(self.policy_path.read_text(encoding="utf-8"))
        data["state"]["state_dir"] = str(self.root)
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self._write_policy(data))
        data = json.loads(self.policy_path.read_text(encoding="utf-8"))
        data["state"]["state_dir"] = str(Path(self.root).anchor)
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self._write_policy(data))

    def _write_policy(self, data: dict) -> Path:
        path = self.root / "policy-under-test.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def _make_directory_link(self) -> Path | None:
        target = self.root / "link-target"
        target.mkdir(exist_ok=True)
        link = self.root / "link-state"
        if link.exists() or link.is_symlink():
            return link
        try:
            link.symlink_to(target, target_is_directory=True)
            return link
        except OSError:
            pass
        if os.name == "nt":
            completed = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if completed.returncode == 0 and link.exists():
                return link
        return None

    def test_state_under_directory_link_is_rejected(self):
        link = self._make_directory_link()
        if link is None:
            self.skipTest("host cannot create symlink or junction")
        try:
            data = json.loads(self.policy_path.read_text(encoding="utf-8"))
            data["state"]["state_dir"] = str(link / "state")
            with self.assertRaises(identity.PolicyError):
                identity.load_policy(self._write_policy(data))
        finally:
            try:
                os.rmdir(link)
            except OSError:
                try:
                    link.unlink()
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
