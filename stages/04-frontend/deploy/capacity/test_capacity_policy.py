#!/usr/bin/env python3
"""P0 policy schema/unit tests. No external services or dependencies."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import identity


def default_policy_dict() -> dict:
    return json.loads((HERE / "policy.json").read_text(encoding="utf-8"))


class PolicyTests(unittest.TestCase):
    def write_policy(self, data: dict) -> Path:
        directory = Path(tempfile.mkdtemp(prefix="cap-policy-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(directory, ignore_errors=True))
        path = directory / "policy.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def test_default_policy_has_schema_version_and_explicit_units(self):
        policy = identity.load_policy(HERE / "policy.json")
        self.assertEqual(policy.raw["schema_version"], 1)
        logs = policy.raw["retention"]["file_logs"]
        self.assertEqual(logs["duration_seconds"], 604800)
        self.assertEqual(logs["limit_bytes"], 1073741824)
        self.assertEqual(logs["min_guard_seconds"], 86400)
        self.assertEqual(policy.raw["retention"]["backup_sets"]["min_sets_count"], 3)
        self.assertEqual(policy.raw["retention"]["runtime_releases"]["min_versions_count"], 2)
        self.assertEqual(len(policy.resources), len(identity.RESOURCE_KINDS))
        self.assertEqual(len(policy.sha256), 64)

    def test_policy_load_is_stable(self):
        first = identity.load_policy(HERE / "policy.json")
        second = identity.load_policy(HERE / "policy.json")
        self.assertEqual(first.sha256, second.sha256)

    def test_unknown_top_level_key_rejected(self):
        data = default_policy_dict()
        data["extra"] = 1
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

    def test_unknown_nested_key_rejected(self):
        data = default_policy_dict()
        data["budgets"]["duration_seconds"] = 30
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

    def test_unknown_unit_key_rejected(self):
        data = default_policy_dict()
        data["retention"]["file_logs"]["duration_ms"] = 604800000
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

    def test_wrong_schema_version_rejected(self):
        data = default_policy_dict()
        data["schema_version"] = 2
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

    def test_duplicate_json_key_rejected(self):
        raw = '{"schema_version":1,"schema_version":1,"project_id":"powersystem"}'
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
            handle.write(raw)
            path = Path(handle.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(path)

    def test_ratio_and_negative_number_rejected(self):
        data = default_policy_dict()
        data["thresholds"]["warning_used_ratio"] = 1.5
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

        data = default_policy_dict()
        data["budgets"]["max_bytes_per_round_bytes"] = -1
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

    def test_threshold_order_rejected(self):
        data = default_policy_dict()
        data["thresholds"]["warning_used_ratio"] = 0.95
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

    def test_unknown_resource_id_and_kind_rejected(self):
        data = default_policy_dict()
        data["resources"][0]["resource_id"] = "made_up_resource"
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

        data = default_policy_dict()
        data["resources"][0]["kind"] = "release_assets"
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

    def test_relative_or_dotdot_root_rejected(self):
        data = default_policy_dict()
        data["resources"][0]["root"] = "relative/logs"
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

        data = default_policy_dict()
        data["resources"][0]["root"] = "/var/log/../log"
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

    def test_state_dir_under_resource_root_rejected(self):
        data = default_policy_dict()
        data["state"]["state_dir"] = "/var/lib/docker/capacity-state"
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

    def test_minimum_guards_cannot_be_weakened(self):
        data = default_policy_dict()
        data["retention"]["file_logs"]["min_guard_seconds"] = 3600
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

        data = default_policy_dict()
        data["retention"]["backup_sets"]["min_sets_count"] = 2
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

    def test_schema_version_must_be_integer_one(self):
        for value in (1.0, True):
            data = default_policy_dict()
            data["schema_version"] = value
            with self.assertRaises(identity.PolicyError):
                identity.load_policy(self.write_policy(data))

    def test_round_budget_cannot_exceed_contract_30_seconds(self):
        data = default_policy_dict()
        data["budgets"]["round_budget_seconds"] = 31
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

    def test_integer_units_reject_float_values(self):
        data = default_policy_dict()
        data["retention"]["file_logs"]["duration_seconds"] = 604800.0
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

    def test_hysteresis_cannot_make_recovery_line_negative(self):
        data = default_policy_dict()
        data["thresholds"]["warning_used_ratio"] = 0.05
        data["thresholds"]["warning_inode_ratio"] = 0.05
        data["thresholds"]["hysteresis_ratio"] = 0.1
        with self.assertRaises(identity.PolicyError):
            identity.load_policy(self.write_policy(data))

    def test_nan_and_infinite_numbers_rejected(self):
        for value in (float("nan"), float("inf")):
            data = default_policy_dict()
            data["thresholds"]["warning_used_ratio"] = value
            with self.assertRaises(identity.PolicyError):
                identity.load_policy(self.write_policy(data))


if __name__ == "__main__":
    unittest.main()
