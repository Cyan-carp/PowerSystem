#!/usr/bin/env python3
"""Incremental audit rotation must not read the whole file per append."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import state


class AuditRotationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-audit-")
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name) / "state"
        self.store = state.StateStore(str(self.dir), audit_retention_seconds=365 * 86400,
                                      audit_limit_bytes=8 * 1024)

    def test_rotation_keeps_total_bounded_and_counts_drops(self):
        started = time.time()
        for index in range(400):
            self.store.audit({"event": "x", "index": index, "padding": "p" * 40})
        elapsed = time.time() - started
        files = list(self.dir.glob("audit*.ndjson"))
        total = sum(path.stat().st_size for path in files)
        self.assertLessEqual(total, 8 * 1024 + 4096)
        self.assertLess(files[0].stat().st_size if files else 0, 8 * 1024)
        self.assertLess(elapsed, 20)
        dropped = json.loads((self.dir / "audit-dropped.json").read_text(encoding="utf-8"))
        self.assertGreater(dropped["dropped_total"], 0)
        self.assertTrue(dropped.get("dropped_ranges"))
        self.assertTrue(any("audit_rollover" in path.read_text(encoding="utf-8")
                            for path in files if path.stat().st_size < 1024 * 1024))

    def test_small_limit_keeps_rollover_marker(self):
        store = state.StateStore(str(self.dir / "small"), audit_retention_seconds=86400,
                                 audit_limit_bytes=300)
        for index in range(50):
            store.audit({"event": "x", "index": index, "padding": "p" * 20})
        text = store.audit_path.read_text(encoding="utf-8")
        self.assertIn("audit_rollover", text)
        self.assertLessEqual(sum(p.stat().st_size for p in (self.dir / "small").glob("audit*.ndjson")), 4096)



    def test_real_100mib_long_run_and_restart(self):
        root = Path(self.temp.name) / "hundred"
        store = state.StateStore(str(root), audit_retention_seconds=365 * 86400,
                                 audit_limit_bytes=100 * 1024 * 1024)
        payload = "p" * (1024 * 1024)
        for index in range(105):
            store.audit({"event": "bulk", "index": index, "padding": payload})
        files = list(root.glob("audit*.ndjson"))
        total = sum(path.stat().st_size for path in files)
        self.assertLessEqual(total, 100 * 1024 * 1024 + 256 * 1024)
        dropped = json.loads((root / "audit-dropped.json").read_text(encoding="utf-8"))
        self.assertGreater(dropped["dropped_total"], 0)
        self.assertTrue(dropped.get("dropped_ranges"))
        restarted = state.StateStore(str(root), audit_retention_seconds=365 * 86400,
                                     audit_limit_bytes=100 * 1024 * 1024)
        restarted.audit({"event": "after_restart", "padding": "x" * 1024})
        total2 = sum(path.stat().st_size for path in root.glob("audit*.ndjson"))
        self.assertLessEqual(total2, 100 * 1024 * 1024 + 256 * 1024)
        self.assertTrue((root / "audit-dropped.json").exists())
if __name__ == "__main__":
    unittest.main()
