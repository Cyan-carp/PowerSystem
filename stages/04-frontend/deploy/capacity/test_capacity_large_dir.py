#!/usr/bin/env python3
"""Large-directory multi-round scan/approval/purge using release assets."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import budget
import identity
import test_capacity_pg_wiring as fixture


class LargeDirTests(unittest.TestCase):
    def setUp(self):
        if not budget.pagination_available():
            self.skipTest("Linux getdents64 cookie required for multi-round large-dir test")
        self.temp = tempfile.TemporaryDirectory(prefix="cap-large-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.policy = fixture._policy(self.root, enabled=False)
        data = json.loads((self.root / "policy.json").read_text(encoding="utf-8"))
        data["budgets"]["page_size_count"] = 2
        data["budgets"]["max_rows_per_round_count"] = 100
        (self.root / "policy.json").write_text(json.dumps(data), encoding="utf-8")
        self.policy = identity.load_policy(self.root / "policy.json")
        layout = identity.layout_from_root(str(self.root))
        self.stack = Path(layout.production_stack)
        self.releases = Path(layout.releases)
        self.stack.mkdir(parents=True, exist_ok=True)
        self.releases.mkdir(parents=True, exist_ok=True)
        for index, name in enumerate(("r1", "r2", "r3")):
            release = self.releases / name
            release.mkdir()
            manifest = release / "manifest.json"
            manifest.write_text(json.dumps({"release": name,
                                             "parent": None if name == "r1" else f"r{index}"}),
                                encoding="utf-8")
            digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
            (self.stack / f"acceptance-{name}.json").write_text(
                json.dumps({"passed": True, "manifest_sha256": digest}), encoding="utf-8")
        active_manifest = (self.releases / "r3" / "manifest.json").read_bytes()
        (self.stack / "active.json").write_text(json.dumps({
            "release": "r3", "manifest_sha256": hashlib.sha256(active_manifest).hexdigest()}),
            encoding="utf-8")
        self.old = []
        for index in range(7):
            name = f"old-{index:02d}"
            release = self.releases / name
            release.mkdir()
            manifest = release / "manifest.json"
            manifest.write_text(json.dumps({"release": name, "parent": None,
                                             "created_at": "2020-01-01T00:00:00Z"}),
                                encoding="utf-8")
            digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
            (self.stack / f"acceptance-{name}.json").write_text(
                json.dumps({"passed": True, "manifest_sha256": digest}), encoding="utf-8")
            self.old.append(release)
        self.state = self.root / "state"
        self.state.mkdir(exist_ok=True)
        self.env = dict(os.environ)
        self.env.update({"CAPACITY_FAKE_ROOT": str(self.root),
                         "CAPACITY_DOCKER_FAKE": str(HERE / "testing_fake_docker.py"),
                         "CAPACITY_LAYOUT_ROOT": str(self.root),
                         "PYTHONDONTWRITEBYTECODE": "1",
                         "PYTHONUTF8": "1"})

    def _run(self, *args, extra_env=None):
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run([sys.executable, "-B", str(HERE / "maintenance.py"), *args,
                               "--policy", str(self.root / "policy.json")],
                              capture_output=True, text=True, cwd=str(HERE), env=env,
                              timeout=90)

    def test_multi_round_plan_approval_and_purge(self):
        plans = []
        for _ in range(20):
            run = self._run("plan", "--state-dir", str(self.state))
            self.assertIn(run.returncode, {0, 2}, run.stderr or run.stdout[-1000:])
            plan = json.loads(run.stdout)
            plans.append(plan)
            if plan.get("scan_complete"):
                break
        else:
            self.fail("multi-round scan did not complete")
        self.assertGreaterEqual(plans[-1]["scan_rounds"], 2)
        release_resource = next(item for item in plans[-1]["resources"]
                                if item["kind"] == "release_assets")
        self.assertEqual(release_resource["pagination"], "complete")
        self.assertGreaterEqual(len(release_resource["eligible"]), len(self.old))
        plan_file = self.root / "plan.json"
        plan_file.write_text(json.dumps(plans[-1]), encoding="utf-8")
        apply_run = self._run("apply", "--state-dir", str(self.state),
                              "--plan-file", str(plan_file),
                              "--confirm-plan", plans[-1]["plan_id"])
        self.assertIn(apply_run.returncode, {0, 4}, apply_run.stderr or apply_run.stdout[-1500:])
        payload = json.loads(apply_run.stdout)
        applied = next((item for item in payload.get("resources", [])
                        if item.get("kind") == "release_assets"), None)
        self.assertIsNotNone(applied, payload)
        self.assertEqual(applied["status"], "applied", payload)
        for release in self.old:
            self.assertFalse(release.exists(), release)
        for name in ("r1", "r2", "r3"):
            self.assertTrue((self.releases / name).exists(), name)

    def test_interrupted_scan_resumes_from_checkpoint(self):
        first = self._run("plan", "--state-dir", str(self.state))
        initial = json.loads(first.stdout)
        self.assertFalse(initial["scan_complete"])
        plan = initial
        for _ in range(20):
            run = self._run("plan", "--state-dir", str(self.state))
            plan = json.loads(run.stdout)
            if plan["scan_complete"]:
                break
        else:
            self.fail("checkpoint scan did not complete")
        self.assertGreaterEqual(plan.get("scan_rounds", 1), 2)
        resource = next(item for item in plan["resources"] if item["kind"] == "release_assets")
        self.assertEqual(resource["pagination"], "complete")

    def test_incomplete_plan_is_not_approvable(self):
        first = self._run("plan", "--state-dir", str(self.state))
        plan = json.loads(first.stdout)
        self.assertFalse(plan["scan_complete"])
        plan_file = self.root / "incomplete.json"
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        run = self._run("apply", "--state-dir", str(self.state), "--plan-file", str(plan_file),
                        "--confirm-plan", plan["plan_id"])
        self.assertEqual(run.returncode, 4, run.stderr or run.stdout[-1000:])
        self.assertIn(json.loads(run.stdout)["reason"], {"plan_scan_incomplete"})
        for release in self.old:
            self.assertTrue(release.exists(), release)



    def test_new_release_after_approval_is_not_deleted(self):
        plans = []
        for _ in range(20):
            plan = json.loads(self._run("plan", "--state-dir", str(self.state)).stdout)
            plans.append(plan)
            if plan.get("scan_complete"):
                break
        else:
            self.fail("scan did not complete")
        new_release = self.releases / "old-new"
        new_release.mkdir()
        (new_release / "manifest.json").write_text(json.dumps({
            "release": "old-new", "parent": None, "created_at": "2020-01-01T00:00:00Z"}),
            encoding="utf-8")
        digest = __import__("hashlib").sha256((new_release / "manifest.json").read_bytes()).hexdigest()
        (self.stack / "acceptance-old-new.json").write_text(
            json.dumps({"passed": True, "manifest_sha256": digest}), encoding="utf-8")
        plan_file = self.root / "plan-new.json"
        plan_file.write_text(json.dumps(plans[-1]), encoding="utf-8")
        run = self._run("apply", "--state-dir", str(self.state), "--plan-file", str(plan_file),
                        "--confirm-plan", plans[-1]["plan_id"])
        self.assertIn(run.returncode, {0, 4}, run.stderr or run.stdout[-1000:])
        self.assertTrue(new_release.exists(), "new release was not in approved candidate list")
        for release in self.old:
            self.assertFalse(release.exists(), release)

    def test_scan_checkpoint_write_failure_fails_closed(self):
        from unittest.mock import patch
        import report
        from budget import RunBudget
        from state import StateError, StateStore
        store = StateStore(str(self.state), audit_retention_seconds=86400, audit_limit_bytes=64 * 1024)
        layout = identity.layout_from_root(str(self.root))
        with patch.object(StateStore, "set_resource_cursor", side_effect=StateError("disk full")):
            with self.assertRaises(StateError):
                report.build_report(self.policy, mode="plan", layout=layout, state=store,
                                    run_budget=RunBudget.from_policy(self.policy))
        for release in self.old:
            self.assertTrue(release.exists(), release)

    def _complete_plan(self):
        plan = None
        for _ in range(20):
            plan = json.loads(self._run("plan", "--state-dir", str(self.state)).stdout)
            if plan.get("scan_complete"):
                return plan
        self.fail("scan did not complete")

    def test_same_name_replacement_and_new_payload_preserved(self):
        plan = self._complete_plan()
        resource = next(item for item in plan["resources"] if item["kind"] == "release_assets")
        candidate = resource["eligible"][0]
        original = Path(candidate["path"])
        manifest = (original / "manifest.json").read_bytes()
        saved = self.root / "saved-original"
        original.rename(saved)
        original.mkdir()
        (original / "manifest.json").write_bytes(manifest)
        payload = original / "new-payload.txt"
        payload.write_text("created after approval", encoding="utf-8")
        plan_file = self.root / "approved-replacement.json"
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        run = self._run("apply", "--state-dir", str(self.state), "--plan-file", str(plan_file),
                        "--confirm-plan", plan["plan_id"])
        self.assertIn(run.returncode, {0, 4}, run.stderr or run.stdout[-1000:])
        self.assertTrue(original.exists())
        self.assertTrue(payload.exists())
        self.assertEqual(payload.read_text(encoding="utf-8"), "created after approval")

    def test_outer_unapproved_candidate_is_not_executed(self):
        plan = self._complete_plan()
        resource = next(item for item in plan["resources"] if item["kind"] == "release_assets")
        candidate = resource["eligible"][0]
        target = self.releases / "unapproved-old"
        target.mkdir()
        manifest = json.dumps({"release": target.name, "parent": None,
                               "created_at": "2020-01-01T00:00:00Z"}).encode()
        (target / "manifest.json").write_bytes(manifest)
        digest = __import__("hashlib").sha256(manifest).hexdigest()
        (self.stack / "acceptance-unapproved-old.json").write_text(
            json.dumps({"passed": True, "manifest_sha256": digest}), encoding="utf-8")
        resource["eligible"].append({**candidate, "release": target.name, "path": str(target),
                                    "manifest_sha256": digest})
        plan_file = self.root / "approved-outer.json"
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        run = self._run("apply", "--state-dir", str(self.state), "--plan-file", str(plan_file),
                        "--confirm-plan", plan["plan_id"])
        self.assertIn(run.returncode, {0, 4}, run.stderr or run.stdout[-1000:])
        self.assertTrue(target.exists())

    def test_new_file_inside_approved_candidate_preserves_target(self):
        plan = self._complete_plan()
        resource = next(item for item in plan["resources"] if item["kind"] == "release_assets")
        target = Path(resource["eligible"][0]["path"])
        (target / "unapproved-payload.txt").write_text("new", encoding="utf-8")
        plan_file = self.root / "approved-new-file.json"
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        run = self._run("apply", "--state-dir", str(self.state), "--plan-file", str(plan_file),
                        "--confirm-plan", plan["plan_id"])
        self.assertIn(run.returncode, {0, 4}, run.stderr or run.stdout[-1000:])
        self.assertTrue(target.exists())
        self.assertTrue((target / "unapproved-payload.txt").exists())

    def test_scan_sudden_crash_resumes_checkpoint(self):
        crashed = self._run("plan", "--state-dir", str(self.state),
                            extra_env={"CAPACITY_TEST_CRASH_AFTER_SCAN": "1"})
        self.assertEqual(crashed.returncode, 137, crashed.stderr or crashed.stdout[-500:])
        plan = None
        for _ in range(20):
            plan = json.loads(self._run("plan", "--state-dir", str(self.state)).stdout)
            if plan.get("scan_complete"):
                break
        else:
            self.fail("scan did not resume to completion")
        self.assertGreaterEqual(plan.get("scan_rounds", 1), 2)
        for release in self.old:
            self.assertTrue(release.exists(), release)

    def test_apply_sudden_crash_after_delete_resumes(self):
        plan = self._complete_plan()
        plan_file = self.root / "crash-plan.json"
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        crashed = self._run("apply", "--state-dir", str(self.state), "--plan-file", str(plan_file),
                            "--confirm-plan", plan["plan_id"],
                            extra_env={"CAPACITY_TEST_CRASH_AFTER_FIRST_DELETE": "1"})
        self.assertEqual(crashed.returncode, 137, crashed.stderr or crashed.stdout[-500:])
        self.assertTrue((self.state / "apply-journal.json").exists())
        resumed = self._run("apply", "--state-dir", str(self.state), "--plan-file", str(plan_file),
                            "--confirm-plan", plan["plan_id"])
        self.assertIn(resumed.returncode, {0, 4}, resumed.stderr or resumed.stdout[-1000:])
        for release in self.old:
            self.assertFalse(release.exists(), release)
        for name in ("r1", "r2", "r3"):
            self.assertTrue((self.releases / name).exists(), name)

    def test_two_paginated_resources_finish_without_restart_loop(self):
        backup_root = Path(next(item.root for item in self.policy.resources if item.kind == "backup_sets"))
        backup_root.mkdir(parents=True, exist_ok=True)
        now = time.time()
        for index in range(4):
            name = f"2026010{index + 1}T000000Z"
            archive = backup_root / f"powersystem-{name}.tar.gz.gpg"
            archive.write_bytes(name.encode())
            digest = __import__("hashlib").sha256(archive.read_bytes()).hexdigest()
            manifest = Path(str(archive) + ".manifest.json")
            manifest.write_text(json.dumps({"set": name, "archive_sha256": digest}), encoding="utf-8")
            manifest_digest = __import__("hashlib").sha256(manifest.read_bytes()).hexdigest()
            Path(str(archive) + ".restore-verified.json").write_text(json.dumps({
                "status": "ok", "isolated_restore": True, "archive_sha256": digest,
                "collection_manifest_sha256": manifest_digest,
                "collection_content_hash": manifest_digest}), encoding="utf-8")
            if index == 0:
                stamp = now - 20 * 86400
                __import__("os").utime(archive, (stamp, stamp))
        plan = None
        for _ in range(20):
            run = self._run("plan", "--state-dir", str(self.state))
            plan = json.loads(run.stdout)
            if plan.get("scan_complete"):
                break
        else:
            self.fail("two-resource scan did not complete")
        self.assertLessEqual(plan["scan_rounds"], 12)
        for kind in ("release_assets", "backup_sets"):
            resource = next(item for item in plan["resources"] if item["kind"] == kind)
            self.assertEqual(resource["pagination"], "complete", kind)
    def test_new_foreign_container_mount_after_approval_is_preserved(self):
        plan = self._complete_plan()
        resource = next(row for row in plan["resources"] if row["kind"] == "release_assets")
        candidate = Path(resource["eligible"][0]["path"])
        fake = self.root / "mounted-docker.py"
        source = (HERE / "testing_fake_docker.py").read_text(encoding="utf-8")
        source = source.replace("mounts = [", "mounts = [{\"Type\": \"bind\", \"Source\": "
                                + repr(str(candidate)) + ", \"Destination\": \"/runtime\"},", 1)
        source = source.replace('"powersystem-stage4", "com.docker.compose.service"',
                                '"foreign-project", "com.docker.compose.service"')
        fake.write_text(source, encoding="utf-8")
        approved = self.root / "approved-mounted.json"
        approved.write_text(json.dumps(plan), encoding="utf-8")
        run = self._run("apply", "--state-dir", str(self.state), "--plan-file", str(approved),
                        "--confirm-plan", plan["plan_id"],
                        extra_env={"CAPACITY_DOCKER_FAKE": str(fake)})
        self.assertIn(run.returncode, {0, 4}, run.stderr or run.stdout[-1000:])
        self.assertTrue((candidate / "manifest.json").exists())
        self.assertIn("became_mounted", run.stdout)

if __name__ == "__main__":
    unittest.main()
