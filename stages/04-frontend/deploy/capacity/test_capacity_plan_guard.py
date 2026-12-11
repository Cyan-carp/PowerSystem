#!/usr/bin/env python3
"""Immutable plan digest, TTL and tamper negative tests."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import identity
import plan_guard
import report
import test_capacity_cli_e2e as fixture


class PlanGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-guard-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.policy, self.db = fixture.build_fixture(self.root)
        self.old_env = {key: os.environ.get(key) for key in
                        ("CAPACITY_FAKE_ROOT", "CAPACITY_DOCKER_FAKE", "CAPACITY_LAYOUT_ROOT")}
        os.environ["CAPACITY_FAKE_ROOT"] = str(self.root)
        os.environ["CAPACITY_DOCKER_FAKE"] = str(HERE / "testing_fake_docker.py")
        os.environ["CAPACITY_LAYOUT_ROOT"] = str(self.root)
        self.addCleanup(self._restore)
        from evidence import collect_docker_evidence
        from budget import RunBudget
        layout = identity.layout_from_root(str(self.root))
        self.layout = layout
        self.evidence = collect_docker_evidence(self.policy, budget=RunBudget.from_policy(self.policy))
        self.plan = report.build_report(self.policy, mode="plan", layout=layout,
                                        docker_evidence=self.evidence)
        check = identity.verify_identity(self.policy)
        self.identity = {"status": check.status, "blocked": check.blocked,
                         "host_path_verified": check.host_path_verified,
                         "project_resources_verified": check.project_resources_verified,
                         "reasons": list(check.reasons), "observed": check.observed}

    def _restore(self):
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _redigest(self, plan):
        plan["plan_id"] = plan_guard.plan_id(plan["manifest"])
        plan["manifest_sha256"] = plan_guard.manifest_sha256(plan["manifest"])

    def test_valid_plan_passes(self):
        plan_guard.validate_plan(self.plan, self.policy, self.identity, now=time.time())
        self.assertEqual(self.plan["expires_at"], self.plan["manifest"]["expires_at"])

    def test_tampered_candidate_or_path_is_rejected_even_with_new_digest(self):
        tampered = json.loads(json.dumps(self.plan))
        manifest = tampered["manifest"]
        target = manifest["resources"][0]
        target["eligible"] = [{"path": str(self.root / "outside"), "size_bytes": 1}]
        target["root"] = str(self.root / "outside")
        self._redigest(tampered)
        with self.assertRaises(plan_guard.PlanError):
            plan_guard.validate_plan(tampered, self.policy, self.identity, now=time.time())

    def test_tampered_budget_and_retention_are_rejected(self):
        for section, field, value in (("budget", "round_budget_seconds", 99),
                                      ("retention", "generated", {"duration_seconds": 1})):
            tampered = json.loads(json.dumps(self.plan))
            tampered["manifest"][section][field] = value
            self._redigest(tampered)
            with self.assertRaises(plan_guard.PlanError):
                plan_guard.validate_plan(tampered, self.policy, self.identity, now=time.time())

    def test_identity_is_compared_not_overwritten(self):
        changed = {**self.identity, "observed": {**self.identity["observed"], "hostname": "other"}}
        with self.assertRaises(plan_guard.PlanError):
            plan_guard.validate_plan(self.plan, self.policy, changed, now=time.time())

    def test_expired_plan_is_rejected(self):
        tampered = json.loads(json.dumps(self.plan))
        tampered["manifest"]["expires_at"] = int(time.time()) - 1
        self._redigest(tampered)
        tampered["expires_at"] = tampered["manifest"]["expires_at"]
        with self.assertRaises(plan_guard.PlanError):
            plan_guard.validate_plan(tampered, self.policy, self.identity, now=time.time())

    def test_oversize_and_symlink_plan_are_rejected_before_read(self):
        oversized = self.root / "oversized.json"
        with oversized.open("wb") as handle:
            handle.truncate(plan_guard.MAX_PLAN_BYTES + 1)
        with self.assertRaises(plan_guard.PlanError):
            plan_guard.load_plan_file(oversized)
        if os.name == "nt":
            return
        link = self.root / "link.json"
        target = self.root / "target.json"
        target.write_text(json.dumps(self.plan), encoding="utf-8")
        link.symlink_to(target)
        with self.assertRaises(plan_guard.PlanError):
            plan_guard.load_plan_file(link)

    def test_journal_manifest_validation_does_not_need_progress_resources(self):
        journal_plan = {"mode": "plan", "plan_id": self.plan["plan_id"],
                        "manifest": self.plan["manifest"],
                        "manifest_sha256": self.plan["manifest_sha256"]}
        plan_guard.validate_plan(journal_plan, self.policy, self.identity, now=time.time(),
                                 require_content_digest=False)



    def test_journal_progress_cannot_add_candidates(self):
        progress = json.loads(json.dumps(self.plan))
        target = next(item for item in progress["resources"] if item["resource_id"] == "simulator_generated")
        target["eligible"] = [{"device_id": "DEV-X", "seq": 999, "ts_ms": 1}]
        with self.assertRaises(plan_guard.PlanError):
            plan_guard.validate_progress(progress, self.plan["manifest"])

    def test_schedule_allowed_kinds_are_applied_before_manifest(self):
        plan = report.build_report(self.policy, mode="plan", layout=self.layout,
                                   docker_evidence=self.evidence, auto_apply_kinds={"file_logs"})
        simulator = next(item for item in plan["resources"] if item["kind"] == "simulator_ledger")
        self.assertEqual(simulator["status"], "protected")
        manifest_resource = next(item for item in plan["manifest"]["resources"]
                                 if item["resource_id"] == "simulator_generated")
        self.assertEqual(manifest_resource["status"], "protected")
        self.assertEqual(plan["plan_id"], plan_guard.plan_id(plan["manifest"]))

    def test_validity_renewal_changes_approval_but_not_content(self):
        original_content = self.plan["content_digest"]
        original_id = self.plan["plan_id"]
        changed = json.loads(json.dumps(self.plan))
        changed["manifest"]["created_at"] = int(self.plan["manifest"]["created_at"]) + 10
        changed["manifest"]["expires_at"] = int(self.plan["manifest"]["expires_at"]) + 10
        self.assertEqual(plan_guard.content_digest(changed["manifest"]), original_content)
        self.assertNotEqual(plan_guard.plan_id(changed["manifest"]), original_id)

    def test_excessive_ttl_is_rejected(self):
        changed = json.loads(json.dumps(self.plan))
        changed["manifest"]["expires_at"] = int(changed["manifest"]["created_at"]) + 7200
        changed["plan_id"] = plan_guard.plan_id(changed["manifest"])
        changed["manifest_sha256"] = plan_guard.manifest_sha256(changed["manifest"])
        changed["content_digest"] = plan_guard.content_digest(changed["manifest"])
        with self.assertRaises(plan_guard.PlanError):
            plan_guard.validate_plan(changed, self.policy, self.identity, now=time.time())
if __name__ == "__main__":
    unittest.main()
