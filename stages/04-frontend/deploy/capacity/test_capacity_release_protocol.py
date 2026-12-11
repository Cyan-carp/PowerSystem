#!/usr/bin/env python3
"""R3 acceptance-protocol checks for release gates and pointer digests.

Production protocol: acceptance-pointer.json (or active.json with gate_file)
names a release-local gate whose manifest_sha256 is the canonical JSON digest.
Legacy stack gates stay readable only when no pointer exists at all.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import identity
import releases
import test_capacity_pg_wiring as fixture


class ReleaseProtocolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-r3-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.policy = fixture._policy(self.root, enabled=False)
        base = identity.layout_from_root(str(self.root))
        self.stack = Path(base.production_stack)
        self.releases = Path(base.releases)
        self.stack.mkdir(parents=True, exist_ok=True)
        self.releases.mkdir(parents=True, exist_ok=True)
        self.layout = identity.ProjectLayout(
            root=base.root, production_stack=base.production_stack, releases=base.releases,
            log_root=base.log_root, backup_root=base.backup_root,
            simulator_root=base.simulator_root, docker_root=base.docker_root,
            verified_resources=frozenset({"runtime_releases"}))
        self.spec = next(item for item in self.policy.resources if item.kind == "release_assets")
        self.active = "login-prefill-20261130-r1"
        self.parent = "session-time-20261128-r1"
        self.root_release = "session-time-20261120-r1"
        self._chain = (self.active, self.parent, self.root_release)
        for index, name in enumerate(self._chain):
            parent = self.parent if name == self.active else (
                self.root_release if name == self.parent else None)
            self._write_release(name, parent, created_at="2026-11-20T00:00:00Z")
            self._write_protocol(name)
        self._set_active(self.active)

    def _write_release(self, name: str, parent, created_at: str = "2020-01-01T00:00:00Z"):
        path = self.releases / name
        path.mkdir(exist_ok=True)
        manifest = {"release": name, "parent": parent, "created_at": created_at}
        (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return manifest

    def _write_protocol(self, name: str, gate_name: str = "owner-acceptance-without-gates.json",
                        pointer_digest: str | None = None, release_name: str | None = None):
        path = self.releases / name
        manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        canonical = releases._canonical_digest(manifest)
        if gate_name and "/" not in gate_name and "\\" not in gate_name and gate_name not in {".", ".."}:
            (path / gate_name).write_text(json.dumps({
                "passed": True, "manifest_sha256": canonical, "states": {}}), encoding="utf-8")
        pointer = {"release": release_name or name, "manifest_sha256": pointer_digest or canonical,
                   "gate_file": gate_name, "updated_at": "2026-11-30T00:00:00Z",
                   "published_at": "2026-11-30T00:00:00Z"}
        (path / "acceptance-pointer.json").write_text(json.dumps(pointer), encoding="utf-8")
        return canonical

    def _set_active(self, name: str):
        pointer = json.loads((self.releases / name / "acceptance-pointer.json").read_text(encoding="utf-8"))
        (self.stack / "active.json").write_text(json.dumps(pointer), encoding="utf-8")

    def _manifest_path(self, name: str) -> Path:
        return self.releases / name / "manifest.json"

    def _raw(self, name: str) -> str:
        return hashlib.sha256(self._manifest_path(name).read_bytes()).hexdigest()

    def test_protocol_pointer_with_canonical_digest_is_accepted(self):
        canonical = releases._canonical_digest(json.loads(self._manifest_path(self.active).read_text()))
        self.assertNotEqual(canonical, self._raw(self.active))
        self.assertTrue(releases._gate_ok(self.stack, self.releases, self.active,
                                          self._manifest_path(self.active)))
        names, reasons = releases._protected_names(self.stack, self.releases, 3)
        self.assertEqual(names, set(self._chain))
        self.assertEqual(reasons, [])

    def test_wrong_pointer_digest_never_falls_back_to_legacy_gate(self):
        raw = self._raw(self.active)
        (self.stack / f"acceptance-{self.active}.json").write_text(
            json.dumps({"passed": True, "manifest_sha256": raw}), encoding="utf-8")
        self._write_protocol(self.active, pointer_digest=raw)
        self.assertFalse(releases._gate_ok(self.stack, self.releases, self.active,
                                           self._manifest_path(self.active)))

    def test_unsafe_gate_names_are_rejected(self):
        canonical = releases._canonical_digest(json.loads(self._manifest_path(self.active).read_text()))
        for gate_name in ("../gate.json", "/abs.json", "sub/gate.json", "..", "",
                          "acceptance-pointer.json"):
            with self.subTest(gate=gate_name):
                self._write_protocol(self.active, gate_name=gate_name, pointer_digest=canonical)
                self.assertFalse(releases._gate_ok(self.stack, self.releases, self.active,
                                                   self._manifest_path(self.active)))

    def test_active_empty_gate_file_does_not_fall_back_to_legacy(self):
        path = self.releases / self.active
        (path / "acceptance-pointer.json").unlink()
        raw = self._raw(self.active)
        (self.stack / f"acceptance-{self.active}.json").write_text(
            json.dumps({"passed": True, "manifest_sha256": raw}), encoding="utf-8")
        canonical = releases._canonical_digest(json.loads((path / "manifest.json").read_text()))
        for bad in ("", None):
            with self.subTest(gate_file=bad):
                pointer = {"release": self.active, "manifest_sha256": canonical,
                           "gate_file": bad}
                (self.stack / "active.json").write_text(json.dumps(pointer), encoding="utf-8")
                self.assertFalse(releases._gate_ok(self.stack, self.releases, self.active,
                                                   self._manifest_path(self.active)))
        pointer["gate_file"] = ""
        (self.stack / "active.json").write_text(json.dumps(pointer), encoding="utf-8")
        names, reasons = releases._protected_names(self.stack, self.releases, 3)
        self.assertIn(self.active, names)
        self.assertIn("gate_or_manifest_unverified", reasons)

    def test_pointer_symlink_is_rejected(self):
        path = self.releases / self.active / "acceptance-pointer.json"
        try:
            external = self.root / "external-pointer.json"
            external.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
            path.unlink()
            path.symlink_to(external)
        except OSError:
            self.skipTest("symlink creation not permitted")
        self.assertFalse(releases._gate_ok(self.stack, self.releases, self.active,
                                           self._manifest_path(self.active)))

    def test_gate_symlink_is_rejected(self):
        gate = self.releases / self.active / "owner-acceptance-without-gates.json"
        try:
            external = self.root / "external-gate.json"
            external.write_text(gate.read_text(encoding="utf-8"), encoding="utf-8")
            gate.unlink()
            gate.symlink_to(external)
        except OSError:
            self.skipTest("symlink creation not permitted")
        self.assertFalse(releases._gate_ok(self.stack, self.releases, self.active,
                                           self._manifest_path(self.active)))

    def test_corrupt_utf8_pointer_or_gate_fails_closed_without_crash(self):
        pointer = self.releases / self.active / "acceptance-pointer.json"
        pointer.write_bytes(b"\xff\xfe\x00not-json")
        self.assertFalse(releases._gate_ok(self.stack, self.releases, self.active,
                                           self._manifest_path(self.active)))
        plan = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=[])
        self.assertIn(plan["status"], {"blocked", "planned"})
        self.assertEqual(plan["eligible"], [])

        self._write_protocol(self.active)
        gate = self.releases / self.active / "owner-acceptance-without-gates.json"
        gate.write_bytes(b"\xff\xfe\x00not-json")
        self.assertFalse(releases._gate_ok(self.stack, self.releases, self.active,
                                           self._manifest_path(self.active)))

        (self.stack / "active.json").write_bytes(b"\xff\xfe\x00not-json")
        names, reasons = releases._protected_names(self.stack, self.releases, 3)
        self.assertEqual(names, set())
        self.assertIn("active_pointer_unreadable", reasons)

    def test_missing_failed_or_wrong_digest_gate_is_protected(self):
        canonical = releases._canonical_digest(json.loads(self._manifest_path(self.active).read_text()))
        path = self.releases / self.active
        (path / "owner-acceptance-without-gates.json").unlink()
        self.assertFalse(releases._gate_ok(self.stack, self.releases, self.active,
                                           self._manifest_path(self.active)))

        (path / "owner-acceptance-without-gates.json").write_text(json.dumps({
            "passed": False, "manifest_sha256": canonical}), encoding="utf-8")
        self.assertFalse(releases._gate_ok(self.stack, self.releases, self.active,
                                           self._manifest_path(self.active)))

        (path / "owner-acceptance-without-gates.json").write_text(json.dumps({
            "passed": True, "manifest_sha256": self._raw(self.active)}), encoding="utf-8")
        self.assertFalse(releases._gate_ok(self.stack, self.releases, self.active,
                                           self._manifest_path(self.active)))

    def test_pointer_release_must_match(self):
        canonical = releases._canonical_digest(json.loads(self._manifest_path(self.active).read_text()))
        self._write_protocol(self.active, pointer_digest=canonical, release_name="some-other-release")
        self.assertFalse(releases._gate_ok(self.stack, self.releases, self.active,
                                           self._manifest_path(self.active)))

    def test_active_pointer_with_release_local_gate_without_release_pointer(self):
        path = self.releases / self.active
        (path / "acceptance-pointer.json").unlink()
        canonical = releases._canonical_digest(json.loads((path / "manifest.json").read_text()))
        pointer = {"release": self.active, "manifest_sha256": canonical,
                   "gate_file": "owner-acceptance-without-gates.json",
                   "updated_at": "2026-11-30T00:00:00Z", "published_at": "2026-11-30T00:00:00Z"}
        (self.stack / "active.json").write_text(json.dumps(pointer), encoding="utf-8")
        self.assertTrue(releases._gate_ok(self.stack, self.releases, self.active,
                                          self._manifest_path(self.active)))
        pointer["manifest_sha256"] = self._raw(self.active)
        (self.stack / "active.json").write_text(json.dumps(pointer), encoding="utf-8")
        self.assertFalse(releases._gate_ok(self.stack, self.releases, self.active,
                                           self._manifest_path(self.active)))

    def test_legacy_stack_gate_still_works_without_pointer(self):
        for name in self._chain:
            (self.releases / name / "acceptance-pointer.json").unlink()
        pointer = {"release": self.active, "manifest_sha256": self._raw(self.active)}
        (self.stack / "active.json").write_text(json.dumps(pointer), encoding="utf-8")
        for name in self._chain:
            (self.stack / f"acceptance-{name}.json").write_text(json.dumps({
                "passed": True, "manifest_sha256": self._raw(name)}), encoding="utf-8")
        self.assertTrue(releases._gate_ok(self.stack, self.releases, self.active,
                                          self._manifest_path(self.active)))
        names, reasons = releases._protected_names(self.stack, self.releases, 3)
        self.assertEqual(names, set(self._chain))
        self.assertEqual(reasons, [])

    def test_parent_without_gate_blocks_the_plan(self):
        parent = self.parent
        (self.releases / parent / "acceptance-pointer.json").unlink()
        (self.stack / f"acceptance-{parent}.json").unlink(missing_ok=True)
        plan = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=[])
        self.assertEqual(plan["status"], "blocked")
        self.assertIn("parent_gate_missing", plan["reason"])
        self.assertEqual(plan["eligible"], [])

    def test_eight_rollback_evidence_files_still_block(self):
        rollback = []
        for index in range(8):
            path = self.stack / f"rollback-{index:02d}.json"
            path.write_text(json.dumps({"rollback": index}), encoding="utf-8")
            rollback.append(path)
        plan = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=[])
        self.assertEqual(plan["status"], "blocked")
        self.assertIn("rollback_evidence_exists", plan["reason"])
        self.assertEqual(plan["eligible"], [])
        for path in rollback:
            self.assertTrue(path.is_file())

    def _candidate(self) -> Path:
        path = self.releases / "old-release"
        path.mkdir(exist_ok=True)
        (path / "manifest.json").write_text(json.dumps({
            "release": "old-release", "parent": None,
            "created_at": "2020-01-01T00:00:00Z"}), encoding="utf-8")
        self._write_protocol("old-release")
        return path

    def test_candidate_protocol_gate_plans_and_applies(self):
        candidate = self._candidate()
        plan = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=[])
        self.assertEqual([item["release"] for item in plan["eligible"]], ["old-release"])
        applied = releases.apply_releases(plan)
        self.assertEqual(applied["status"], "applied")
        self.assertFalse(candidate.exists())
        for name in self._chain:
            self.assertTrue((self.releases / name).exists())

    def test_apply_still_detects_raw_manifest_change_with_same_canonical(self):
        candidate = self._candidate()
        plan = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=[])
        self.assertTrue(plan["eligible"])
        manifest = candidate / "manifest.json"
        original = manifest.read_bytes()
        before = os.stat(manifest)
        # Same bytes length and same canonical object, different serialization.
        alternate = json.dumps({"created_at": "2020-01-01T00:00:00Z", "parent": None,
                                "release": "old-release"}).encode()
        self.assertNotEqual(original, alternate)
        self.assertEqual(len(original), len(alternate))
        manifest.write_bytes(alternate)
        os.utime(manifest, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(releases._canonical_digest(json.loads(original)),
                         releases._canonical_digest(json.loads(alternate)))
        applied = releases.apply_releases(plan)
        self.assertNotEqual(applied["status"], "applied")
        self.assertTrue(candidate.exists())
        self.assertIn(applied["skipped_apply"][0]["reason"],
                      {"candidate_manifest_changed", "candidate_identity_changed"})

    def test_gate_change_after_plan_blocks_apply(self):
        candidate = self._candidate()
        plan = releases.plan_releases(self.policy, self.spec, self.layout, live_mounts=[])
        self.assertTrue(plan["eligible"])
        gate = candidate / "owner-acceptance-without-gates.json"
        gate.write_text(json.dumps({"passed": False, "manifest_sha256": "0" * 64}), encoding="utf-8")
        applied = releases.apply_releases(plan)
        self.assertNotEqual(applied["status"], "applied")
        self.assertTrue(candidate.exists())
        self.assertTrue(applied["skipped_apply"])


if __name__ == "__main__":
    unittest.main()
