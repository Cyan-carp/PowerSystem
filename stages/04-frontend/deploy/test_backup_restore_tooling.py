#!/usr/bin/env python3
"""Targeted checks for the backup/restore tooling fixes."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


assets = load_module("backup_assets", "backup-release-assets.py")
receipt = load_module("backup_receipt", "backup-maintenance-receipt.py")
oci_restore = load_module("restore_oci", "verify-restored-oci.py")


def sha_bytes(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


def write_oci_tar(path, *, arch="amd64", tamper_layer=False, duplicate=False):
    config = json.dumps({"os": "linux", "architecture": arch},
                        separators=(",", ":")).encode()
    layer = b"layer-data"
    config_digest = sha_bytes(config)
    layer_digest = sha_bytes(layer)
    manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                   "digest": config_digest, "size": len(config)},
        "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar",
                    "digest": layer_digest, "size": len(layer)}],
    }
    manifest_bytes = json.dumps(manifest, separators=(",", ":")).encode()
    manifest_digest = sha_bytes(manifest_bytes)
    index = {"schemaVersion": 2, "manifests": [
        {"mediaType": manifest["mediaType"], "digest": manifest_digest,
         "size": len(manifest_bytes)}]}
    compatibility = [{
        "Config": "blobs/sha256/" + config_digest[7:],
        "RepoTags": None,
        "Layers": ["blobs/sha256/" + layer_digest[7:]],
    }]
    entries = [
        ("manifest.json", json.dumps(compatibility).encode()),
        ("index.json", json.dumps(index).encode()),
        ("blobs/sha256/" + manifest_digest[7:], manifest_bytes),
        ("blobs/sha256/" + config_digest[7:], config),
        ("blobs/sha256/" + layer_digest[7:],
         b"evil-layer" if tamper_layer else layer),
    ]
    with tarfile.open(path, "w") as archive:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        if duplicate:
            info = tarfile.TarInfo("manifest.json")
            info.size = len(entries[0][1])
            archive.addfile(info, io.BytesIO(entries[0][1]))
    return manifest_digest


class ImageGraphTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-tooling-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_complete_oci_graph_passes(self):
        path = self.root / "image.tar"
        expected = write_oci_tar(path)
        result = assets.verify_saved_image(path, expected)
        self.assertEqual(result["saved_root_digest"], expected)
        self.assertGreaterEqual(result["verified_blob_count"], 3)

    def test_tampered_layer_is_rejected(self):
        path = self.root / "image.tar"
        expected = write_oci_tar(path, tamper_layer=True)
        with self.assertRaisesRegex(ValueError, "saved_image_blob_hash_changed"):
            assets.verify_saved_image(path, expected)

    def test_duplicate_member_is_rejected(self):
        path = self.root / "image.tar"
        expected = write_oci_tar(path, duplicate=True)
        with self.assertRaisesRegex(ValueError, "saved_image_duplicate_members"):
            assets.verify_saved_image(path, expected)

    def test_wrong_platform_is_rejected(self):
        path = self.root / "image.tar"
        expected = write_oci_tar(path, arch="arm64")
        with self.assertRaisesRegex(ValueError, "saved_image_platform_changed"):
            assets.verify_saved_image(path, expected)

    def test_tag_is_not_a_pinned_image(self):
        path = self.root / "image.tar"
        write_oci_tar(path)
        with self.assertRaisesRegex(ValueError, "backup_image_digest_required"):
            assets.verify_saved_image(path, "powersystem-stage4-api")


class RestoredOciTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-restored-oci-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "release-assets"
        self.root.mkdir()

    def _manifest(self, expected, result, *, legacy=False):
        row = {"file": "frontend-image.tar", "image": expected}
        if not legacy:
            row.update(result)
        (self.root / "manifest.json").write_text(json.dumps({"frontend_image": row}), encoding="utf-8")

    def test_restored_image_graph_matches_manifest(self):
        path = self.root / "frontend-image.tar"
        expected = write_oci_tar(path)
        result = assets.verify_saved_image(path, expected)
        self._manifest(expected, result)
        self.assertEqual(oci_restore.main(["--root", str(self.root)]), 0)

    def test_restored_image_graph_proof_change_is_rejected(self):
        path = self.root / "frontend-image.tar"
        expected = write_oci_tar(path)
        result = assets.verify_saved_image(path, expected)
        result["verified_blob_count"] += 1
        self._manifest(expected, result)
        with self.assertRaisesRegex(ValueError, "restored_image_graph_proof_changed"):
            oci_restore.main(["--root", str(self.root)])

    def test_legacy_manifest_is_reported_not_overclaimed(self):
        path = self.root / "frontend-image.tar"
        expected = write_oci_tar(path)
        self._manifest(expected, {}, legacy=True)
        self.assertEqual(oci_restore.main(["--root", str(self.root)]), 0)


class FakeBlocked(RuntimeError):
    pass


class FakeController:
    def __init__(self, root, baseline, current):
        self.BACKUP_DIR = root / "backups"
        self.STATE_DIR = root / "state"
        self.release_path = self.STATE_DIR / "releases" / "r1"
        self.baseline = baseline
        self.current = current
        self.rows = [{"id": "gateway"}]
        self.BACKUP_DIR.mkdir(parents=True)
        self.release_path.mkdir(parents=True)
        self.STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.write(self.STATE_DIR / "active.json",
                   {"release": "r1", "manifest_sha256": "x", "gate_file": "gate.json"})
        self.write(self.release_path / "gate.json", {"states": baseline})
        self.Blocked = FakeBlocked

    def read(self, path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def write(self, path, value):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2), encoding="utf-8")

    def sha(self, path):
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()

    def now(self):
        return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())

    def active(self):
        return self.release_path, {}

    def inspect(self):
        return self.rows

    def healthy(self, rows):
        return None

    def states(self, rows):
        return self.current

    def maintenance_states_match(self, before, after, telemetry=None):
        return None

    def backup_maintenance_snapshot(self, path, after=False, archive=None):
        if not after and archive is None:
            raise FakeBlocked("running_baseline_drift")
        return None


class AncestryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-receipt-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.baseline = {"gateway": {"id": "g", "image": "i", "started_at": "a", "restarts": 1}}
        self.current = {"gateway": {"id": "g", "image": "i", "started_at": "b", "restarts": 1}}
        self.fake = FakeController(self.root, self.baseline, self.current)
        self.receipt_path = self.fake.BACKUP_DIR / "powersystem-20261207T000000Z.tar.gz.gpg.v4-maintenance.json"
        self.timing_path = self.fake.BACKUP_DIR / "powersystem-20261207T000000Z.timing.json"
        self.timing = {"status": "failed", "archive_bytes": 0, "uploads": [],
                       "spans": [{"name": "v4_pause"}]}
        self.timing_path.write_text(json.dumps(self.timing), encoding="utf-8")
        pointer = self.fake.read(self.fake.STATE_DIR / "active.json")
        self.receipt_path.write_text(json.dumps({
            "version": 1, "active": pointer, "before": self.baseline,
            "after": self.current, "resumed_at": self.fake.now(),
            "archive": None, "previous_receipt": None,
        }), encoding="utf-8")

    def test_ancestry_binds_current_state_without_acceptance(self):
        output = self.root / "staging" / "v4-maintenance.json"
        result = receipt.snapshot(self.fake, output, previous_receipt=self.receipt_path)
        self.assertEqual(result["restart_ancestry_depth"], 1)
        value = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(value["before"], self.current)
        self.assertFalse(value["acceptance_issued"])
        self.assertEqual(value["previous_receipt"]["path"], str(self.receipt_path.resolve()))

    def test_missing_previous_receipt_fails_closed(self):
        output = self.root / "staging" / "v4-maintenance.json"
        with self.assertRaisesRegex(FakeBlocked, "previous_maintenance_receipt_required"):
            receipt.snapshot(self.fake, output)

    def test_receipt_outside_backup_dir_is_rejected(self):
        outside = self.root / "outside.json"
        outside.write_text(self.receipt_path.read_text(encoding="utf-8"), encoding="utf-8")
        output = self.root / "staging" / "v4-maintenance.json"
        with self.assertRaisesRegex(FakeBlocked, "receipt_path_invalid"):
            receipt.snapshot(self.fake, output, previous_receipt=outside)

    def test_expired_receipt_is_rejected(self):
        value = json.loads(self.receipt_path.read_text(encoding="utf-8"))
        value["resumed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S+00:00",
                                             time.gmtime(time.time() - 2 * 86400))
        self.receipt_path.write_text(json.dumps(value), encoding="utf-8")
        output = self.root / "staging" / "v4-maintenance.json"
        with self.assertRaisesRegex(FakeBlocked, "receipt_expired"):
            receipt.snapshot(self.fake, output, previous_receipt=self.receipt_path)

    def test_chain_mismatch_is_rejected(self):
        value = json.loads(self.receipt_path.read_text(encoding="utf-8"))
        value["after"] = {"gateway": {"id": "other"}}
        self.receipt_path.write_text(json.dumps(value), encoding="utf-8")
        output = self.root / "staging" / "v4-maintenance.json"
        with self.assertRaisesRegex(FakeBlocked, "chain_mismatch"):
            receipt.snapshot(self.fake, output, previous_receipt=self.receipt_path)

    def test_two_level_chain_is_accepted(self):
        middle = {"gateway": {"id": "g", "image": "i", "started_at": "m", "restarts": 1}}
        first = self.fake.BACKUP_DIR / "powersystem-20261206T000000Z.tar.gz.gpg.v4-maintenance.json"
        first_timing = self.fake.BACKUP_DIR / "powersystem-20261206T000000Z.timing.json"
        first_timing.write_text(json.dumps(self.timing), encoding="utf-8")
        first.write_text(json.dumps({
            "version": 1, "active": self.fake.read(self.fake.STATE_DIR / "active.json"),
            "before": self.baseline, "after": middle, "resumed_at": self.fake.now(),
            "archive": None, "previous_receipt": None,
        }), encoding="utf-8")
        value = json.loads(self.receipt_path.read_text(encoding="utf-8"))
        value["before"] = middle
        value["previous_receipt"] = {"path": str(first), "sha256": self.fake.sha(first)}
        self.receipt_path.write_text(json.dumps(value), encoding="utf-8")
        output = self.root / "staging" / "v4-maintenance.json"
        result = receipt.snapshot(self.fake, output, previous_receipt=self.receipt_path)
        self.assertEqual(result["restart_ancestry_depth"], 2)


class GuardBashTests(unittest.TestCase):
    def test_project_guard_runs_its_branches_without_docker(self):
        run = subprocess.run(["bash", str(HERE / "test_restore_project_guard.sh")],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("GUARD_OK", run.stdout)

    def test_restore_stop_runs_success_failure_and_query_error(self):
        run = subprocess.run(["bash", str(HERE / "test_restore_stop.sh")],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("STOP_OK", run.stdout)


class StaticToolingTests(unittest.TestCase):
    def read(self, name):
        return (HERE / name).read_text(encoding="utf-8")

    def test_backup_uses_portable_receipt_helper(self):
        text = self.read("backup.sh")
        self.assertIn("backup-maintenance-receipt.py", text)
        self.assertNotIn("backup_maintenance_snapshot", text)
        self.assertNotIn("telemetry-reset-20261206-r1", text)
        self.assertNotIn("backup-r4", text)

    def test_assets_verify_complete_oci_graph(self):
        text = self.read("backup-release-assets.py")
        self.assertIn("def verify_saved_image", text)
        self.assertIn("saved_image_root_binding_changed", text)
        self.assertIn("saved_image_blob_hash_changed", text)
        self.assertNotIn("telemetry-reset-20261206-r1", text)

    def test_receipt_helper_does_not_hardcode_batch(self):
        text = self.read("backup-maintenance-receipt.py")
        self.assertIn("running_baseline_drift", text)
        self.assertIn("previous_receipt", text)
        self.assertIn("acceptance_issued", text)
        self.assertNotIn("telemetry-reset-20261206-r1", text)

    def test_restore_is_isolated_and_pinned(self):
        compose = self.read("restore-compose.yaml")
        script = self.read("restore-verify.sh")
        for needle in ("internal: true", "mem_limit:", "cpus:", "qdrant-restore",
                       "POWERSYSTEM_RESTORE_POSTGRES_IMAGE"):
            self.assertIn(needle, compose)
        self.assertNotIn("ports:", compose)
        for needle in ("POWERSYSTEM_RESTORE_ENV_FILE", "POWERSYSTEM_RESTORE_PROJECT",
                       "--pull never", "isolated_maintenance_resumed=true",
                       "restored_startup_complete=true", "PYTHONPATH=/app",
                       "restore-rag.py", "verify-restored-oci.py", "require_image",
                       "isolated_no_host_ports=true", "rag_table_counts_match=true",
                       "restore-project-guard.sh", "project_is_fresh",
                       "install_restore_stop_traps"):
            self.assertIn(needle, script)
        self.assertNotIn("telemetry-reset-20261206-r1", script)

    def test_project_guard_and_stop_helper_fail_closed(self):
        guard = self.read("restore-project-guard.sh")
        for needle in ("return 2", "docker ps -aq", "docker network ls", "docker volume ls"):
            self.assertIn(needle, guard)
        stop = self.read("restore-stop.sh")
        for needle in ("stop_owned_containers", "restore_stop_query_failed",
                       "restore_on_exit", "install_restore_stop_traps",
                       "restore_containers_stopped=false"):
            self.assertIn(needle, stop)

    def test_restore_rag_checks_history_vectors_and_model(self):
        text = self.read("restore-rag.py")
        for needle in ("rag_turns", "rag_sessions", "rag-vectors.tar",
                       "points_count", "Embedding", "semantic"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
