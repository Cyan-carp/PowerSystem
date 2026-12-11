#!/usr/bin/env python3
"""Offline budget calculator tests; no server or production access."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import offline_budget


class OfflineBudgetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-budget-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.paths = self._write_fixture()

    def _write(self, name, payload):
        path = self.root / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _write_fixture(self):
        qga = {"exitcode": 0, "exited": 1, "out-truncated": 0}
        initial = self._write("initial.json", {**qga, "out-data": json.dumps({
            "utc": "2026-12-06T17:07:58.155481+00:00",
            "db_sizes": [[{"db": "powersystem", "bytes": 1000}]],
            "wal_bytes": 10})})
        later = self._write("later.json", {**qga, "out-data": json.dumps({
            "database": [{"utc": "2026-12-06T17:08:08.655481+00:00",
                          "database_bytes": 2000, "wal_bytes": 20}]})})
        current = self._write("current.json", {
            "at": "2026-12-06T17:08:18.655481+00:00",
            "database": json.dumps({"database": "powersystem", "size_bytes": 2100}),
            "wal": json.dumps({"wal_bytes": 25})})
        probe = self._write("probe.json", {
            "collected_at_utc": "2026-12-06T17:08:18.655481+00:00",
            "identity": {"active": {"release": "r1"},
                         "active_sha256": "a" * 64},
            "space": {"data_path": {"bytes_available": 10000, "bytes_total": 20000}}})
        sim_initial = self._write("sim-initial.json", {**qga, "out-data": json.dumps({
            "utc": "2026-12-06T16:46:56.636865+00:00",
            "seed": {"generated_rows": 0, "retention_index": True}})})
        sim_start = self._write("sim-start.json", {**qga, "out-data": json.dumps({
            "bindings": {"simulator": {"started_at": "2026-12-06T16:55:36.746459+00:00"}}})})
        sim_current = self._write("sim-current.json", {
            "at": "2026-12-06T17:08:18.655481+00:00",
            "simulator": {"bytes": 500, "generated_max_rowid": 100,
                          "retention_index_info": ["ts_ms", "device_id", "seq"]}})
        return dict(initial=initial, later=later, current=current, probe=probe,
                    sim_initial=sim_initial, sim_start=sim_start, sim_current=sim_current)

    def _build(self, **overrides):
        values = dict(self.paths)
        values.update(overrides)
        return offline_budget.build_report(
            initial_path=str(values["initial"]), later_path=str(values["later"]),
            current_path=str(values["current"]), probe_path=str(values["probe"]),
            sim_initial_path=str(values["sim_initial"]), sim_start_path=str(values["sim_start"]),
            sim_current_path=str(values["sim_current"]), activation="2026-12-06T17:04:00+00:00",
            active_release="r1", active_sha="a" * 64)

    def test_exact_seconds_and_no_pseudo_total_gap(self):
        result = self._build()
        self.assertEqual(result["pg"]["interval_seconds"], "10.500000")
        self.assertEqual(result["status"], "budget_pending_incomplete")
        self.assertIsNone(result["generated"]["byte_trend"])
        self.assertIsNone(result["budget"]["known_growth_bytes"])
        self.assertIsNone(result["budget"]["projected_free_bytes"])
        self.assertIsNone(result["budget"]["projected_shortfall_bytes"])
        self.assertIn("indexes and TOAST", result["lifecycle"]["pg_scope"])
        self.assertIsNone(result["pg"]["wal_growth_bound_bytes"])

    def test_bad_time_order_fails_closed(self):
        later = self._write("later-bad.json", {"exitcode": 0, "exited": 1,
            "out-truncated": 0, "out-data": json.dumps({
            "database": [{"utc": "2026-12-06T17:07:00.000000+00:00",
                          "database_bytes": 2000, "wal_bytes": 20}]})})
        with self.assertRaisesRegex(ValueError, "pg_time_order_invalid"):
            self._build(later=later)

    def test_lifecycle_mismatch_fails_closed(self):
        probe = self._write("probe-bad.json", {
            "collected_at_utc": "2026-12-06T17:08:18.655481+00:00",
            "identity": {"active": {"release": "other"}, "active_sha256": "a" * 64},
            "space": {"data_path": {"bytes_available": 10000, "bytes_total": 20000}}})
        with self.assertRaisesRegex(ValueError, "current_active_identity_mismatch"):
            self._build(probe=probe)

    def test_missing_generated_file_baseline_stays_unknown(self):
        result = self._build()
        self.assertEqual(result["generated"]["initial_rows"], 0)
        self.assertIsNone(result["generated"]["initial_file_bytes"])
        self.assertEqual(result["generated"]["initial_file_bytes_status"],
                         "unknown_no_real_initial_file_size_evidence")
        self.assertIsNone(result["generated"]["byte_trend"])
        self.assertGreater(float(result["generated"]["row_upper_bound_throughput_per_day"]), 0)
        self.assertIn("MAX(rowid)", result["generated"]["row_count_semantics"])


if __name__ == "__main__":
    unittest.main()
