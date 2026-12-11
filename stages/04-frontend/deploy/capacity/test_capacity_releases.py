#!/usr/bin/env python3
"""P1 release protection/apply tests; no Docker daemon."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import identity
import releases


def policy_for(root: Path) -> identity.Policy:
    data = json.loads((HERE / "policy.json").read_text(encoding="utf-8"))
    data["identity"]["capacity_root"] = str(root / "capacity")
    data["state"]["state_dir"] = str(root / "state")
    roots = {
        "application_logs": root / "logs",
        "runtime_releases": root / "releases",
        "backup_sets": root / "backups",
        "simulator_generated": root / "simulator",
        "pg_inbox": root / "pg",
        "container_logs": root / "containers",
        "build_cache": root / "docker",
    }
    for name in roots.values():
        name.mkdir(exist_ok=True)
    (root / "capacity").mkdir(exist_ok=True)
    for item in data["resources"]:
        item["root"] = str(roots[item["resource_id"]])
    path = root / "policy.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return identity.load_policy(path)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-release-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.stack = self.root / "stack"
        self.release_root = self.stack / "releases"
        self.release_root.mkdir(parents=True)
        self.policy = policy_for(self.root)
        self.spec = next(item for item in self.policy.resources if item.kind == "release_assets")
        self.spec = identity.ResourceSpec(self.spec.resource_id, self.spec.kind, str(self.release_root), self.spec.extensions)
        self.layout = identity.ProjectLayout(
            root=str(self.root),
            production_stack=str(self.stack),
            releases=str(self.release_root),
            log_root=str(self.root / "logs"),
            backup_root=str(self.root / "backups"),
            simulator_root=str(self.root / "simulator"),
            verified_resources=frozenset({"runtime_releases"}),
        )
        for name, parent in (("r3", "r2"), ("r2", "r1"), ("r1", None)):
            path = self.release_root / name
            path.mkdir()
            manifest = {"release": name, "parent": parent, "created_at": "2026-11-01T00:00:00Z"}
            (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            digest = hashlib.sha256((path / "manifest.json").read_bytes()).hexdigest()
            (self.stack / f"acceptance-{name}.json").write_text(json.dumps({"passed": True, "manifest_sha256": digest}), encoding="utf-8")
        old = self.release_root / "r0-old"
        old.mkdir()
        (old / "manifest.json").write_text(json.dumps({"release": "r0-old", "parent": None, "created_at": "2020-01-01T00:00:00Z"}), encoding="utf-8")
        self.old = old
        manifest_bytes = (self.release_root / "r3" / "manifest.json").read_bytes()
        manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
        (self.stack / "active.json").write_text(json.dumps({"release": "r3", "manifest_sha256": manifest_digest}), encoding="utf-8")

    def test_active_and_parents_are_protected_and_old_orphan_is_eligible(self):
        digest = hashlib.sha256((self.old / "manifest.json").read_bytes()).hexdigest()
        (self.stack / "acceptance-r0-old.json").write_text(json.dumps({"passed": True, "manifest_sha256": digest}), encoding="utf-8")
        plan = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=[])
        self.assertEqual(plan["status"], "planned")
        self.assertEqual([item["release"] for item in plan["eligible"]], ["r0-old"])
        applied = releases.apply_releases(plan)
        self.assertEqual(applied["status"], "applied")
        self.assertFalse(self.old.exists())
        self.assertTrue((self.release_root / "r3").exists())
        self.assertTrue((self.release_root / "r2").exists())

    def test_release_cookie_pagination_covers_more_than_a_page(self):
        import budget
        if not budget.pagination_available():
            self.skipTest("Linux cookie unavailable")
        for index in range(11):
            name = f"old-{index:02d}"
            path = self.release_root / name
            path.mkdir()
            (path / "manifest.json").write_text(json.dumps({"release": name, "parent": None, "created_at": "2020-01-01T00:00:00Z"}), encoding="utf-8")
            digest = hashlib.sha256((path / "manifest.json").read_bytes()).hexdigest()
            (self.stack / f"acceptance-{name}.json").write_text(json.dumps({"passed": True, "manifest_sha256": digest}), encoding="utf-8")
        cursor = None
        seen = []
        eligible = []
        for _ in range(20):
            plan = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=[], max_rows=4,
                                          cursor=cursor, budget=budget.RunBudget.from_policy(self.policy))
            cursor = plan.get("cursor_next")
            seen.append(plan.get("pagination"))
            eligible.extend(plan.get("eligible", []))
            if cursor is None:
                self.assertEqual(plan["pagination"], "complete")
                self.assertGreaterEqual(len(eligible), 11)
                break
        else:
            self.fail("pagination did not finish")

    def test_tree_partial_delete_can_resume_with_manifest_preserved(self):
        import budget
        digest = hashlib.sha256((self.old / "manifest.json").read_bytes()).hexdigest()
        (self.stack / "acceptance-r0-old.json").write_text(json.dumps({"passed": True, "manifest_sha256": digest}), encoding="utf-8")
        (self.old / "a.bin").write_bytes(b"a" * 20)
        (self.old / "b.bin").write_bytes(b"b" * 20)
        plan = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=[])
        tiny = budget.RunBudget(deadline=__import__("time").monotonic() + 30, max_entries=100, max_bytes=25)
        first = releases.apply_releases(plan, budget=tiny)
        self.assertNotEqual(first["status"], "applied")
        self.assertTrue((self.old / "manifest.json").exists())
        second = releases.apply_releases(plan)
        self.assertEqual(second["status"], "applied")
        self.assertFalse(self.old.exists())

    def test_two_independent_processes_resume_partial_tree(self):
        import json
        import subprocess
        digest = hashlib.sha256((self.old / "manifest.json").read_bytes()).hexdigest()
        (self.stack / "acceptance-r0-old.json").write_text(json.dumps({"passed": True, "manifest_sha256": digest}), encoding="utf-8")
        (self.old / "a.bin").write_bytes(b"a" * 20)
        (self.old / "b.bin").write_bytes(b"b" * 20)
        plan = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=[])
        plan_path = self.root / "plan.json"
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        code = ("import json,sys;sys.path.insert(0,%r);import releases,budget;"
                "p=json.load(open(%r,encoding='utf-8'));"
                "b=budget.RunBudget(deadline=__import__('time').monotonic()+30,max_entries=100,max_bytes=int(sys.argv[1]));"
                "r=releases.apply_releases(p,budget=b);print(json.dumps({'status':r['status'],'exists':__import__('pathlib').Path(p['eligible'][0]['path']).exists()}))") % (str(HERE), str(plan_path))
        first = subprocess.run([sys.executable, "-B", "-c", code, "25"], capture_output=True, text=True, timeout=20)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertNotEqual(json.loads(first.stdout)["status"], "applied")
        self.assertTrue((self.old / "manifest.json").exists())
        second = subprocess.run([sys.executable, "-B", "-c", code, "1000000"], capture_output=True, text=True, timeout=20)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout)["status"], "applied")
        self.assertFalse(self.old.exists())

    def test_pending_blocks_all(self):
        (self.stack / "pending.json").write_text("{}", encoding="utf-8")
        plan = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=[])
        self.assertEqual(plan["status"], "blocked")
        self.assertIn("pending", plan["reason"])

    def test_live_mount_and_unknown_mount_identity_protect(self):
        plan = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=[str(self.old)])
        self.assertEqual(plan["eligible"], [])
        unknown = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=None)
        self.assertIn(unknown["status"], {"planned", "blocked"})
        self.assertIn(unknown.get("live_mount_source"), {None, "proc_mountinfo"})

    def test_symlink_release_is_not_recursed(self):
        link = self.release_root / "r-link"
        try:
            link.symlink_to(self.old, target_is_directory=True)
        except OSError:
            self.skipTest("symlink creation not permitted")
        plan = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=[])
        self.assertNotIn("r-link", [item["release"] for item in plan["eligible"]])



    def test_mountinfo_ordinary_root_does_not_block_but_bind_ancestor_does(self):
        text = ("1 0 8:1 / / rw - ext4 /dev/sda1 rw" + chr(10)
                + "2 1 8:2 /srv/live /opt rw - ext4 /dev/sdb1 rw" + chr(10))
        mounts = releases.parse_mountinfo(text)
        import os
        ordinary = [m for m in mounts if m["mountpoint"] == os.path.realpath("/")][0]
        bind = [m for m in mounts if m["mountpoint"] == os.path.realpath("/opt")][0]
        candidate = "/opt/powersystem/runtime/production-stack/releases/old"
        self.assertFalse(releases._mount_protects(candidate, ordinary))
        self.assertTrue(releases._mount_protects(candidate, bind))

    def test_release_spill_keeps_cursor_small(self):
        import budget
        if not budget.pagination_available():
            self.skipTest("Linux cookie unavailable")
        spill_dir = self.root / "state"
        spill_dir.mkdir()
        for index in range(11):
            name = f"old-{index:02d}"
            path = self.release_root / name
            path.mkdir()
            (path / "manifest.json").write_text(json.dumps({"release": name, "parent": None, "created_at": "2020-01-01T00:00:00Z"}), encoding="utf-8")
            digest = hashlib.sha256((path / "manifest.json").read_bytes()).hexdigest()
            (self.stack / f"acceptance-{name}.json").write_text(json.dumps({"passed": True, "manifest_sha256": digest}), encoding="utf-8")
        cursor = None
        eligible = []
        for _ in range(20):
            plan = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=[], max_rows=4,
                                          cursor=cursor, spill_dir=str(spill_dir),
                                          budget=budget.RunBudget.from_policy(self.policy))
            cursor = plan.get("cursor_next")
            eligible.extend(plan.get("eligible", []))
            if cursor is None:
                break
        self.assertGreaterEqual(len(eligible), 11)
        self.assertFalse((spill_dir / "pending-runtime_releases.ndjson").exists())

    def test_new_image_reference_after_plan_cannot_delete(self):
        import hashlib
        digest = hashlib.sha256((self.old / "manifest.json").read_bytes()).hexdigest()
        (self.stack / "acceptance-r0-old.json").write_text(json.dumps({"passed": True, "manifest_sha256": digest}), encoding="utf-8")
        plan = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=[], live_image_ids=[])
        self.assertTrue(plan["eligible"])
        (self.old / "manifest.json").write_text(json.dumps({"release": "r0-old", "parent": None,
                                                              "image": "sha256:newly-used"}), encoding="utf-8")
        result = releases.apply_releases(plan, live_image_ids=["sha256:newly-used"])
        self.assertNotEqual(result["status"], "applied")
        self.assertTrue(self.old.exists())
if __name__ == "__main__":
    unittest.main()
