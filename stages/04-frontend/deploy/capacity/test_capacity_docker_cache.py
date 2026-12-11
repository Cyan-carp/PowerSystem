#!/usr/bin/env python3
"""P1 Docker cache planning tests; no daemon or prune is used."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import docker_cache
import identity


class DockerCacheTests(unittest.TestCase):
    def setUp(self):
        policy = identity.load_policy(HERE / "policy.json")
        self.policy = policy
        self.layout = identity.ProjectLayout(
            root=identity.PROJECT_ROOT,
            production_stack="/opt/powersystem/runtime/production-stack",
            releases="/opt/powersystem/runtime/production-stack/releases",
            log_root=identity.APPLICATION_LOG_ROOT,
            backup_root=identity.BACKUP_ROOT,
            simulator_root=identity.SIMULATOR_VOLUME_ROOT,
            verified_resources=frozenset({"build_cache"}),
        )

    def _builder_policy(self):
        data = json.loads((HERE / "policy.json").read_text(encoding="utf-8"))
        data["docker"].update({
            "context": "powersystem-build", "builder": "powersystem-capacity-builder",
            "driver": "remote", "endpoint": "unix:///run/powersystem-capacity/buildkitd.sock"})
        folder = tempfile.TemporaryDirectory(prefix="cap-cache-policy-")
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "policy.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return identity.load_policy(path)

    def test_no_inventory_is_blocked(self):
        result = docker_cache.plan_docker_cache(self.policy, self.layout)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("no_daemon_access", result["reason"])

    def test_only_unreferenced_project_idle_items_are_planned(self):
        inventory = [
            {"id": "sha256:old", "project": "powersystem-stage4", "kind": "build_cache", "builder": "powersystem-exclusive", "bytes": 100, "idle_seconds": 8 * 86400},
            {"id": "sha256:live", "project": "powersystem-stage4", "kind": "build_cache", "builder": "powersystem-exclusive", "bytes": 10, "idle_seconds": 8 * 86400, "referenced": True},
            {"id": "sha256:other", "project": "other", "kind": "image", "bytes": 10, "idle_seconds": 8 * 86400},
        ]
        result = docker_cache.plan_docker_cache(self.policy, self.layout, inventory=inventory, live_refs=["sha256:live"])
        self.assertEqual(result["status"], "planned")
        self.assertEqual([item["id"] for item in result["candidates"]], ["sha256:old"])
        self.assertEqual(result["protected"]["referenced_or_pinned"], 1)
        self.assertEqual(result["protected"]["not_project_build_cache"], 1)

    def test_apply_requires_live_refs_and_rechecks(self):
        inventory = [{"id": "sha256:old", "project": "powersystem-stage4", "kind": "build_cache", "builder": "powersystem-exclusive", "bytes": 1, "idle_seconds": 8 * 86400}]
        plan = docker_cache.plan_docker_cache(self.policy, self.layout, inventory=inventory, live_refs=[])
        applied = docker_cache.apply_docker_cache(plan, remove=lambda _: True, live_refs=["sha256:old"])
        self.assertEqual(applied["status"], "partial")
        self.assertEqual(applied["skipped_apply"][0]["reason"], "became_referenced")
        self.assertEqual(docker_cache.apply_docker_cache(plan, remove=lambda _: True, live_refs=None)["status"], "blocked")



    def test_real_builder_scoped_prune_command_is_exact(self):
        import os
        import types
        old = {key: os.environ.get(key) for key in ("CAPACITY_FAKE_ROOT", "CAPACITY_DOCKER_FAKE")}
        try:
            os.environ["CAPACITY_FAKE_ROOT"] = str(HERE.parents[3] / "artifacts" / "容量治理")
            os.environ["CAPACITY_DOCKER_FAKE"] = str(HERE / "testing_fake_docker.py")
            records = docker_cache.collect_build_cache(builder="powersystem-capacity-builder")
            self.assertEqual([row["id"] for row in records], ["sha256:coldcache", "sha256:newcache"])
            plan = docker_cache.plan_docker_cache(
                self._builder_policy(), self.layout, inventory=records, live_refs=[],
                builder_verified=True, total_cache_bytes=1128000000 + 128000000,
                builder_context="powersystem-build", builder_driver="remote",
                builder_endpoint="unix:///run/powersystem-capacity/buildkitd.sock")
            self.assertEqual(plan["status"], "planned")
            fake_evidence = types.SimpleNamespace(
                builder="powersystem-capacity-builder", builder_verified=True,
                context="powersystem-build", builder_driver="remote",
                builder_endpoint="unix:///run/powersystem-capacity/buildkitd.sock",
                builder_capabilities={"--keep-storage", "--filter", "--force", "--builder"})
            applied = docker_cache.apply_docker_cache(plan, live_refs=[], evidence=fake_evidence, allow=True)
            self.assertEqual(applied["status"], "applied", applied)
            command = applied["command"]
            self.assertIn("buildx", command)
            self.assertIn("prune", command)
            self.assertIn("--builder", command)
            self.assertIn("--keep-storage", command)
            self.assertIn("--filter", command)
            self.assertIn("--context", command)
            self.assertNotIn("system", command)
            self.assertNotIn("image", command)
            self.assertNotIn("volume", command)
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_context_change_blocks_prune(self):
        import types
        inventory = [{"id": "sha256:old", "project": "powersystem-stage4", "kind": "build_cache",
                      "builder": "powersystem-capacity-builder", "bytes": 1, "idle_seconds": 8 * 86400}]
        plan = docker_cache.plan_docker_cache(self._builder_policy(), self.layout,
                                              inventory=inventory, live_refs=[],
                                              builder_verified=True, builder_context="powersystem-build",
                                              builder_driver="remote",
                                              builder_endpoint="unix:///run/powersystem-capacity/buildkitd.sock")
        fake = types.SimpleNamespace(builder="powersystem-capacity-builder", builder_verified=True,
                                     context="other-context", builder_driver="remote",
                                     builder_endpoint="unix:///run/powersystem-capacity/buildkitd.sock",
                                     builder_capabilities={"--keep-storage", "--filter", "--force", "--builder"})
        blocked = docker_cache.apply_docker_cache(plan, live_refs=[], evidence=fake, allow=True)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["reason"], "builder_context_changed")
if __name__ == "__main__":
    unittest.main()
