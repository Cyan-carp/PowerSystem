#!/usr/bin/env python3
"""R2 fault-scope checks: global stops vs single-resource degradation.

These cases pin the CAP-R2-CONTRACT-v1 behavior without re-running the full
capacity suite: a bad resource root blocks only that resource, while global
host/capacity/state failures still stop every scan.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import evidence
import identity
import report
import test_capacity_pg_wiring as fixture

ENV_KEYS = ("CAPACITY_FAKE_ROOT", "CAPACITY_DOCKER_FAKE", "CAPACITY_LAYOUT_ROOT",
            "CAPACITY_FAKE_CONTEXTS", "CAPACITY_FAKE_BREAK")


class R2FaultScopeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-r2-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.policy = fixture._policy(self.root, enabled=False)
        self.layout = identity.layout_from_root(str(self.root))
        self._build_releases()
        self._build_backups()
        self.old_env = {key: os.environ.get(key) for key in ENV_KEYS}
        self.addCleanup(self._restore_env)
        os.environ.update({
            "CAPACITY_FAKE_ROOT": str(self.root),
            "CAPACITY_DOCKER_FAKE": str(HERE / "testing_fake_docker.py"),
            "CAPACITY_LAYOUT_ROOT": str(self.root),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        })
        os.environ.pop("CAPACITY_FAKE_CONTEXTS", None)
        os.environ.pop("CAPACITY_FAKE_BREAK", None)

    def _restore_env(self):
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _build_releases(self):
        stack = Path(self.layout.production_stack)
        releases = Path(self.layout.releases)
        stack.mkdir(parents=True, exist_ok=True)
        releases.mkdir(parents=True, exist_ok=True)
        for index, name in enumerate(("r1", "r2", "r3")):
            target = releases / name
            target.mkdir(exist_ok=True)
            manifest = target / "manifest.json"
            manifest.write_text(json.dumps({
                "release": name, "parent": None if name == "r1" else f"r{index}",
                "image": "sha256:liveimage"}), encoding="utf-8")
            digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
            (stack / f"acceptance-{name}.json").write_text(
                json.dumps({"passed": True, "manifest_sha256": digest}), encoding="utf-8")
        active = (releases / "r3" / "manifest.json").read_bytes()
        (stack / "active.json").write_text(json.dumps({
            "release": "r3", "manifest_sha256": hashlib.sha256(active).hexdigest()}), encoding="utf-8")
        old = releases / "old-1"
        old.mkdir(exist_ok=True)
        old_manifest = old / "manifest.json"
        old_manifest.write_text(json.dumps({
            "release": "old-1", "parent": None, "image": "sha256:liveimage"}), encoding="utf-8")
        old_digest = hashlib.sha256(old_manifest.read_bytes()).hexdigest()
        (stack / "acceptance-old-1.json").write_text(
            json.dumps({"passed": True, "manifest_sha256": old_digest}), encoding="utf-8")

    def _build_backups(self, count: int = 3):
        root = Path(self.layout.backup_root)
        root.mkdir(parents=True, exist_ok=True)
        for index in range(count):
            name = f"2026120{index + 1}T000000Z"
            archive = root / f"powersystem-{name}.tar.gz.gpg"
            archive.write_bytes(name.encode("utf-8"))
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            manifest = Path(str(archive) + ".manifest.json")
            manifest.write_text(json.dumps({"set": name, "archive_sha256": digest}), encoding="utf-8")
            manifest_digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
            Path(str(archive) + ".restore-verified.json").write_text(json.dumps({
                "status": "ok", "isolated_restore": True, "archive_sha256": digest,
                "collection_manifest_sha256": manifest_digest,
                "collection_content_hash": manifest_digest}), encoding="utf-8")
            stamp = time.time() - 3600
            os.utime(archive, (stamp, stamp))

    def _report(self, policy=None, probe=None):
        policy = policy or self.policy
        evidence_data = evidence.collect_docker_evidence(policy)
        return evidence_data, report.build_report(policy, mode="report",
                                                  probe=probe, docker_evidence=evidence_data)

    def _resource(self, result, resource_id):
        return next(item for item in result["resources"] if item["resource_id"] == resource_id)

    def _remove_log_root(self):
        shutil.rmtree(self.layout.log_root)

    def test_missing_log_root_blocks_only_that_resource(self):
        self._remove_log_root()
        check = identity.verify_identity(self.policy)
        self.assertEqual(check.status, "host_path_verified")
        self.assertFalse(check.blocked)
        self.assertEqual(check.resources["application_logs"]["status"], "missing")
        self.assertEqual(check.resources["application_logs"]["reason"], "root_missing")

        _, result = self._report()
        logs = self._resource(result, "application_logs")
        backups = self._resource(result, "backup_sets")
        releases = self._resource(result, "runtime_releases")
        self.assertEqual(logs["status"], "blocked")
        self.assertEqual(logs["reason"], "root_missing")
        self.assertFalse(logs["scanned"])
        self.assertIn(backups["status"], {"no_op", "planned"})
        self.assertTrue(backups["scanned"])
        self.assertIn(releases["status"], {"no_op", "planned"})
        self.assertTrue(releases["scanned"])
        self.assertNotEqual(result["status"], "blocked")

        coverage = result["coverage"]
        self.assertFalse(coverage["all_resources_scanned"])
        self.assertLess(coverage["resources_scanned"], coverage["resources_total"])
        self.assertIn({"resource_id": "application_logs", "status": "blocked",
                       "reason": "root_missing"}, coverage["unscanned"])
        # Pagination of the scannable set is complete; coverage is not claimed.
        self.assertTrue(result["scan_complete"])
        self.assertFalse(result["coverage"]["all_resources_scanned"])
        self.assertEqual(result["identity"]["resources"]["application_logs"]["reason"], "root_missing")

    def test_cli_report_keeps_partial_coverage(self):
        self._remove_log_root()
        run = subprocess.run([sys.executable, "-B", str(HERE / "maintenance.py"), "report",
                              "--policy", str(self.root / "policy.json")],
                             capture_output=True, text=True, cwd=str(HERE), env=dict(os.environ),
                             timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr or run.stdout[-1200:])
        payload = json.loads(run.stdout)
        logs = next(item for item in payload["resources"]
                    if item["resource_id"] == "application_logs")
        self.assertEqual(logs["status"], "blocked")
        self.assertEqual(logs["reason"], "root_missing")
        self.assertFalse(payload["coverage"]["all_resources_scanned"])
        self.assertTrue(payload["scan_complete"])
        self.assertNotEqual(payload["status"], "blocked")

    def test_regular_file_log_root_blocks_only_that_resource(self):
        self._remove_log_root()
        Path(self.layout.log_root).write_text("not a directory", encoding="utf-8")
        check = identity.verify_identity(self.policy)
        self.assertEqual(check.status, "host_path_verified")
        self.assertFalse(check.blocked)
        self.assertEqual(check.resources["application_logs"]["status"], "rejected")
        self.assertEqual(check.resources["application_logs"]["reason"], "root_not_directory")

        _, result = self._report()
        logs = self._resource(result, "application_logs")
        self.assertEqual(logs["status"], "blocked")
        self.assertEqual(logs["reason"], "root_not_directory")
        self.assertTrue(self._resource(result, "backup_sets")["scanned"])
        self.assertNotEqual(result["status"], "blocked")

    def test_global_host_mismatch_stops_all_and_keeps_scan_complete_false(self):
        observed = identity.observe_host(self.policy.capacity_root)
        wrong = identity.HostProbe("not-the-policy-host", observed.machine_id_sha256,
                                   observed.filesystem_id, observed.platform_name)
        result = report.build_report(self.policy, mode="report", probe=wrong,
                                        docker_evidence=evidence.collect_docker_evidence(self.policy))
        self.assertTrue(result["identity"]["blocked"])
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["scan_complete"])
        self.assertEqual(result["coverage"]["resources_scanned"], 0)
        self.assertFalse(result["coverage"]["all_resources_scanned"])
        for resource in result["resources"]:
            self.assertEqual(resource["status"], "blocked")
            self.assertEqual(resource["reason"], "identity_unverified_no_scan")

    def test_default_daemon_without_builder_keeps_reference_evidence(self):
        evidence_data = evidence.collect_docker_evidence(self.policy)
        self.assertTrue(evidence_data.available, evidence_data.errors)
        self.assertIsNone(evidence_data.context)
        self.assertFalse(evidence_data.context_verified)
        self.assertIsNone(evidence_data.builder)
        self.assertFalse(evidence_data.builder_verified)
        self.assertEqual(evidence_data.builder_reason, "dedicated_builder_not_configured")
        self.assertTrue(evidence_data.references_complete)
        self.assertEqual(evidence_data.cache_records, [])
        self.assertEqual(len(evidence_data.containers), 1)
        layout = evidence.layout_with_evidence(self.layout, evidence_data)
        self.assertIn("application_logs", layout.verified_resources)
        self.assertIn("backup_sets", layout.verified_resources)
        self.assertIn("container_logs", layout.verified_resources)
        self.assertNotIn("build_cache", layout.verified_resources)

    def _policy_with_docker(self, **docker):
        data = json.loads((self.root / "policy.json").read_text(encoding="utf-8"))
        data["docker"] = {**data.get("docker", {}), **docker}
        path = self.root / "policy-docker.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return identity.load_policy(path)

    def test_verified_context_and_builder_still_work(self):
        policy = self._policy_with_docker(context="powersystem-build",
                                          builder="powersystem-capacity-builder",
                                          driver="remote",
                                          endpoint="unix:///run/powersystem-capacity/buildkitd.sock")
        os.environ["CAPACITY_FAKE_CONTEXTS"] = "powersystem-build"
        evidence_data = evidence.collect_docker_evidence(policy)
        self.assertTrue(evidence_data.available, evidence_data.errors)
        self.assertTrue(evidence_data.context_verified)
        self.assertTrue(evidence_data.builder_verified)
        self.assertEqual(len(evidence_data.cache_records), 2)

    def test_explicit_default_context_binding_is_verified(self):
        policy = self._policy_with_docker(context="default")
        os.environ["CAPACITY_FAKE_CONTEXTS"] = "default"
        evidence_data = evidence.collect_docker_evidence(policy)
        self.assertTrue(evidence_data.available, evidence_data.errors)
        self.assertEqual(evidence_data.context, "default")
        self.assertTrue(evidence_data.context_verified)
        self.assertTrue(evidence_data.references_complete)
        self.assertFalse(evidence_data.builder_verified)
        self.assertEqual(evidence_data.builder_reason, "dedicated_builder_not_configured")

    def test_configured_context_missing_fails_closed_without_fallback(self):
        policy = self._policy_with_docker(context="powersystem-build",
                                          builder="powersystem-capacity-builder",
                                          driver="remote",
                                          endpoint="unix:///run/powersystem-capacity/buildkitd.sock")
        os.environ["CAPACITY_FAKE_CONTEXTS"] = "default"
        evidence_data = evidence.collect_docker_evidence(policy)
        self.assertFalse(evidence_data.available)
        self.assertEqual(evidence_data.reason, "docker_context_unavailable")
        self.assertFalse(evidence_data.references_complete)
        _, result = self._report(policy)
        logs = self._resource(result, "container_logs")
        self.assertEqual(logs["status"], "blocked")
        self.assertEqual(logs["reason"], "docker_context_unavailable")
        build_cache = self._resource(result, "build_cache")
        self.assertEqual(build_cache["status"], "blocked")
        self.assertEqual(build_cache.get("eligible", []), [])
        releases = self._resource(result, "runtime_releases")
        self.assertEqual(releases.get("eligible", []), [])
        self.assertEqual(releases.get("deleted", []), [])

    def test_context_endpoint_and_daemon_mismatch_fail_closed(self):
        base = dict(context="powersystem-build", builder="powersystem-capacity-builder",
                    driver="remote", endpoint="unix:///run/powersystem-capacity/buildkitd.sock")
        os.environ["CAPACITY_FAKE_CONTEXTS"] = "powersystem-build"
        policy = self._policy_with_docker(**base, context_endpoint="unix:///wrong.sock")
        result = evidence.collect_docker_evidence(policy)
        self.assertFalse(result.available)
        self.assertEqual(result.reason, "docker_context_endpoint_mismatch")

        policy = self._policy_with_docker(**base, daemon_id="OTHER-DAEMON")
        result = evidence.collect_docker_evidence(policy)
        self.assertFalse(result.available)
        self.assertEqual(result.reason, "docker_daemon_identity_mismatch")
        self.assertFalse(result.references_complete)

    def test_incomplete_container_references_are_not_empty(self):
        os.environ["CAPACITY_FAKE_BREAK"] = "ps"
        evidence_data = evidence.collect_docker_evidence(self.policy)
        self.assertTrue(evidence_data.available)
        self.assertFalse(evidence_data.references_complete)
        self.assertEqual(evidence_data.references_reason, "project_containers_unavailable")
        self.assertEqual(evidence_data.containers, [])
        layout = evidence.layout_with_evidence(self.layout, evidence_data)
        self.assertNotIn("application_logs", layout.verified_resources)
        self.assertNotIn("backup_sets", layout.verified_resources)
        self.assertNotIn("container_logs", layout.verified_resources)

        _, result = self._report()
        container_logs = self._resource(result, "container_logs")
        self.assertEqual(container_logs["status"], "blocked")
        self.assertEqual(container_logs["reason"], "project_containers_unavailable")
        releases = self._resource(result, "runtime_releases")
        self.assertGreaterEqual(releases["protected"].get("image_reference_unverified", 0), 1)


if __name__ == "__main__":
    unittest.main()
