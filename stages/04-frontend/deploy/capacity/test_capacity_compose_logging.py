#!/usr/bin/env python3
"""Compose rotation source audit tests."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import compose_logging


class ComposeLoggingTests(unittest.TestCase):
    def test_all_project_compose_services_are_bounded(self):
        result = compose_logging.audit_compose_logging(HERE.parents[3])
        self.assertEqual(result["status"], "ok", result)
        self.assertGreater(result["services_scanned"], 30)
        self.assertEqual(result["missing"], [])

    def test_missing_logging_is_reported(self):
        with tempfile.TemporaryDirectory(prefix="cap-compose-") as temp:
            root = Path(temp)
            compose = root / "stages" / "demo" / "compose.yaml"
            compose.parent.mkdir(parents=True)
            compose.write_text("services:\n  api:\n    image: demo\n", encoding="utf-8")
            result = compose_logging.audit_compose_logging(root)
        self.assertEqual(result["status"], "mismatch")
        self.assertEqual(result["missing"], [{"file": str(compose), "service": "api"}])

    def test_cli_exit_code(self):
        completed = subprocess.run([sys.executable, "-B", str(HERE / "compose_logging.py"),
                                    "--repo-root", str(HERE.parents[3])],
                                   capture_output=True, text=True, timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout[-1000:])
        self.assertEqual(json.loads(completed.stdout)["status"], "ok")


if __name__ == "__main__":
    unittest.main()
