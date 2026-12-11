#!/usr/bin/env python3
"""Shared budget and Linux directory-cookie tests."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import budget
import identity


class BudgetTests(unittest.TestCase):
    def test_entries_and_bytes_share_one_mutable_budget(self):
        policy = identity.load_policy(HERE / "policy.json")
        run = budget.RunBudget.from_policy(policy, now=__import__("time").monotonic())
        run.consume_entry(1)
        run.consume_hash(10)
        run.consume_delete(5)
        self.assertEqual(run.entries, 1)
        self.assertEqual(run.hash_bytes, 10)
        self.assertEqual(run.delete_bytes, 5)
        run.max_bytes = 15
        with self.assertRaises(budget.BudgetExhausted):
            run.consume_delete(1)

    def test_linux_directory_cookie_pages_cover_every_entry_once(self):
        if not budget.pagination_available():
            self.skipTest("Linux getdents64 cookie unavailable on this host")
        with tempfile.TemporaryDirectory(prefix="cap-cookie-") as temporary:
            root = Path(temporary)
            for index in range(137):
                (root / f"entry-{index:03d}.log.1").write_text("x", encoding="utf-8")
            seen: list[str] = []
            cookie = 0
            identities = set()
            for _ in range(20):
                page = budget.read_directory_page(root, cookie, max_entries=17)
                seen.extend(page["names"])
                identities.add(tuple(page["identity"]))
                cookie = page["next_cookie"]
                if page["eof"]:
                    break
            self.assertEqual(len(seen), len(set(seen)))
            self.assertEqual(set(seen), {p.name for p in root.iterdir()})
            self.assertEqual(len(identities), 1)

    def test_two_processes_resume_cookie_pages(self):
        if not budget.pagination_available():
            self.skipTest("Linux getdents64 cookie unavailable on this host")
        import json
        import subprocess
        with tempfile.TemporaryDirectory(prefix="cap-cookie-restart-") as temporary:
            root = Path(temporary)
            for index in range(73):
                (root / f"entry-{index:03d}.log.1").write_text("x", encoding="utf-8")
            code = ("import json,sys;sys.path.insert(0,%r);import budget;"
                    "p=budget.read_directory_page(%r,int(sys.argv[1]),max_entries=13);"
                    "print(json.dumps(p))") % (str(HERE), str(root))
            seen = []
            cookie = 0
            for _ in range(20):
                completed = subprocess.run([sys.executable, "-B", "-c", code, str(cookie)], capture_output=True, text=True, timeout=10)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                page = json.loads(completed.stdout)
                seen.extend(page["names"])
                cookie = page["next_cookie"]
                if page["eof"]:
                    break
            self.assertEqual(len(seen), len(set(seen)))
            self.assertEqual(set(seen), {p.name for p in root.iterdir()})

    def test_no_cookie_platform_reports_blocked_reason(self):
        if budget.pagination_available():
            self.skipTest("Linux cookie is available")
        with tempfile.TemporaryDirectory(prefix="cap-cookie-") as temporary:
            with self.assertRaises(budget.BudgetExhausted) as caught:
                budget.read_directory_page(temporary, 0)
            self.assertIn("cookie", caught.exception.reason)


if __name__ == "__main__":
    unittest.main()
