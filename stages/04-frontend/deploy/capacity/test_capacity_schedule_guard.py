#!/usr/bin/env python3
"""Schedule entry journal/progress and disabled-kind negative tests."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import identity
import maintenance
import plan_guard
import test_capacity_pg_wiring as fixture
from state import StateStore


class ScheduleGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-sched-guard-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.policy = fixture._policy(self.root, enabled=True)
        self.state_dir = self.policy.state_dir
        self.layout = identity.layout_from_root(str(self.root))
        self.snapshot = SimpleNamespace(total_bytes=1000 * 1024**3, used_bytes=100 * 1024**3,
                                        free_bytes=900 * 1024**3, inode_used=1, inode_total=10000)
        self.fresh = self._fresh()

    def _fresh(self, target_kind="file_logs", *, expires=None):
        resources = []
        for spec in self.policy.resources:
            resources.append({"resource_id": spec.resource_id, "kind": spec.kind, "root": spec.root,
                              "status": "no_op", "eligible": []})
        target = next(item for item in resources if item["kind"] == target_kind)
        target.update({"status": "planned", "requires_execution": target_kind == "pg_inbox",
                       "eligible": [{"path": "approved-only", "size_bytes": 1}] if target_kind == "file_logs"
                       else ([{"device_id": "DEV-1", "seq": 0, "ts_ms": 1}] if target_kind == "simulator_ledger" else [])})
        if target_kind == "pg_inbox":
            target.update({"pg_plan_id": "pg-plan-1", "config_sha256": "a" * 64})
        identity_data = {"status": "host_path_verified", "blocked": False, "host_path_verified": True,
                         "project_resources_verified": False,
                         "observed": identity.verify_identity(self.policy).observed}
        manifest = plan_guard.build_manifest(self.policy, identity_data, resources,
                                            budget=self.policy.raw["budgets"],
                                            now=time.time() - 2000 if expires else None)
        if expires:
            manifest["expires_at"] = int(time.time()) - 1
        return {"identity": identity_data, "mode": "plan",
                "plan_id": plan_guard.plan_id(manifest),
                "content_digest": plan_guard.content_digest(manifest),
                "manifest_sha256": plan_guard.manifest_sha256(manifest),
                "manifest": manifest, "resources": resources}

    def _journal(self, fresh, *, dirty=None):
        plan = copy.deepcopy(fresh)
        if dirty:
            dirty(plan)
        store = StateStore(str(self.state_dir), audit_retention_seconds=86400, audit_limit_bytes=64 * 1024)
        with store.lock():
            if store.incomplete_apply() is not None:
                store.finish_apply()
            store.begin_apply(fresh["plan_id"], "p1", plan=plan,
                              manifest=fresh["manifest"], manifest_sha256=fresh["manifest_sha256"])
        return store

    def _run(self, *, fresh=None, journal=None):
        fresh = fresh or self.fresh
        if journal is not None:
            with journal.lock():
                pass
        called = []
        def spy(resource, **kwargs):
            called.append(copy.deepcopy(resource))
            return {"status": "applied", "deleted": []}
        evidence = SimpleNamespace(references_complete=False, live_image_ids=set())
        with patch("maintenance.build_report", return_value=fresh), \
             patch("maintenance.discovered_layout", return_value=self.layout), \
             patch("evidence.collect_docker_evidence", return_value=evidence), \
             patch("logs.apply_logs", side_effect=spy):
            result = maintenance.run_schedule(self.policy, str(self.state_dir), self.layout,
                                              snapshot=self.snapshot, auto_apply=True)
        return result, called

    def test_legal_resume_reaches_executor_once(self):
        store = self._journal(self.fresh)
        result, called = self._run(fresh=self.fresh, journal=store)
        self.assertEqual(len(called), 1, result)
        self.assertIn(result["status"], {"applied", "partial"})

    def test_extra_candidate_in_journal_never_reaches_executor(self):
        store = self._journal(self.fresh, dirty=lambda plan: next(
            item for item in plan["resources"] if item["kind"] == "file_logs")["eligible"].append(
            {"path": "outside-approved", "size_bytes": 1}))
        result, called = self._run(fresh=self.fresh, journal=store)
        self.assertEqual(called, [], result)

    def test_changed_executor_field_never_reaches_executor(self):
        store = self._journal(self.fresh, dirty=lambda plan: next(
            item for item in plan["resources"] if item["kind"] == "file_logs").update(
            {"root_identity": {"st_dev": 1, "st_ino": 2, "realpath": "other"}}))
        result, called = self._run(fresh=self.fresh, journal=store)
        self.assertEqual(called, [], result)

    def test_expired_wrong_id_and_hash_journals_are_blocked(self):
        expired = self._fresh(expires=True)
        store = self._journal(expired)
        result, called = self._run(fresh=expired, journal=store)
        self.assertEqual(called, [], result)

        wrong = self._journal(self.fresh, dirty=lambda plan: plan.update({"plan_id": "wrong-id"}))
        result, called = self._run(fresh=self.fresh, journal=wrong)
        self.assertEqual(called, [], result)

        bad_hash = self._journal(self.fresh)
        journal = json.loads(bad_hash.journal_path.read_text(encoding="utf-8"))
        journal["manifest_sha256"] = "0" * 64
        bad_hash.journal_path.write_text(json.dumps(journal), encoding="utf-8")
        result, called = self._run(fresh=self.fresh, journal=bad_hash)
        self.assertEqual(called, [], result)

    def test_disabled_pg_or_simulator_kind_never_reaches_executor(self):
        pg = self._fresh(target_kind="pg_inbox")
        store = self._journal(pg)
        result, called = self._run(fresh=pg, journal=store)
        self.assertEqual(called, [], result)

        sim = self._fresh(target_kind="simulator_ledger")
        store = self._journal(sim)
        result, called = self._run(fresh=sim, journal=store)
        self.assertEqual(called, [], result)


if __name__ == "__main__":
    unittest.main()
