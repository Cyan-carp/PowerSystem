#!/usr/bin/env python3
"""Capacity wiring tests for the frozen external PG adapter interface."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import identity
import plan_guard
import report
import pg_bridge


def _policy(root: Path, *, enabled: bool) -> identity.Policy:
    data = json.loads((HERE / "policy.json").read_text(encoding="utf-8"))
    layout = identity.layout_from_root(str(root))
    data["identity"]["capacity_root"] = str(root / "capacity")
    data["identity"]["hostname"] = __import__("platform").node()
    machine = identity.machine_id_sha256()
    if machine:
        data["identity"]["machine_id_sha256"] = machine
    data["state"]["state_dir"] = str(root / "state")
    roots = {
        "application_logs": layout.log_root, "runtime_releases": layout.releases,
        "backup_sets": layout.backup_root, "simulator_generated": layout.simulator_root,
        "pg_inbox": str(root / "pg"), "container_logs": os.path.join(layout.docker_root, "containers"),
        "build_cache": layout.docker_root,
    }
    for path in roots.values():
        Path(path).mkdir(parents=True, exist_ok=True)
    (root / "capacity").mkdir(exist_ok=True)
    (root / "state").mkdir(exist_ok=True)
    data["identity"]["filesystem_id"] = str(os.stat(root / "capacity").st_dev)
    for item in data["resources"]:
        item["root"] = roots[item["resource_id"]]
    binary = root / "pg-retention"
    binary.write_bytes(b"fake-go-binary")
    pg_state = root / "pg-state"
    pg_state.mkdir(exist_ok=True)
    os.chmod(pg_state, 0o700)
    data["pg"] = {
        "enabled": enabled, "binary": str(binary),
        "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "state_dir": str(pg_state), "success_days": 30, "quarantined_days": 90,
    }
    path = root / "policy.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return identity.load_policy(path)


class FakeAdapter(types.ModuleType):
    def __init__(self):
        super().__init__("pg_retention")
        self.calls = []

    def config_fingerprint(self, config):
        return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()

    def invoke_pg(self, config, *, mode, budget=None, confirm_plan=None):
        self.calls.append((dict(config), mode, confirm_plan))
        status = "applied" if mode == "apply" else "planned"
        return {"schema_version": 1, "resource_id": "pg_inbox", "status": status,
                "plan_id": "pg-plan-1", "counts": {"device_days": 2}, "budget": {"seconds": 30},
                "reclaim": {"os_bytes_released": 0}, "blocked_reasons": [],
                "audit_id": "1/2026-12-05/1",
                "config_sha256": self.config_fingerprint(config)}


class PgWiringTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-pg-wire-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fake = FakeAdapter()
        self.patch = patch.dict(sys.modules, {"pg_retention": self.fake})
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_plan_contains_only_controlled_pg_fields(self):
        policy = _policy(self.root, enabled=True)
        layout = identity.layout_from_root(str(self.root))
        result = report.build_report(policy, mode="plan", layout=layout)
        resource = next(item for item in result["resources"] if item["kind"] == "pg_inbox")
        self.assertEqual(resource["status"], "planned")
        self.assertEqual(resource["pg_plan_id"], "pg-plan-1")
        self.assertEqual(resource["config_sha256"], self.fake.config_fingerprint(policy.raw["pg"]))
        manifest_text = json.dumps(result["manifest"], ensure_ascii=False)
        self.assertNotIn(str(policy.raw["pg"]["binary"]), manifest_text)
        self.assertNotIn(str(policy.raw["pg"]["state_dir"]), manifest_text)
        self.assertNotIn("CAPACITY_DATABASE_URL", manifest_text)

    def test_disabled_or_missing_adapter_is_blocked_without_call(self):
        policy = _policy(self.root, enabled=False)
        layout = identity.layout_from_root(str(self.root))
        result = report.build_report(policy, mode="plan", layout=layout)
        resource = next(item for item in result["resources"] if item["kind"] == "pg_inbox")
        self.assertEqual(resource["status"], "disabled")
        self.assertEqual(self.fake.calls, [])
        policy2 = _policy(self.root, enabled=True)
        with patch.dict(sys.modules, {"pg_retention": None}):
            result2 = report.build_report(policy2, mode="plan", layout=layout)
        resource2 = next(item for item in result2["resources"] if item["kind"] == "pg_inbox")
        self.assertEqual(resource2["status"], "blocked")

    def test_apply_uses_current_policy_config_and_confirm_plan(self):
        policy = _policy(self.root, enabled=True)
        resource = {"resource_id": "pg_inbox", "kind": "pg_inbox",
                    "root": str(self.root / "pg"), "pg_plan_id": "pg-plan-1", "status": "planned"}
        applied = pg_bridge.apply_resource(policy, resource)
        self.assertEqual(applied["status"], "applied", applied)
        config, mode, confirm = self.fake.calls[-1]
        self.assertEqual(mode, "apply")
        self.assertEqual(confirm, "pg-plan-1")
        self.assertEqual(config, policy.raw["pg"])



    def test_pg_state_dir_must_be_prepared(self):
        policy = _policy(self.root, enabled=True)
        state_dir = Path(policy.raw["pg"]["state_dir"])
        state_dir.rmdir()
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.root / "policy.json")

    def test_pg_auto_schedule_is_explicitly_gated(self):
        policy = _policy(self.root, enabled=True)
        layout = identity.layout_from_root(str(self.root))
        result = report.build_report(policy, mode="plan", layout=layout, pg_allowed=False)
        resource = next(item for item in result["resources"] if item["kind"] == "pg_inbox")
        self.assertEqual(resource["status"], "blocked")
        self.assertEqual(resource["reason"], "pg_auto_schedule_not_allowed")
        self.assertEqual(self.fake.calls, [])
if __name__ == "__main__":
    unittest.main()
