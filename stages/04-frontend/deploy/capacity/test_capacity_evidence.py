#!/usr/bin/env python3
"""Evidence collector tests using the isolated fake Docker executable."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import evidence
import identity


def build_fixture(root: Path, *, with_builder: bool = False) -> identity.Policy:
    data = json.loads((HERE / "policy.json").read_text(encoding="utf-8"))
    layout = identity.layout_from_root(str(root))
    data["identity"]["capacity_root"] = str(root / "capacity")
    data["state"]["state_dir"] = str(root / "state")
    roots = {
        "application_logs": layout.log_root,
        "runtime_releases": layout.releases,
        "backup_sets": layout.backup_root,
        "simulator_generated": layout.simulator_root,
        "pg_inbox": str(root / "pg"),
        "container_logs": os.path.join(layout.docker_root, "containers"),
        "build_cache": layout.docker_root,
    }
    for name, path in roots.items():
        Path(path).mkdir(parents=True, exist_ok=True)
    (root / "capacity").mkdir(exist_ok=True)
    (root / "state").mkdir(exist_ok=True)
    for item in data["resources"]:
        item["root"] = roots[item["resource_id"]]
    stack = Path(layout.production_stack)
    stack.mkdir(parents=True, exist_ok=True)
    release = Path(layout.releases) / "r3"
    release.mkdir(exist_ok=True)
    manifest = release / "manifest.json"
    manifest.write_text(json.dumps({"release": "r3", "parent": "r2"}), encoding="utf-8")
    digest = __import__("hashlib").sha256(manifest.read_bytes()).hexdigest()
    (stack / "active.json").write_text(json.dumps({"release": "r3", "manifest_sha256": digest}), encoding="utf-8")
    (stack / "acceptance-r3.json").write_text(json.dumps({"passed": True, "manifest_sha256": digest}), encoding="utf-8")
    if with_builder:
        data["docker"].update({
            "context": "powersystem-build", "builder": "powersystem-capacity-builder",
            "driver": "remote", "endpoint": "unix:///run/powersystem-capacity/buildkitd.sock",
        })
    policy_path = root / "policy.json"
    policy_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return identity.load_policy(policy_path)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-evidence-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.policy = build_fixture(self.root)
        self.old_env = {key: os.environ.get(key) for key in
                        ("CAPACITY_FAKE_ROOT", "CAPACITY_DOCKER_FAKE", "CAPACITY_FAKE_CONTEXTS")}
        os.environ["CAPACITY_FAKE_ROOT"] = str(self.root)
        os.environ["CAPACITY_DOCKER_FAKE"] = str(HERE / "testing_fake_docker.py")
        os.environ.pop("CAPACITY_FAKE_CONTEXTS", None)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_collects_default_daemon_evidence_without_builder(self):
        from budget import RunBudget
        evidence_data = evidence.collect_docker_evidence(self.policy, budget=RunBudget.from_policy(self.policy))
        self.assertTrue(evidence_data.available, evidence_data.errors)
        self.assertFalse(evidence_data.builder_verified)
        self.assertEqual(evidence_data.builder_reason, "dedicated_builder_not_configured")
        self.assertEqual(evidence_data.cache_records, [])
        self.assertEqual(len(evidence_data.containers), 1)
        self.assertTrue(evidence_data.containers[0]["running"])
        self.assertEqual(len(evidence_data.volumes), 1)
        layout = identity.layout_from_root(str(self.root))
        backed = evidence.layout_with_evidence(layout, evidence_data)
        self.assertIn("application_logs", backed.verified_resources)
        self.assertIn("backup_sets", backed.verified_resources)
        self.assertIn("simulator_generated", backed.verified_resources)
        self.assertIn("container_logs", backed.verified_resources)
        self.assertNotIn("build_cache", backed.verified_resources)

    def test_dedicated_builder_evidence_requires_verified_context(self):
        from budget import RunBudget
        policy = build_fixture(self.root, with_builder=True)
        os.environ["CAPACITY_FAKE_CONTEXTS"] = "powersystem-build"
        evidence_data = evidence.collect_docker_evidence(policy, budget=RunBudget.from_policy(policy))
        self.assertTrue(evidence_data.available, evidence_data.errors)
        self.assertTrue(evidence_data.context_verified)
        self.assertTrue(evidence_data.builder_verified)
        self.assertEqual(len(evidence_data.cache_records), 2)
        self.assertEqual(evidence_data.cache_records[0]["id"], "sha256:coldcache")

    def test_budget_exhaustion_is_bounded_not_unbounded_output(self):
        from budget import RunBudget
        budget = RunBudget.from_policy(self.policy)
        budget.entries = budget.max_entries
        result = evidence.collect_docker_evidence(self.policy, budget=budget)
        self.assertFalse(result.available)
        self.assertIn("budget", " ".join(result.errors).lower() or "BudgetExhausted")


if __name__ == "__main__":
    unittest.main()
