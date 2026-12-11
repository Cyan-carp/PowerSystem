#!/usr/bin/env python3
"""Targeted behaviour tests for the forward collection manifest and restore receipt."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(HERE / "capacity"))

REQUIRED = ["archive_binding", "inner_sha256sums", "sha256sums_content",
            "config_required", "fresh_project", "pinned_images",
            "internal_network", "no_host_ports", "postgres_restore",
            "tdengine_restore", "queue_integrity"]
BUILD = HERE / "backup-collection-manifest.py"
RESTORE = HERE / "restore-collection.py"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


manifest_module = load_module("collection_manifest", BUILD)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def run(script, *args):
    return subprocess.run([sys.executable, "-B", str(script)] + [str(arg) for arg in args],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")


class Base(unittest.TestCase):
    run_id = "powersystem-20261207T010203Z"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-collection-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.staging = self.root / "staging"
        self.staging.mkdir()
        (self.staging / "data.bin").write_bytes(b"payload-bytes")
        self.sums = self.staging / "SHA256SUMS"
        self.sums.write_text(sha256(b"payload-bytes") + "  ./data.bin\n", encoding="utf-8")
        self.archive = self.root / (self.run_id + ".tar.gz.gpg")
        self.archive.write_bytes(b"archive-bytes-for-test")
        self.manifest = self.root / (self.archive.name + ".manifest.json")
        self.state = self.root / "collection-state.json"

    def build(self, *extra, output=None):
        target = output or self.manifest
        return run(BUILD, "--archive", self.archive, "--sha256sums", self.sums,
                   "--run-id", self.run_id, "--output", target, *extra)

    def check(self, *extra):
        return run(RESTORE, "check-manifest", "--archive", self.archive,
                   "--manifest", self.manifest, "--run-id", self.run_id,
                   "--state-out", self.state, *extra)


class ManifestBuildTests(Base):
    def test_builds_bound_compact_manifest(self):
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        document = json.loads(self.manifest.read_bytes())
        self.assertEqual(document["format"], "powersystem-backup-collection/v1")
        self.assertEqual(document["run_id"], self.run_id)
        self.assertEqual(document["archive"]["name"], self.archive.name)
        self.assertEqual(document["archive"]["bytes"], self.archive.stat().st_size)
        self.assertEqual(document["archive"]["sha256"], sha256(self.archive.read_bytes()))
        listing = document["collection"]["sha256sums"]
        self.assertEqual(listing["path"], "SHA256SUMS")
        self.assertEqual(listing["bytes"], self.sums.stat().st_size)
        self.assertEqual(listing["sha256"], sha256(self.sums.read_bytes()))
        self.assertEqual(listing["entries"], 1)
        self.assertLess(self.manifest.stat().st_size, 4096)
        self.assertIn("collection_manifest_sha256=" + sha256(self.manifest.read_bytes()),
                      result.stdout)
        if os.name == "posix":
            self.assertEqual(self.manifest.stat().st_mode & 0o777, 0o600)

    def test_large_listing_stays_out_of_manifest(self):
        lines = []
        for index in range(20000):
            lines.append("%064x  ./bulk/file-%05d.bin" % (index + 1, index))
        self.sums.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertGreater(self.sums.stat().st_size, 1024 * 1024)
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        document = json.loads(self.manifest.read_bytes())
        self.assertEqual(document["collection"]["sha256sums"]["entries"], 20000)
        self.assertLess(self.manifest.stat().st_size, 1024 * 1024)
        self.assertNotIn("./bulk/file-00000.bin", self.manifest.read_text(encoding="utf-8"))

    def test_manifest_size_cap_is_enforced(self):
        with self.assertRaisesRegex(manifest_module.ManifestError, "manifest_too_large"):
            manifest_module.serialize({"pad": "x" * (1024 * 1024)})

    def test_output_is_exclusive(self):
        self.assertEqual(self.build().returncode, 0)
        before = self.manifest.read_bytes()
        second = self.build()
        self.assertEqual(second.returncode, 1)
        self.assertIn("output_exists", second.stderr)
        self.assertEqual(self.manifest.read_bytes(), before)

    def test_output_name_must_bind_archive(self):
        result = self.build(output=self.root / "other.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("output_name_not_bound_to_archive", result.stderr)

    def test_listing_rejections(self):
        cases = {
            "sha256sums_path_unsafe": sha256(b"x") + "  ../escape.bin\n",
            "sha256sums_format_invalid": "deadbeef ./a.bin\n",
            "sha256sums_digest_invalid": "z" * 64 + "  ./a.bin\n",
            "sha256sums_blank_line": "\n" + sha256(b"x") + "  ./a.bin\n",
            "sha256sums_duplicate_path": sha256(b"x") + "  ./a.bin\n" + sha256(b"x") + "  ./a.bin\n",
        }
        for expected, content in cases.items():
            with self.subTest(expected=expected):
                self.sums.write_text(content, encoding="utf-8")
                result = self.build()
                self.assertEqual(result.returncode, 1)
                self.assertIn(expected, result.stderr)
        self.sums.write_text(sha256(b"x") + "  ../up.bin\n", encoding="utf-8")
        self.assertIn("sha256sums_path_unsafe", self.build().stderr)
        self.sums.write_text(sha256(b"x") + "  ./back\\slash.bin\n", encoding="utf-8")
        self.assertIn("sha256sums_path_unsafe", self.build().stderr)

    @unittest.skipIf(os.name != "posix", "symlink creation needs POSIX")
    def test_symlinks_are_rejected(self):
        self.assertEqual(self.build().returncode, 0)
        self.manifest.unlink()
        alt = self.root / "alt"
        alt.mkdir()
        os.symlink(self.sums, alt / "SHA256SUMS")
        result = run(BUILD, "--archive", self.archive, "--sha256sums",
                     alt / "SHA256SUMS", "--run-id", self.run_id,
                     "--output", self.manifest)
        self.assertEqual(result.returncode, 1)
        self.assertIn("sha256sums_is_symlink", result.stderr)
        os.symlink(self.archive, self.root / (self.run_id + ".linked.tar.gz.gpg"))
        result = run(BUILD, "--archive", self.root / (self.run_id + ".linked.tar.gz.gpg"),
                     "--sha256sums", self.sums, "--run-id", self.run_id,
                     "--output", self.manifest)
        self.assertEqual(result.returncode, 1)
        self.assertIn("archive_is_symlink", result.stderr)

    def test_archive_digest_file_must_match(self):
        digest_file = self.root / (self.archive.name + ".sha256")
        digest_file.write_text("0" * 64 + "  " + self.archive.name + "\n", encoding="utf-8")
        result = self.build("--sha256-file", digest_file)
        self.assertEqual(result.returncode, 1)
        self.assertIn("archive_digest_file_mismatch", result.stderr)

    def test_release_manifest_binding(self):
        release_dir = self.staging / "release-assets"
        release_dir.mkdir()
        release_file = release_dir / "manifest.json"
        release_file.write_text(json.dumps({
            "format": "release-backup-assets/v1",
            "release": "telemetry-reset-20261206-r1",
            "manifest_sha256": "a" * 64,
            "restore_activation_forbidden": True,
        }), encoding="utf-8")
        result = self.build("--release-manifest", release_file)
        self.assertEqual(result.returncode, 0, result.stderr)
        document = json.loads(self.manifest.read_bytes())
        bound = document["collection"]["release_assets_manifest"]
        self.assertEqual(bound["path"], "release-assets/manifest.json")
        self.assertEqual(bound["sha256"], sha256(release_file.read_bytes()))
        self.assertEqual(bound["release"], "telemetry-reset-20261206-r1")
        release_file.write_text(json.dumps({
            "format": "release-backup-assets/v1",
            "release": "telemetry-reset-20261206-r1",
            "manifest_sha256": "a" * 64,
            "restore_activation_forbidden": False,
        }), encoding="utf-8")
        self.manifest.unlink()
        result = self.build("--release-manifest", release_file)
        self.assertEqual(result.returncode, 1)
        self.assertIn("release_manifest_activation_not_forbidden", result.stderr)


class CheckManifestTests(Base):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.build().returncode, 0)

    def test_check_writes_state(self):
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads(self.state.read_bytes())
        self.assertEqual(state["run_id"], self.run_id)
        self.assertEqual(state["archive"]["sha256"], sha256(self.archive.read_bytes()))
        self.assertEqual(state["collection_manifest"]["sha256"], sha256(self.manifest.read_bytes()))
        self.assertEqual(state["sha256sums"]["path"], "SHA256SUMS")
        if os.name == "posix":
            self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)

    def test_missing_manifest_is_rejected(self):
        self.manifest.unlink()
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("manifest_missing", result.stderr)

    def test_archive_change_is_rejected(self):
        self.archive.write_bytes(b"changed-archive")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("archive_bytes_changed", result.stderr)

    def test_manifest_schema_and_unknown_field_are_rejected(self):
        document = json.loads(self.manifest.read_bytes())
        document["extra"] = True
        self.manifest.write_text(json.dumps(document), encoding="utf-8")
        self.assertIn("manifest_top_schema_changed", self.check().stderr)
        document.pop("extra")
        document["archive"]["bytes"] = 1
        self.manifest.write_text(json.dumps(document), encoding="utf-8")
        self.assertIn("archive_bytes_changed", self.check().stderr)

    def test_oversize_manifest_is_rejected(self):
        self.manifest.write_text("{\"pad\":\"" + "x" * (1024 * 1024) + "\"}", encoding="utf-8")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("manifest_too_large", result.stderr)

    def test_run_id_mismatch_is_rejected(self):
        result = run(RESTORE, "check-manifest", "--archive", self.archive,
                     "--manifest", self.manifest, "--run-id",
                     "powersystem-20261207T999999Z", "--state-out", self.state)
        self.assertEqual(result.returncode, 1)
        self.assertIn("manifest_run_id_changed", result.stderr)

    @unittest.skipIf(os.name != "posix", "symlink creation needs POSIX")
    def test_symlink_manifest_is_rejected(self):
        self.manifest.unlink()
        os.symlink(self.sums, self.manifest)
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("manifest_is_symlink", result.stderr)


class InnerListTests(Base):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.build().returncode, 0)
        self.assertEqual(self.check().returncode, 0)
        self.run_root = self.root / self.run_id
        self.run_root.mkdir()
        (self.run_root / "SHA256SUMS").write_bytes(self.sums.read_bytes())

    def verify(self):
        return run(RESTORE, "verify-inner", "--state", self.state, "--root", self.run_root)

    def test_matching_inner_list_passes(self):
        result = self.verify()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("inner_sha256sums_ok=true", result.stdout)

    def test_inner_bytes_or_hash_change_is_rejected(self):
        (self.run_root / "SHA256SUMS").write_bytes((sha256(b"y") + "  ./data.bin\n").encode())
        result = self.verify()
        self.assertEqual(result.returncode, 1)
        self.assertIn("inner_sha256sums", result.stderr)

    def test_missing_inner_list_is_rejected(self):
        (self.run_root / "SHA256SUMS").unlink()
        self.assertIn("inner_sha256sums_missing", self.verify().stderr)

    @unittest.skipIf(os.name != "posix", "symlink creation needs POSIX")
    def test_symlink_inner_list_is_rejected(self):
        target = self.root / "real-sums"
        target.write_bytes(self.sums.read_bytes())
        (self.run_root / "SHA256SUMS").unlink()
        os.symlink(target, self.run_root / "SHA256SUMS")
        self.assertIn("inner_sha256sums_is_symlink", self.verify().stderr)


class FinalizeTests(Base):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.build().returncode, 0)
        self.assertEqual(self.check().returncode, 0)
        self.phases = self.root / "phases.ndjson"
        self.stop_log = self.root / "stop.log"
        self.stop_log.write_text("restore_stopped_container=" + "a" * 64 + "\n"
                                 "restore_containers_stopped=true\n", encoding="utf-8")
        self.receipt = self.root / (self.archive.name + ".restore-verified.json")
        self.dsn = self.root / "dsn"
        self.dsn.write_text("secret-dsn", encoding="utf-8")

    def phase(self, name, status="passed", detail="test"):
        result = run(RESTORE, "phase", "--log", self.phases, "--name", name,
                     "--status", status, "--detail", detail)
        self.assertEqual(result.returncode, 0, result.stderr)

    def seed_required(self):
        for name in REQUIRED:
            self.phase(name)

    def finalize(self, *extra):
        return run(RESTORE, "finalize", "--state", self.state, "--archive", self.archive,
                   "--manifest", self.manifest, "--phases", self.phases,
                   "--stop-log", self.stop_log, "--receipt", self.receipt,
                   "--run-id", self.run_id, "--project", "powersystem-restore-1796608238",
                   "--dsn", self.dsn, *extra)

    def test_finalize_publishes_bound_receipt_once(self):
        self.seed_required()
        self.dsn.unlink()
        result = self.finalize()
        self.assertEqual(result.returncode, 0, result.stderr)
        document = json.loads(self.receipt.read_bytes())
        manifest_digest = sha256(self.manifest.read_bytes())
        self.assertEqual(document["format"], "powersystem-restore-verification/v1")
        self.assertEqual(document["status"], "ok")
        self.assertIs(document["isolated_restore"], True)
        self.assertEqual(document["archive_sha256"], sha256(self.archive.read_bytes()))
        self.assertEqual(document["collection_manifest_sha256"], manifest_digest)
        self.assertEqual(document["collection_content_hash"], manifest_digest)
        self.assertEqual(document["project"], "powersystem-restore-1796608238")
        self.assertEqual(document["stop_and_cleanup"]["stopped_containers"], ["a" * 64])
        self.assertTrue(document["stop_and_cleanup"]["containers_stopped"])
        self.assertEqual(document["evidence_source"], "restore-verify.sh phases")
        self.assertGreaterEqual(len(document["phases"]), len(REQUIRED))
        self.assertNotIn("secret-dsn", self.receipt.read_text(encoding="utf-8"))
        if os.name == "posix":
            self.assertEqual(self.receipt.stat().st_mode & 0o777, 0o600)
        before = self.receipt.read_bytes()
        second = self.finalize()
        self.assertEqual(second.returncode, 1)
        self.assertIn("output_exists", second.stderr)
        self.assertEqual(self.receipt.read_bytes(), before)

    def test_unchanged_old_gate_accepts_new_pair(self):
        backups = load_module("capacity_backups", HERE / "capacity" / "backups.py")
        self.seed_required()
        self.dsn.unlink()
        self.assertEqual(self.finalize().returncode, 0)
        verified, reason = backups._receipt(self.archive, sha256(self.archive.read_bytes()))
        self.assertTrue(verified, reason)
        self.assertEqual(reason, "verified")

    def test_old_gate_rejects_receipt_with_wrong_collection_hash(self):
        backups = load_module("capacity_backups_2", HERE / "capacity" / "backups.py")
        self.seed_required()
        self.dsn.unlink()
        self.assertEqual(self.finalize().returncode, 0)
        document = json.loads(self.receipt.read_bytes())
        document["collection_content_hash"] = "0" * 64
        self.receipt.write_text(json.dumps(document), encoding="utf-8")
        verified, reason = backups._receipt(self.archive, sha256(self.archive.read_bytes()))
        self.assertFalse(verified)
        self.assertEqual(reason, "receipt_content_hash_not_bound")

    def test_failed_phase_blocks_receipt(self):
        self.seed_required()
        self.phase("rag_restore", "failed", "boom")
        self.dsn.unlink()
        result = self.finalize()
        self.assertEqual(result.returncode, 1)
        self.assertIn("phase_failed:rag_restore", result.stderr)
        self.assertFalse(self.receipt.exists())

    def test_missing_required_phase_blocks_receipt(self):
        for name in REQUIRED[:-1]:
            self.phase(name)
        self.dsn.unlink()
        result = self.finalize()
        self.assertEqual(result.returncode, 1)
        self.assertIn("phase_required_not_passed:queue_integrity", result.stderr)
        self.assertFalse(self.receipt.exists())

    def test_not_applicable_requires_reason(self):
        result = run(RESTORE, "phase", "--log", self.phases, "--name", "rag_restore",
                     "--status", "not_applicable")
        self.assertEqual(result.returncode, 1)
        self.assertIn("phase_not_applicable_without_reason", result.stderr)

    def test_duplicate_phase_is_rejected(self):
        self.seed_required()
        self.phase("archive_binding")
        self.dsn.unlink()
        self.assertIn("phase_duplicated", self.finalize().stderr)
        self.assertFalse(self.receipt.exists())

    def test_stop_failure_evidence_blocks_receipt(self):
        self.seed_required()
        self.dsn.unlink()
        self.stop_log.write_text("restore_containers_stopped=false\n", encoding="utf-8")
        self.assertIn("stop_log_reports_failure", self.finalize().stderr)
        self.assertFalse(self.receipt.exists())
        self.stop_log.write_text("restore_containers_stopped=true\n", encoding="utf-8")
        self.assertIn("stop_log_no_container_stopped", self.finalize().stderr)

    def test_existing_dsn_blocks_receipt(self):
        self.seed_required()
        self.assertIn("dsn_not_cleaned", self.finalize().stderr)
        self.assertFalse(self.receipt.exists())

    def test_archive_changed_after_check_blocks_receipt(self):
        self.seed_required()
        self.dsn.unlink()
        self.archive.write_bytes(b"replaced-after-check")
        self.assertIn("archive_bytes_changed", self.finalize().stderr)
        self.assertFalse(self.receipt.exists())

    def test_manifest_changed_after_check_blocks_receipt(self):
        self.seed_required()
        self.dsn.unlink()
        document = json.loads(self.manifest.read_bytes())
        document["collected_at"] = "2026-12-07T11:11:11Z"
        self.manifest.write_text(json.dumps(document), encoding="utf-8")
        self.assertIn("collection_manifest_changed", self.finalize().stderr)
        self.assertFalse(self.receipt.exists())


@unittest.skipIf(os.name == "nt",
                     "bash fixture relies on POSIX PATH semantics; run it on Linux")
class BashFinalizeTests(unittest.TestCase):
    def test_finalize_helper_control_flow(self):
        result = subprocess.run(["bash", str(HERE / "test_restore_finalize.sh")],
                                capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("FINALIZE_OK", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)