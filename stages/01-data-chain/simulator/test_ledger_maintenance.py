#!/usr/bin/env python3
"""P1 simulator ledger cleanup/high-water tests using private temp SQLite."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import subprocess
from unittest.mock import patch
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ledger_maintenance
import simulator
from simulator import Ledger


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-ledger-")
        self.addCleanup(self.temp.cleanup)
        self.db_path = str(Path(self.temp.name) / "outbox.sqlite")
        self.ledger = Ledger(self.db_path)
        # Simulate a managed simulator that has stopped before external apply.
        with ledger_maintenance.LedgerLease(self.db_path, create=True):
            pass
        now_ms = int(time.time() * 1000)
        self.ledger.add("DEV-1", 0, now_ms - 9 * 86400 * 1000, "old-acked", False)
        self.ledger.add("DEV-1", 1, now_ms - 8 * 86400 * 1000, "old-pending", False)
        self.ledger.add("DEV-1", 2, now_ms - 3600 * 1000, "recent", False)
        self.ledger.acknowledge("DEV-1", 0)
        self.ledger.add("DEV-1", 8, now_ms - 8 * 86400 * 1000, "high", False)
        self.ledger.acknowledge("DEV-1", 8)

    def tearDown(self):
        self.ledger.db.close()

    def test_report_is_plan_only(self):
        before = Path(self.db_path).stat().st_size
        result = ledger_maintenance.report(self.db_path, days=7, batch=10)
        self.assertIn(result["status"], {"planned", "no_candidates"})
        self.assertGreaterEqual(result["candidate_count"], 1)
        self.assertEqual(Path(self.db_path).stat().st_size, before)

    def test_apply_requires_stopped_and_protects_outbox(self):
        with self.assertRaises(RuntimeError):
            ledger_maintenance.apply(self.db_path, stopped=False)
        result = ledger_maintenance.apply(self.db_path, days=7, batch=10, stopped=True)
        self.assertEqual(result["status"], "applied")
        connection = sqlite3.connect(self.db_path)
        try:
            rows = connection.execute("SELECT device_id,seq FROM generated ORDER BY seq").fetchall()
        finally:
            connection.close()
        self.assertNotIn(("DEV-1", 0), rows)
        self.assertNotIn(("DEV-1", 8), rows)
        self.assertIn(("DEV-1", 1), rows)  # outbox still references it
        self.assertIn(("DEV-1", 2), rows)
        self.assertGreaterEqual(self.ledger.next_seq("DEV-1"), 9)

    def test_offline_compact_keeps_source_and_checks_integrity(self):
        self.ledger.db.close()
        destination = str(Path(self.temp.name) / "copy.sqlite")
        result = ledger_maintenance.offline_compact(self.db_path, destination, stopped=True)
        self.assertEqual(result["integrity"], "ok")
        self.assertTrue(Path(self.db_path).exists())
        self.assertTrue(Path(destination).exists())
        with self.assertRaises(RuntimeError):
            ledger_maintenance.offline_compact(self.db_path, destination, stopped=True)

    def test_actual_running_lease_blocks_external_tools(self):
        with ledger_maintenance.LedgerLease(self.db_path):
            with self.assertRaises(RuntimeError):
                ledger_maintenance.apply(self.db_path, stopped=True)
            with self.assertRaises(RuntimeError):
                ledger_maintenance.offline_compact(self.db_path, str(Path(self.temp.name) / "live.sqlite"), stopped=True)
            script = "import sys;sys.path.insert(0,sys.argv[1]);from ledger_maintenance import LedgerLease;LedgerLease(sys.argv[2])"
            child = subprocess.run([sys.executable, "-B", "-c", script, str(HERE), self.db_path], capture_output=True, text=True)
            self.assertNotEqual(child.returncode, 0)

    def test_missing_index_blocks_without_mutation(self):
        self.ledger.db.execute("DROP INDEX generated_retention_idx")
        before = self.ledger.counts()
        with self.assertRaisesRegex(RuntimeError, "index missing"):
            self.ledger.maintain_generated()
        self.assertEqual(self.ledger.counts(), before)
        self.assertEqual(ledger_maintenance.prepare_index(self.db_path, stopped=True)["status"], "index_ready")
        self.assertGreater(self.ledger.maintain_generated()["deleted"], 0)

    def test_pending_page_does_not_starve_acknowledged_records(self):
        now = int(time.time() * 1000)
        for seq in range(20, 45):
            self.ledger.add("DEV-2", seq, now - 9 * 86400 * 1000, json.dumps({"run_id": "retention-run"}), False)
        self.ledger.acknowledge("DEV-2", 44)
        for _ in range(15):
            self.ledger.maintain_generated(batch=3)
        self.assertIsNone(self.ledger.db.execute("SELECT 1 FROM generated WHERE device_id='DEV-2' AND seq=44").fetchone())
        self.assertIsNotNone(self.ledger.db.execute("SELECT 1 FROM outbox WHERE device_id='DEV-2' AND seq=20").fetchone())
        self.assertGreaterEqual(self.ledger.next_seq("DEV-2"), 45)
        self.assertIsNotNone(self.ledger.db.execute("SELECT 1 FROM ledger_retention_audit WHERE run_id='retention-run'").fetchone())

    def test_row_budget_validation_and_missing_database(self):
        for batch in (True, 0, 501):
            with self.assertRaises(RuntimeError):
                self.ledger.maintain_generated(batch=batch)
        missing = str(Path(self.temp.name) / "missing.sqlite")
        with self.assertRaises(RuntimeError):
            ledger_maintenance.report(missing)
        self.assertFalse(Path(missing).exists())

    def test_entirely_pruned_ledger_keeps_sequence_after_restart(self):
        self.ledger.acknowledge("DEV-1", 1)
        self.ledger.acknowledge("DEV-1", 2)
        self.ledger.db.execute("UPDATE generated SET ts_ms=1")
        self.ledger.maintain_generated()
        self.assertEqual(self.ledger.counts(), (0, 0))
        self.ledger.db.close()
        self.ledger = Ledger(self.db_path)
        self.assertEqual(self.ledger.next_seq("DEV-1"), 9)

    def test_main_loop_wires_retention_and_defaults_to_disabled(self):
        class LocalPublisher:
            published = 0
            def __init__(inner, device, ledger, *_):
                inner.device, inner.ledger = device, ledger
            def publish(inner, seq, payload):
                inner.ledger.acknowledge(inner.device, seq)
                LocalPublisher.published += 1
                if LocalPublisher.published >= len(simulator.DEVICES):
                    simulator.STOP.set()
            def close(inner):
                pass
        argv = ["simulator", "--continuous", "--interval-seconds", "0.001", "--outbox", self.db_path,
                "--fault-labels", str(Path(self.temp.name) / "unused.csv")]
        for enabled in (False, True):
            simulator.STOP.clear()
            LocalPublisher.published = 0
            try:
                with patch.object(sys, "argv", argv + (["--generated-retention-enabled"] if enabled else [])), patch.object(simulator, "Publisher", LocalPublisher), patch.object(simulator.signal, "signal"), patch.object(simulator, "log"):
                    self.assertEqual(simulator.main(), 130)
                old = self.ledger.db.execute("SELECT 1 FROM generated WHERE device_id='DEV-1' AND seq=0").fetchone()
                self.assertEqual(old is None, enabled)
                self.assertIsNotNone(self.ledger.db.execute("SELECT 1 FROM outbox WHERE device_id='DEV-1' AND seq=1").fetchone())
            finally:
                simulator.STOP.clear()


if __name__ == "__main__":
    unittest.main()
