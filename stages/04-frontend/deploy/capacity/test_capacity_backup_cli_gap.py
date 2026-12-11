#!/usr/bin/env python3
"""CLI gap test: multi-round backup-set scan, approval and physical purge.

The restore receipts here are synthetic metadata; passing this test proves the
CLI's plan binding and physical delete path, not a real isolated restore.
"""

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

ARTIFACT_DIR = os.environ.get("CAPACITY_GAP_ARTIFACT_DIR") or None


def _dump(name: str, payload) -> None:
    if not ARTIFACT_DIR:
        return
    target = Path(ARTIFACT_DIR)
    target.mkdir(parents=True, exist_ok=True)
    (target / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                               encoding="utf-8")


class BackupCliGapTests(unittest.TestCase):
    def setUp(self):
        if not budget.pagination_available():
            self.skipTest("Linux getdents64 cookie required for multi-round backup CLI test")
        self.temp = tempfile.TemporaryDirectory(prefix="cap-backup-gap-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.policy = fixture._policy(self.root, enabled=False)
        data = json.loads((self.root / "policy.json").read_text(encoding="utf-8"))
        data["budgets"]["page_size_count"] = 4
        data["budgets"]["max_rows_per_round_count"] = 200
        (self.root / "policy.json").write_text(json.dumps(data), encoding="utf-8")
        self.policy = identity.load_policy(self.root / "policy.json")
        layout = identity.layout_from_root(str(self.root))
        self.stack = Path(layout.production_stack)
        self.releases = Path(layout.releases)
        self.backups = Path(layout.backup_root)
        self.stack.mkdir(parents=True, exist_ok=True)
        self.releases.mkdir(parents=True, exist_ok=True)
        self.backups.mkdir(parents=True, exist_ok=True)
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
        self.recent = []
        for name in ("20261128T000000Z", "20261129T000000Z", "20261130T000000Z"):
            self.recent.append(self._write_set(name, age_days=0))
        self.old = []
        for name in ("20261101T000000Z", "20261102T000000Z", "20261103T000000Z",
                     "20261104T000000Z", "20261105T000000Z"):
            self.old.append(self._write_set(name, age_days=20))
        self.unverified = self._write_set("20261031T000000Z", age_days=20, verified=False)
        self.state = self.root / "state"
        self.state.mkdir(exist_ok=True)
        self.env = dict(os.environ)
        self.env.update({"CAPACITY_FAKE_ROOT": str(self.root),
                         "CAPACITY_DOCKER_FAKE": str(HERE / "testing_fake_docker.py"),
                         "CAPACITY_LAYOUT_ROOT": str(self.root),
                         "PYTHONDONTWRITEBYTECODE": "1",
                         "PYTHONUTF8": "1"})

    def _write_set(self, name: str, *, age_days: int, verified: bool = True) -> Path:
        archive = self.backups / f"powersystem-{name}.tar.gz.gpg"
        archive.write_bytes(name.encode("utf-8"))
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        manifest = Path(str(archive) + ".manifest.json")
        manifest.write_text(json.dumps({"set": name, "archive_sha256": digest}), encoding="utf-8")
        manifest_digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
        if verified:
            Path(str(archive) + ".restore-verified.json").write_text(json.dumps({
                "status": "ok", "isolated_restore": True, "archive_sha256": digest,
                "collection_manifest_sha256": manifest_digest,
                "collection_content_hash": manifest_digest,
                "receipt_source": "synthetic_fixture_not_a_real_restore",
            }), encoding="utf-8")
        if age_days:
            stamp = time.time() - age_days * 86400
            os.utime(archive, (stamp, stamp))
        return archive

    def _run(self, *args):
        return subprocess.run([sys.executable, "-B", str(HERE / "maintenance.py"), *args,
                               "--policy", str(self.root / "policy.json")],
                              capture_output=True, text=True, cwd=str(HERE), env=self.env,
                              timeout=120)

    def _complete_plan(self, tag: str) -> dict:
        plans = []
        for _ in range(40):
            run = self._run("plan", "--state-dir", str(self.state))
            self.assertIn(run.returncode, {0, 2}, run.stderr or run.stdout[-1200:])
            plan = json.loads(run.stdout)
            plans.append(plan)
            _dump(f"{tag}-plan-round-{len(plans):02d}.json", plan)
            if plan.get("scan_complete"):
                final = plan
                break
        else:
            self.fail("multi-round backup scan did not complete")
        self.assertGreaterEqual(final.get("scan_rounds", 1), 2)
        resource = next(item for item in final["resources"] if item["kind"] == "backup_sets")
        self.assertEqual(resource["pagination"], "complete")
        _dump(f"{tag}-final-plan.json", final)
        plan_file = self.root / f"{tag}-plan.json"
        plan_file.write_text(json.dumps(final), encoding="utf-8")
        return {"plan": final, "resource": resource, "plan_file": str(plan_file),
                "rounds": len(plans)}

    def _apply(self, plan: dict, plan_file: str, tag: str):
        run = self._run("apply", "--state-dir", str(self.state), "--plan-file", plan_file,
                        "--confirm-plan", plan["plan_id"])
        self.assertIn(run.returncode, {0, 4}, run.stderr or run.stdout[-1500:])
        payload = json.loads(run.stdout)
        _dump(f"{tag}-apply-result.json", {"returncode": run.returncode, "payload": payload})
        return run, payload

    def test_multi_round_plan_apply_purges_old_sets_only(self):
        complete = self._complete_plan("purge")
        plan = complete["plan"]
        resource = complete["resource"]
        approved = sorted(item["archive"] for item in resource["eligible"])
        self.assertEqual(approved, sorted(str(path) for path in self.old))
        self.assertTrue(plan["plan_id"])
        # Written after approval: never part of the approved candidate list.
        new_set = self._write_set("20261204T000000Z", age_days=20)
        run, payload = self._apply(plan, complete["plan_file"], "purge")
        # pg is disabled and the simulator DB is absent in this fixture, so the
        # CLI reports those unrelated resources as blocked; backup work still ran.
        self.assertEqual(run.returncode, 4, payload)
        self.assertEqual(payload["status"], "partial", payload)
        applied = next(item for item in payload.get("resources", [])
                       if item.get("kind") == "backup_sets")
        self.assertEqual(applied["status"], "applied", payload)
        self.assertEqual(sorted(applied["deleted"]), approved)
        for archive in self.old:
            self.assertFalse(archive.exists(), archive)
            self.assertFalse(Path(str(archive) + ".manifest.json").exists(), archive)
            self.assertFalse(Path(str(archive) + ".restore-verified.json").exists(), archive)
        for archive in self.recent:
            self.assertTrue(archive.exists(), archive)
            self.assertTrue(Path(str(archive) + ".manifest.json").exists(), archive)
            self.assertTrue(Path(str(archive) + ".restore-verified.json").exists(), archive)
        self.assertTrue(self.unverified.exists(), "unverified set has no receipt and must stay")
        self.assertTrue(Path(str(self.unverified) + ".manifest.json").exists())
        self.assertTrue(new_set.exists(), "set added after approval must stay")
        self.assertTrue(Path(str(new_set) + ".restore-verified.json").exists())
        remaining = sorted(path.name for path in self.backups.iterdir()
                           if path.name.endswith(".tar.gz.gpg"))
        expected = sorted([path.name for path in self.recent]
                          + [self.unverified.name, new_set.name])
        self.assertEqual(remaining, expected)
        entries = sorted(path.name for path in self.backups.iterdir())
        _dump("purge-directory-after-apply.json", {"archives": remaining,
                                                   "directory_entries": entries,
                                                   "approved": approved,
                                                   "deleted": applied["deleted"]})

    def test_changed_approved_candidate_is_skipped_others_deleted(self):
        complete = self._complete_plan("changed")
        plan = complete["plan"]
        target = complete["resource"]["eligible"][0]["archive"]
        tampered = Path(target)
        with tampered.open("ab") as handle:
            handle.write(b"mutated-after-approval")
        run, payload = self._apply(plan, complete["plan_file"], "changed")
        self.assertEqual(run.returncode, 4, payload)
        applied = next(item for item in payload.get("resources", [])
                       if item.get("kind") == "backup_sets")
        self.assertEqual(applied["status"], "partial", payload)
        self.assertTrue(tampered.exists(), "changed candidate must be skipped")
        skipped = {item["archive"]: item["reason"] for item in applied.get("skipped_apply", [])}
        self.assertEqual(skipped.get(target), "archive_identity_changed")
        self.assertEqual(len(applied["deleted"]), len(self.old) - 1)
        for archive in self.old:
            if str(archive) != target:
                self.assertFalse(archive.exists(), archive)
        for archive in self.recent:
            self.assertTrue(archive.exists(), archive)
        self.assertTrue(self.unverified.exists())

    def test_incomplete_scan_plan_is_rejected_without_deletion(self):
        run = self._run("plan", "--state-dir", str(self.state))
        self.assertIn(run.returncode, {0, 2}, run.stderr or run.stdout[-1200:])
        plan = json.loads(run.stdout)
        self.assertFalse(plan["scan_complete"])
        _dump("incomplete-first-round.json", plan)
        plan_file = self.root / "incomplete-plan.json"
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        applied = self._run("apply", "--state-dir", str(self.state), "--plan-file",
                            str(plan_file), "--confirm-plan", plan["plan_id"])
        self.assertEqual(applied.returncode, 4, applied.stderr or applied.stdout[-1200:])
        payload = json.loads(applied.stdout)
        self.assertEqual(payload["reason"], "plan_scan_incomplete")
        _dump("incomplete-apply-rejection.json", {"returncode": applied.returncode,
                                                  "payload": payload})
        for archive in self.recent + self.old:
            self.assertTrue(archive.exists(), archive)
        self.assertTrue(self.unverified.exists())


if __name__ == "__main__":
    unittest.main()
