#!/usr/bin/env python3
"""Directed diagnostics for capacity report failures, without production."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import budget
import simulator_ledger


class FakeBudget:
    def __init__(self, exhausted=True):
        self.exhausted = exhausted

    def consume_entry(self, count=1):
        if self.exhausted:
            raise budget.BudgetExhausted("entry_budget")

    def check_time(self):
        return None


class SimulatorDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-diag-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "simulator.sqlite").write_bytes(b"")
        self.policy = SimpleNamespace(raw={
            "retention": {"generated": {"duration_seconds": 604800}},
            "budgets": {"page_size_count": 500},
            "simulator": {"ledger_filename": "simulator.sqlite"},
        })
        self.layout = SimpleNamespace(
            simulator_root=str(self.root),
            ownership=lambda *args: {"status": "verified", "reason": "fixed_layout"},
        )
        self.spec = SimpleNamespace(resource_id="simulator_generated",
                                   kind="simulator_ledger", root=str(self.root))

    def _plan(self, fake_budget):
        return simulator_ledger.plan_simulator_ledger(
            self.policy, self.spec, self.layout, budget=fake_budget)

    def test_budget_exhaustion_is_not_reported_as_ledger_failure(self):
        result = self._plan(FakeBudget(exhausted=True))
        self.assertEqual(result["reason"], "simulator_ledger_budget_exhausted")
        self.assertEqual(result["error_type"], "BudgetExhausted")
        self.assertTrue(result["budget_exhausted"])
        self.assertIn("entry_budget", result["detail"])

    def test_real_ledger_failure_keeps_diagnostic_detail(self):
        with patch.object(simulator_ledger, "_ledger_module",
                          side_effect=RuntimeError("tool_missing")):
            result = self._plan(FakeBudget(exhausted=False))
        self.assertEqual(result["reason"], "simulator_ledger_report_failed")
        self.assertEqual(result["error_type"], "RuntimeError")
        self.assertFalse(result["budget_exhausted"])
        self.assertIn("tool_missing", result["detail"])


if __name__ == "__main__":
    unittest.main()
