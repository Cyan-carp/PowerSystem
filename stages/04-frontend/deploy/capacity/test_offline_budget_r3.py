#!/usr/bin/env python3
"""R3 input-hardening tests for offline budget evidence."""

from __future__ import annotations

import hashlib
import json
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import offline_budget
from test_offline_budget import OfflineBudgetTests


class OfflineBudgetR3Tests(OfflineBudgetTests):
    def _build_r3(self, *, expected_manifest_path=None, allocated=None, **overrides):
        values = dict(self.paths)
        values.update(overrides)
        return offline_budget.build_report(
            initial_path=str(values["initial"]), later_path=str(values["later"]),
            current_path=str(values["current"]), probe_path=str(values["probe"]),
            sim_initial_path=str(values["sim_initial"]), sim_start_path=str(values["sim_start"]),
            sim_current_path=str(values["sim_current"]), activation="2026-12-06T17:04:00+00:00",
            active_release="r1", active_sha="a" * 64,
            allocated_path=str(allocated) if allocated else None,
            expected_manifest_path=str(expected_manifest_path) if expected_manifest_path else None)

    def _manifest(self, *, tamper=False):
        sources = {}
        for role, key in (("initial_pg", "initial"), ("later_pg", "later"), ("current_pg", "current"),
                          ("current_probe", "probe"), ("simulator_initial", "sim_initial"),
                          ("simulator_start", "sim_start"), ("simulator_current", "sim_current")):
            raw = Path(self.paths[key]).read_bytes()
            sources[role] = {"path": str(self.paths[key]),
                             "sha256": hashlib.sha256(raw).hexdigest()}
        if tamper:
            sources["later_pg"]["sha256"] = "0" * 64
        payload = {"schema_version": 1, "release": "r1", "active_sha256": "a" * 64,
                   "sources": sources}
        return self._write("expected.json", payload)

    def test_expected_manifest_verifies_and_tamper_rejects(self):
        result = self._build_r3(expected_manifest_path=self._manifest())
        self.assertEqual(result["source_provenance"]["mode"], "expected_manifest_verified")
        with self.assertRaisesRegex(ValueError, "expected_source_sha_mismatch"):
            self._build_r3(expected_manifest_path=self._manifest(tamper=True))

    def test_no_manifest_is_provenance_only(self):
        result = self._build_r3()
        self.assertEqual(result["source_provenance"]["mode"], "provenance_only_unverified")
        self.assertIn("not an independent verification", result["source_provenance"]["claim"])

    def test_qga_failure_and_truncation_reject(self):
        payload = json.loads(Path(self.paths["initial"]).read_text(encoding="utf-8"))
        for key, value, reason in (("exitcode", 1, "qga_exitcode_nonzero"),
                                   ("out-truncated", 1, "qga_output_truncated"),
                                   ("exited", 0, "qga_not_exited")):
            changed = dict(payload)
            changed[key] = value
            path = self._write("qga-bad.json", changed)
            with self.assertRaisesRegex(offline_budget.QgaInputError, reason):
                self._build_r3(initial=path)

    def test_missing_space_is_not_zero(self):
        probe = json.loads(Path(self.paths["probe"]).read_text(encoding="utf-8"))
        probe.pop("space", None)
        path = self._write("probe-no-space.json", probe)
        with self.assertRaisesRegex(ValueError, "current_space_missing"):
            self._build_r3(probe=path)

    def test_allocated_group_error_is_unknown_not_zero(self):
        allocated = self._write("allocated-bad.json", {
            "backup_root": {"error": "du_failed", "detail": "timeout"},
            "restore_clear_dirs": {"apparent_bytes": {}, "allocated_bytes": {}},
        })
        result = self._build_r3(allocated=allocated)
        group = result["apparent_allocated"]["groups"]["backup_root"]
        self.assertEqual(group["status"], "unknown")
        self.assertNotIn("apparent_bytes", group)
        self.assertNotIn("allocated_bytes", group)
        self.assertEqual(result["apparent_allocated"]["groups"]["restore_clear_dirs"]["status"],
                         "unknown")

    def test_missing_later_database_is_unknown_not_hardcoded(self):
        result = self._build_r3()
        identity = result["lifecycle"]["database_identity"]
        self.assertFalse(identity["verified"])
        self.assertIsNone(identity["later"])
        self.assertEqual(identity["current"], "powersystem")
        self.assertEqual(result["pg"]["later"]["database_identity_source"],
                         "unknown_legacy_missing_database_name_field")

    def test_sim_max_rowid_is_only_upper_bound(self):
        result = self._build_r3()
        generated = result["generated"]
        self.assertIsNone(generated["byte_trend"])
        self.assertIn("MAX(rowid)", generated["row_count_semantics"])
        self.assertGreater(float(generated["row_upper_bound_throughput_per_day"]), 0)
        self.assertEqual(generated["future_byte_baseline"]["bytes"], 500)

    def test_negative_growth_and_window_reject(self):
        later = self._write("later-negative.json", {"exitcode": 0, "exited": 1, "out-truncated": 0,
            "out-data": json.dumps({"database": [{"utc": "2026-12-06T17:08:08.655481+00:00",
                                                   "database_bytes": 900, "wal_bytes": 20}]})})
        with self.assertRaisesRegex(ValueError, "pg_growth_negative"):
            self._build_r3(later=later)
        current = self._write("current-late.json", {
            "at": "2027-01-08T17:08:18.655481+00:00",
            "database": json.dumps({"database": "powersystem", "size_bytes": 2100}),
            "wal": json.dumps({"wal_bytes": 25})})
        with self.assertRaisesRegex(ValueError, "pg_window_exceeded_30d"):
            self._build_r3(current=current)


if __name__ == "__main__":
    unittest.main()
