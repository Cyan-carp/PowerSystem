#!/usr/bin/env python3
"""P1 state/lock/rate/hysteresis/audit regression tests."""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import identity
import maintenance
import report
import state
from report import DiskSnapshot


def snap(total: int, used: int, free: int) -> DiskSnapshot:
    return DiskSnapshot("/tmp/cap", total, used, free, 1000, 100, 900)


class StateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-state-")
        self.addCleanup(self.temp.cleanup)
        self.store = state.StateStore(self.temp.name, audit_retention_seconds=365 * 86400, audit_limit_bytes=1024 * 1024)

    def test_private_modes_and_atomic_state(self):
        self.store.observe(snap(100, 10, 90), now=100.0)
        self.store.save({"custom": "value"})
        self.assertEqual(self.store.load()["custom"], "value")
        if os.name != "nt":
            self.assertEqual(statistics.mean([os.stat(self.temp.name).st_mode & 0o777]), 0o700)
            self.assertEqual(os.stat(self.store.state_path).st_mode & 0o777, 0o600)

    def test_small_audit_limit_rolls_over_without_unbounded_growth(self):
        store = state.StateStore(str(Path(self.temp.name) / "small-audit"), audit_retention_seconds=365 * 86400, audit_limit_bytes=300)
        for index in range(80):
            store.audit({"event": "x", "index": index, "padding": "p" * 20})
        self.assertLessEqual(store.audit_path.stat().st_size, 900)
        text = store.audit_path.read_text(encoding="utf-8")
        self.assertIn("audit_rollover", text)

    def test_lock_is_single_instance(self):
        with self.store.lock():
            with self.assertRaises(state.LockBusy):
                with self.store.lock():
                    pass

    def test_growth_rate_and_time_to_full(self):
        self.store.observe(snap(1000, 1000, 5000), now=100.0)
        self.store.observe(snap(1000, 1600, 5000), now=160.0)
        growth = self.store.growth(now=160.0)
        self.assertEqual(growth["status"], "ok")
        self.assertAlmostEqual(growth["rate_bytes_per_second"], 10.0)
        self.assertAlmostEqual(growth["time_to_full_seconds"], 500.0)

    def test_invalid_and_negative_samples_do_not_create_fake_rate(self):
        self.store.observe(snap(1000, 1000, 5000), now=100.0)
        self.assertEqual(self.store.growth(now=100.0)["status"], "insufficient_samples")
        self.store.observe(snap(1000, 900, 5000), now=160.0)
        self.assertEqual(self.store.growth(now=160.0)["status"], "negative_growth_ignored")
        self.store.observe(snap(1000, 900, 5000), now=50.0)
        self.assertEqual(self.store.growth(now=160.0)["status"], "invalid_or_reversed_time")

    def test_hysteresis_requires_recovery_band(self):
        self.store.set_last_status("critical")
        thresholds = {
            "warning_used_ratio": 0.75, "critical_used_ratio": 0.85, "emergency_used_ratio": 0.9,
            "warning_inode_ratio": 0.85, "critical_inode_ratio": 0.9, "emergency_inode_ratio": 0.95,
            "hysteresis_ratio": 0.05, "warning_free_bytes": 40 * 1024**3,
        }
        self.store.save({"last_status": "critical", "thresholds": thresholds})
        self.assertEqual(self.store.hysteresis("warning", snap(1000, 700, 60 * 1024**3))["status"], "recovered")
        self.store.save({"last_status": "critical", "thresholds": thresholds})
        self.assertEqual(self.store.hysteresis("warning", snap(1000, 820, 60 * 1024**3))["status"], "not_recovered")

    def test_schedule_persists_samples_and_never_suppresses_escalation(self):
        policy = identity.load_policy(HERE / "policy.json")
        warning = snap(1000, 760, 60 * 1024**3)
        emergency = snap(1000, 920, 60 * 1024**3)
        maintenance.run_schedule(policy, self.temp.name, identity.default_layout(), now=1000, snapshot=warning, auto_apply=False)
        result = maintenance.run_schedule(policy, self.temp.name, identity.default_layout(), now=1060, snapshot=emergency, auto_apply=False)
        self.assertEqual(result["level"], "emergency")
        self.assertEqual(len(self.store.load()["samples"]), 2)
        self.assertEqual(result["growth"]["status"], "ok")

    def _file_plan(self):
        root = Path(self.temp.name) / "logs"
        root.mkdir()
        eligible = []
        for name in ("a.log.1", "b.log.1"):
            path = root / name
            path.write_text("old", encoding="utf-8")
            info = path.stat()
            eligible.append({"path": str(path), "size_bytes": info.st_size, "st_ino": info.st_ino,
                             "st_dev": info.st_dev, "mtime_ns": info.st_mtime_ns})
        info = root.stat()
        resource = {"kind": "file_logs", "resource_id": "logs", "status": "planned", "root": str(root),
                    "root_identity": {"st_dev": info.st_dev, "st_ino": info.st_ino, "realpath": os.path.realpath(root)},
                    "eligible": eligible}
        return {"plan_id": "test-plan", "policy_sha256": "test-policy", "identity": {"blocked": False}, "resources": [resource]}

    def test_enabled_schedule_executes_and_normal_ticks_do_not_rescan(self):
        import logs
        plan = self._file_plan()
        policy = identity.load_policy(HERE / "policy.json")
        actual_apply = logs.apply_logs
        with patch.object(maintenance, "build_report", return_value=plan) as build, patch.object(logs, "apply_logs", side_effect=lambda p: actual_apply(p, open_checker=lambda _: False)):
            first = maintenance.run_schedule(policy, self.temp.name, identity.default_layout(), now=1000, snapshot=snap(1000, 100, 60 * 1024**3), auto_apply=True)
            self.assertEqual(first["status"], "applied")
            self.assertTrue(all(not Path(i["path"]).exists() for i in plan["resources"][0]["eligible"]))
            second = maintenance.run_schedule(policy, self.temp.name, identity.default_layout(), now=1060, snapshot=snap(1000, 100, 60 * 1024**3), auto_apply=True)
            self.assertEqual(second["reason"], "maintenance_not_due")
            self.assertEqual(build.call_count, 1)

    def test_partial_journal_resumes_in_another_process(self):
        import logs
        plan = self._file_plan()
        def interrupted(resource):
            result = logs.apply_logs({**resource, "eligible": resource["eligible"][:1]}, open_checker=lambda _: False)
            return {**result, "status": "partial"}
        first = maintenance._execute_plan(self.store, plan, executors={"file_logs": interrupted})
        self.assertEqual(first["status"], "partial")
        self.assertEqual(len(self.store.incomplete_apply()["plan"]["resources"][0]["eligible"]), 1)
        plan_file = Path(self.temp.name) / "fresh.json"
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        code = "import sys,json;sys.path.insert(0,sys.argv[1]);import state,maintenance,logs;s=state.StateStore(sys.argv[2],audit_retention_seconds=86400,audit_limit_bytes=4096);p=json.load(open(sys.argv[3]));exec('with s.lock():\\n r=maintenance._execute_plan(s,p,executors={\\\"file_logs\\\":lambda x:logs.apply_logs(x,open_checker=lambda _:False)})');print(json.dumps(r))"
        child = subprocess.run([sys.executable, "-B", "-c", code, str(HERE), self.temp.name, str(plan_file)], check=True, capture_output=True, text=True)
        self.assertEqual(json.loads(child.stdout)["status"], "applied")
        self.assertIsNone(self.store.incomplete_apply())

    def test_changed_remaining_file_is_blocked_and_journal_kept(self):
        import logs
        plan = self._file_plan()
        self.store.begin_apply(plan["plan_id"], "test", plan=plan)
        for item in plan["resources"][0]["eligible"]:
            Path(item["path"]).write_text("changed after planning", encoding="utf-8")
        result = maintenance._execute_plan(self.store, plan, executors={"file_logs": lambda p: logs.apply_logs(p, open_checker=lambda _: False)})
        self.assertEqual(result["status"], "blocked")
        self.assertIsNotNone(self.store.incomplete_apply())
        self.assertTrue(all(Path(i["path"]).exists() for i in plan["resources"][0]["eligible"]))

    def test_resource_rotation_index_cycles(self):
        self.assertEqual(self.store.rotation_index(), 0)
        self.store.advance_rotation(3)
        self.assertEqual(self.store.rotation_index(), 1)
        self.store.advance_rotation(3)
        self.assertEqual(self.store.rotation_index(), 2)
        self.store.advance_rotation(3)
        self.assertEqual(self.store.rotation_index(), 0)

    def test_resource_cursor_survives_new_store_instance(self):
        cursor = {"cookie": 4096, "identity": [1, 2, 3]}
        self.store.set_cursor("logs", cursor)
        restarted = state.StateStore(self.temp.name, audit_retention_seconds=86400, audit_limit_bytes=1024)
        self.assertEqual(restarted.cursor_data("logs"), cursor)

    def test_corrupt_state_and_journal_fail_closed(self):
        self.store.state_path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(state.StateError):
            self.store.load()
        self.store.journal_path.write_text("not-json", encoding="utf-8")
        with self.assertRaises(state.StateError):
            self.store.incomplete_apply()

    def test_identity_binding_rejects_changed_policy_or_host(self):
        self.store.bind_identity(hostname="h1", filesystem_id="f1", capacity_root="/cap", policy_sha256="p1")
        with self.assertRaises(state.StateError):
            self.store.bind_identity(hostname="h2", filesystem_id="f1", capacity_root="/cap", policy_sha256="p1")

    def test_ttf_under_24_hours_upgrades_effective_level(self):
        self.assertEqual(self.store.ttf_effective_status("normal", {"time_to_full_seconds": 3600}), "critical")
        self.assertEqual(self.store.ttf_effective_status("normal", {"time_to_full_seconds": 90000}), "normal")

    def test_state_directory_symlink_is_rejected(self):
        if os.name == "nt":
            self.skipTest("symlink creation depends on Windows privilege")
        link = Path(self.temp.name) / "state-link"
        link.symlink_to(self.store.dir, target_is_directory=True)
        with self.assertRaises(state.StateError):
            state.StateStore(str(link), audit_retention_seconds=86400, audit_limit_bytes=1024)

    def test_schedule_samples_each_tick_and_arms_high_water(self):
        policy = identity.load_policy(HERE / "policy.json")
        high = DiskSnapshot("/tmp/cap", 1000, 800, 200, 1000, 900, 100)
        normal = DiskSnapshot("/tmp/cap", 1000, 100, 50 * 1024**3, 1000, 100, 900)
        first = maintenance.run_schedule(policy, self.temp.name, identity.default_layout(), now=1000.0, snapshot=high, auto_apply=False)
        self.assertEqual(first["status"], "disabled_sampled")
        self.assertTrue(first["high_water"])
        second = maintenance.run_schedule(policy, self.temp.name, identity.default_layout(), now=1599.0, snapshot=high, auto_apply=False)
        self.assertEqual(second["maintenance_due"], False)
        third = maintenance.run_schedule(policy, self.temp.name, identity.default_layout(), now=1600.0, snapshot=high, auto_apply=False)
        self.assertEqual(third["maintenance_due"], True)
        normal_tick = maintenance.run_schedule(policy, self.temp.name, identity.default_layout(), now=1601.0, snapshot=normal, auto_apply=False)
        self.assertFalse(normal_tick["high_water"])

    def test_schedule_lock_conflict_does_not_execute(self):
        policy = identity.load_policy(HERE / "policy.json")
        store = state.StateStore(self.temp.name, audit_retention_seconds=86400, audit_limit_bytes=1024)
        with store.lock():
            with self.assertRaises(state.LockBusy):
                maintenance.run_schedule(policy, self.temp.name, identity.default_layout(), now=1000.0, snapshot=DiskSnapshot("/tmp/cap", 1000, 100, 900, 1000, 100, 900), auto_apply=False)

    def test_audit_is_bounded_and_cursor_journal_are_independent(self):
        for index in range(50):
            self.store.audit({"event": "x", "index": index, "at": time.time()})
        self.assertLessEqual(self.store.audit_path.stat().st_size, 1024 * 1024)
        self.store.set_cursor("logs", "a")
        self.assertEqual(self.store.cursor("logs"), "a")
        self.store.begin_apply("plan", "application_logs")
        self.assertIsNotNone(self.store.incomplete_apply())
        self.store.finish_apply()
        self.assertIsNone(self.store.incomplete_apply())


if __name__ == "__main__":
    unittest.main()
