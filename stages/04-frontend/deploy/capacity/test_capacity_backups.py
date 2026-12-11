#!/usr/bin/env python3
"""P1 backup set tests; integrity alone is not a restore receipt."""

from __future__ import annotations

import hashlib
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

import backups
import identity


def policy_for(root: Path) -> identity.Policy:
    data = json.loads((HERE / "policy.json").read_text(encoding="utf-8"))
    data["identity"]["capacity_root"] = str(root / "capacity")
    data["state"]["state_dir"] = str(root / "state")
    roots = {
        "application_logs": root / "logs", "runtime_releases": root / "releases",
        "backup_sets": root / "backups", "simulator_generated": root / "simulator",
        "pg_inbox": root / "pg", "container_logs": root / "containers", "build_cache": root / "docker",
    }
    for name in roots.values():
        name.mkdir(exist_ok=True)
    (root / "capacity").mkdir(exist_ok=True)
    for item in data["resources"]:
        item["root"] = str(roots[item["resource_id"]])
    path = root / "policy.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return identity.load_policy(path)


def make_set(root: Path, name: str, verified: bool, old_days: int = 0) -> Path:
    archive = root / f"powersystem-{name}.tar.gz.gpg"
    archive.write_bytes(name.encode("utf-8"))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest = Path(str(archive) + ".manifest.json")
    manifest.write_text(json.dumps({"set": name, "archive_sha256": digest}), encoding="utf-8")
    manifest_digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    if verified:
        receipt = {"status": "ok", "isolated_restore": True, "archive_sha256": digest, "collection_manifest_sha256": manifest_digest, "collection_content_hash": manifest_digest}
        (Path(str(archive) + ".restore-verified.json")).write_text(json.dumps(receipt), encoding="utf-8")
    if old_days:
        stamp = time.time() - old_days * 86400
        os.utime(archive, (stamp, stamp))
    return archive


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-backup-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.backup_root = self.root / "backups"
        self.backup_root.mkdir()
        self.policy = policy_for(self.root)
        self.spec = next(item for item in self.policy.resources if item.kind == "backup_sets")
        self.spec = identity.ResourceSpec(self.spec.resource_id, self.spec.kind, str(self.backup_root), self.spec.extensions)
        self.layout = identity.ProjectLayout(
            root=str(self.root), production_stack=str(self.root / "stack"), releases=str(self.root / "releases"),
            log_root=str(self.root / "logs"), backup_root=str(self.backup_root),
            simulator_root=str(self.root / "simulator"), verified_resources=frozenset({"backup_sets"}),
        )

    def test_fewer_than_three_verified_sets_protect_all(self):
        make_set(self.backup_root, "20260101T000000Z", True)
        make_set(self.backup_root, "20260102T000000Z", True, old_days=20)
        plan = backups.plan_backups(self.policy, self.spec, self.layout)
        self.assertEqual(plan["status"], "blocked")
        self.assertEqual(plan["verified_sets"], 2)
        self.assertEqual(plan["eligible"], [])

    def test_unknown_sidecar_is_protected_not_deleted(self):
        for index in range(3):
            make_set(self.backup_root, f"2026010{index + 1}T000000Z", True)
        old = make_set(self.backup_root, "20251220T000000Z", True, old_days=20)
        unknown = Path(str(old) + ".unknown.sha256")
        unknown.write_text("unrelated evidence", encoding="utf-8")
        plan = backups.plan_backups(self.policy, self.spec, self.layout)
        result = backups.apply_backups(plan)
        self.assertTrue(unknown.exists())
        self.assertEqual(result["status"], "blocked")

    def test_remaining_verified_sets_are_rechecked_before_last_delete(self):
        for index in range(3):
            make_set(self.backup_root, f"2026010{index + 1}T000000Z", True)
        old = make_set(self.backup_root, "20251220T000000Z", True, old_days=20)
        plan = backups.plan_backups(self.policy, self.spec, self.layout)
        for archive in self.backup_root.glob("powersystem-202601*.tar.gz.gpg"):
            archive.unlink()
        result = backups.apply_backups(plan)
        self.assertTrue(old.exists())
        self.assertNotEqual(result["status"], "applied")

    def test_three_verified_sets_allow_older_set_to_be_planned_and_applied(self):
        for index in range(3):
            make_set(self.backup_root, f"2026010{index + 1}T000000Z", True)
        old = make_set(self.backup_root, "20251220T000000Z", True, old_days=20)
        plan = backups.plan_backups(self.policy, self.spec, self.layout)
        self.assertEqual(plan["status"], "planned")
        self.assertEqual([item["archive"] for item in plan["eligible"]], [str(old)])
        applied = backups.apply_backups(plan)
        self.assertEqual(applied["status"], "applied")
        self.assertFalse(old.exists())

    def test_missing_or_failed_receipt_is_protected(self):
        make_set(self.backup_root, "20260101T000000Z", True)
        make_set(self.backup_root, "20260102T000000Z", True)
        make_set(self.backup_root, "20260103T000000Z", False, old_days=20)
        plan = backups.plan_backups(self.policy, self.spec, self.layout)
        self.assertEqual(plan["status"], "blocked")
        self.assertEqual(plan["eligible"], [])

    def test_unverified_ownership_blocks(self):
        layout = identity.ProjectLayout(**{**self.layout.__dict__, "verified_resources": frozenset()})
        plan = backups.plan_backups(self.policy, self.spec, layout)
        self.assertEqual(plan["status"], "blocked")



    def test_cookie_pagination_reaches_all_sets_without_buffer(self):
        import budget
        if not budget.pagination_available():
            self.skipTest("Linux cookie unavailable")
        for index in range(6):
            make_set(self.backup_root, f"202601{index:02d}T000000Z", True, old_days=20 if index < 3 else 0)
        cursor = None
        eligible = []
        pages = 0
        for _ in range(20):
            plan = backups.plan_backups(self.policy, self.spec, self.layout, max_rows=2, cursor=cursor)
            cursor = plan.get("cursor_next")
            eligible.extend(plan.get("eligible", []))
            pages += 1
            if cursor is None:
                break
        else:
            self.fail("backup pagination did not finish")
        self.assertGreater(pages, 1)
        self.assertGreaterEqual(len(eligible), 3)

    def test_hash_budget_protects_without_crashing(self):
        for index in range(3):
            make_set(self.backup_root, f"2026010{index + 1}T000000Z", True)
        make_set(self.backup_root, "20251220T000000Z", True, old_days=20)
        from budget import RunBudget
        tiny = RunBudget(deadline=__import__("time").monotonic() + 30, max_entries=100, max_bytes=1)
        plan = backups.plan_backups(self.policy, self.spec, self.layout, budget=tiny)
        self.assertIn(plan["status"], {"blocked", "planned", "no_op"})
        self.assertTrue(plan.get("protected"))

    def test_spill_keeps_cursor_small_and_cleans_up(self):
        import budget
        if not budget.pagination_available():
            self.skipTest("Linux cookie unavailable")
        spill_dir = self.root / "state"
        spill_dir.mkdir()
        for index in range(6):
            make_set(self.backup_root, f"202601{index:02d}T000000Z", True, old_days=20 if index < 3 else 0)
        cursor = None
        eligible = []
        for _ in range(20):
            plan = backups.plan_backups(self.policy, self.spec, self.layout, max_rows=2,
                                        cursor=cursor, spill_dir=str(spill_dir))
            cursor = plan.get("cursor_next")
            if cursor is not None:
                self.assertTrue((spill_dir / "pending-backup_sets.ndjson").exists() or plan["eligible"])
            eligible.extend(plan.get("eligible", []))
            if cursor is None:
                break
        self.assertGreaterEqual(len(eligible), 3)
        self.assertFalse((spill_dir / "pending-backup_sets.ndjson").exists())

    def test_lost_receipt_after_plan_is_protected(self):
        for index in range(3):
            make_set(self.backup_root, f"2026010{index + 1}T000000Z", True)
        old = make_set(self.backup_root, "20251220T000000Z", True, old_days=20)
        plan = backups.plan_backups(self.policy, self.spec, self.layout)
        self.assertTrue(plan["eligible"])
        Path(str(old) + ".restore-verified.json").unlink()
        result = backups.apply_backups(plan)
        self.assertNotEqual(result["status"], "applied")
        self.assertTrue(old.exists())
if __name__ == "__main__":
    unittest.main()
