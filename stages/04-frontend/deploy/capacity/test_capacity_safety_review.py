"""Independent acceptance regressions for release identity and journal bindings."""
import copy
import os
import tempfile
import time
import unittest
from pathlib import Path

from budget import BudgetExhausted, RunBudget
from plan_guard import PlanError, _manifest_resource, validate_progress
from releases import _candidate_identity, _candidate_identity_matches


class SafetyReviewTests(unittest.TestCase):
    def test_replaced_directory_with_original_files_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            candidate = Path(root) / "candidate"
            candidate.mkdir()
            (candidate / "manifest.json").write_text("{}")
            approved = _candidate_identity(candidate)
            old = Path(root) / "old"
            candidate.rename(old)
            candidate.mkdir()
            (old / "manifest.json").rename(candidate / "manifest.json")
            current = _candidate_identity(candidate)
            self.assertEqual(current["identity"], approved["identity"])
            item = {"candidate_identity": approved["identity"],
                    "candidate_entries": approved["entries"],
                    "candidate_dir_identity": approved["dir_identity"]}
            self.assertEqual(_candidate_identity_matches(item, candidate),
                             (False, "candidate_directory_replaced"))

    def test_tree_scan_consumes_shared_entry_and_time_budget(self):
        with tempfile.TemporaryDirectory() as root:
            for index in range(8):
                (Path(root) / str(index)).touch()
            run = RunBudget(time.monotonic() + 30, 2, 1024)
            with self.assertRaises(BudgetExhausted):
                _candidate_identity(Path(root), run)
            self.assertEqual(run.entries, 2)
            expired = RunBudget(time.monotonic() - 1, 100, 1024)
            with self.assertRaises(BudgetExhausted):
                _candidate_identity(Path(root), expired)

    def test_journal_binds_all_executor_fields(self):
        base = _manifest_resource({"resource_id": "r", "kind": "release_assets",
                                   "root": os.path.abspath("fixture"), "eligible": []})
        mutable = {"eligible", "counts", "pg_budget", "reclaim", "audit_id", "root"}
        for key in set(base) - mutable - {"resource_id", "kind"}:
            with self.subTest(key=key):
                changed = copy.deepcopy(base)
                changed[key] = "changed"
                with self.assertRaises(PlanError):
                    validate_progress({"resources": [changed]}, {"resources": [base]})
        progressed = {**base, "counts": {"deleted": 1}, "pg_budget": {},
                      "reclaim": {}, "audit_id": "next"}
        validate_progress({"resources": [progressed]}, {"resources": [base]})
        with self.assertRaisesRegex(PlanError, "journal_resource_duplicate"):
            validate_progress({"resources": [base, base]}, {"resources": [base]})


if __name__ == "__main__":
    unittest.main()
