#!/usr/bin/env python3
"""P1 file-log selection/apply tests with injected closed-file proof."""

from __future__ import annotations

import json
import os
import platform
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import identity
import logs
import report


def policy_for(root: Path, logs_root: Path, state_dir: Path) -> identity.Policy:
    data = json.loads((HERE / "policy.json").read_text(encoding="utf-8"))
    data["identity"]["capacity_root"] = str(root / "capacity")
    data["state"]["state_dir"] = str(state_dir)
    roots = {
        "application_logs": logs_root,
        "runtime_releases": root / "releases",
        "backup_sets": root / "backups",
        "simulator_generated": root / "simulator",
        "pg_inbox": root / "pg",
        "container_logs": root / "containers",
        "build_cache": root / "docker",
    }
    for item in data["resources"]:
        item["root"] = str(roots[item["resource_id"]])
    for name in roots.values():
        name.mkdir(exist_ok=True)
    (root / "capacity").mkdir(exist_ok=True)
    path = root / "policy.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return identity.load_policy(path)


class LogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-logs-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.logs = self.root / "logs"
        self.logs.mkdir()
        self.policy = policy_for(self.root, self.logs, self.root / "state")
        self.spec = next(item for item in self.policy.resources if item.kind == "file_logs")
        self.layout = identity.ProjectLayout(
            root=str(self.root / "project"),
            production_stack=str(self.root / "project" / "runtime" / "production-stack"),
            releases=str(self.root / "releases"),
            log_root=str(self.logs),
            backup_root=str(self.root / "backups"),
            simulator_root=str(self.root / "simulator"),
            verified_resources=frozenset({"application_logs"}),
        )
        self.old = self.logs / "old.log.1"
        self.old.write_bytes(b"old" * 10)
        os.utime(self.old, (time.time() - 8 * 86400, time.time() - 8 * 86400))
        self.new = self.logs / "new.log.1"
        self.new.write_bytes(b"new" * 10)
        os.utime(self.new, (time.time() - 3600, time.time() - 3600))
        self.active = self.logs / "active.log"
        self.active.write_bytes(b"active")
        os.utime(self.active, (time.time() - 8 * 86400, time.time() - 8 * 86400))

    def test_plan_and_apply_closed_old_log_only(self):
        plan = logs.plan_logs(self.policy, self.spec, self.layout, open_checker=lambda p: False)
        self.assertEqual(plan["status"], "planned")
        self.assertEqual([item["path"] for item in plan["eligible"]], [str(self.old)])
        applied = logs.apply_logs(plan, open_checker=lambda p: False)
        self.assertEqual(applied["status"], "applied")
        self.assertFalse(self.old.exists())
        self.assertTrue(self.new.exists())

    def test_naked_dot_log_is_protected_even_when_closed(self):
        plan = logs.plan_logs(self.policy, self.spec, self.layout, open_checker=lambda p: False)
        self.assertGreaterEqual(plan["protected"].get("active_base_log", 0), 1)
        self.assertNotIn(str(self.active), [item["path"] for item in plan["eligible"]])
        applied = logs.apply_logs(plan, open_checker=lambda p: False)
        self.assertTrue(self.active.exists())

    def test_open_file_is_never_unlinked(self):
        plan = logs.plan_logs(self.policy, self.spec, self.layout, open_checker=lambda p: True)
        self.assertEqual(plan["eligible"], [])
        self.assertIn("open", plan["protected"])
        applied = logs.apply_logs(plan, open_checker=lambda p: True)
        self.assertEqual(applied["deleted"], [])
        self.assertTrue(self.old.exists())

    def test_plan_binding_drops_dynamic_age(self):
        self.assertEqual(report._stable_binding({"age_seconds": 10, "path": "a"}), {"path": "a"})

    def test_page_budget_returns_lower_bound_without_delete(self):
        plan = logs.plan_logs(self.policy, self.spec, self.layout, open_checker=lambda p: False, max_rows=1)
        self.assertFalse(plan["scan_complete"])
        self.assertEqual(plan["total_status"], "lower_bound")
        self.assertEqual(plan["eligible"], [])
        if plan.get("pagination") == "pending":
            self.assertIsNotNone(plan.get("cursor_next"))
        else:
            self.assertIsNotNone(plan.get("budget_exhausted"))

    def test_over_budget_allows_only_closed_files_over_24_hours(self):
        data = json.loads((self.root / "policy.json").read_text(encoding="utf-8"))
        data["retention"]["file_logs"]["limit_bytes"] = 10
        (self.root / "policy.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        policy = identity.load_policy(self.root / "policy.json")
        spec = next(item for item in policy.resources if item.kind == "file_logs")
        plan = logs.plan_logs(policy, spec, self.layout, open_checker=lambda p: False)
        self.assertEqual(plan["limit_status"], "over_limit")
        self.assertEqual([item["path"] for item in plan["eligible"]], [str(self.old)])

    def test_toctou_identity_change_is_rejected(self):
        plan = logs.plan_logs(self.policy, self.spec, self.layout, open_checker=lambda p: False)
        self.old.write_bytes(b"changed-content")
        applied = logs.apply_logs(plan, open_checker=lambda p: False)
        self.assertEqual(applied["status"], "partial")
        self.assertTrue(self.old.exists())

    def test_unverified_ownership_never_scans_or_deletes(self):
        layout = identity.ProjectLayout(**{**self.layout.__dict__, "verified_resources": frozenset()})
        plan = logs.plan_logs(self.policy, self.spec, layout, open_checker=lambda p: False)
        self.assertEqual(plan["status"], "blocked")
        self.assertEqual(plan["project_ownership"], "unverified")
        self.assertEqual(plan["eligible"], [])

    def test_linux_proc_open_file_is_detected(self):
        if platform.system() != "Linux":
            self.skipTest("Linux /proc open-file semantics unavailable on this host")
        handle = self.old.open("rb")
        try:
            checker = logs.default_open_checker()
            result = checker(str(self.old))
            # /proc may be partially unreadable for other processes; that must
            # be unknown, never a false "closed" proof.
            self.assertIn(result, (True, None))
            if result is None:
                self.skipTest("/proc permissions make closed-file proof incomplete (unknown returned)")
            self.assertIs(result, True)
        finally:
            handle.close()
        checker = logs.default_open_checker()
        self.assertIn(checker(str(self.old)), (False, None))

    def test_non_linux_open_proof_is_blocked(self):
        plan = logs.plan_logs(self.policy, self.spec, self.layout, open_checker=lambda p: None)
        self.assertEqual(plan["eligible"], [])
        self.assertIn("unknown", plan["protected"])

    def test_all_13_compose_files_cover_logging(self):
        repo = HERE.parents[3]
        files = [
            "stages/01-data-chain/compose.yaml", "stages/02-backend/compose.yaml",
            "stages/03-ai-prediction/compose.yaml", "stages/04-frontend/deploy/compose.yaml",
            "stages/04-frontend/deploy/fleet.compose.yaml", "stages/04-frontend/deploy/interpretation-official.compose.yaml",
            "stages/04-frontend/deploy/restore-compose.yaml", "stages/07-agent/compose.yaml",
            "stages/07-agent/deploy/agent.compose.yaml", "stages/07-agent/deploy/search.compose.yaml",
            "stages/08-agent-rag/compose.yaml", "stages/08-agent-rag/deploy/production.compose.yaml",
            "stages/09-ops-agent/deploy/production.compose.yaml",
        ]
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML unavailable for static compose validation")
        for relative in files:
            data = yaml.safe_load((repo / relative).read_text(encoding="utf-8"))
            services = data.get("services", {})
            self.assertTrue(services, relative)
            for name, service in services.items():
                logging = service.get("logging") if isinstance(service, dict) else None
                self.assertIsInstance(logging, dict, f"{relative}:{name}")
                self.assertEqual(logging.get("driver"), "json-file", f"{relative}:{name}")
                self.assertEqual(logging.get("options", {}).get("max-size"), "20m", f"{relative}:{name}")
                self.assertEqual(logging.get("options", {}).get("max-file"), "5", f"{relative}:{name}")

    def test_backup_script_has_no_second_direct_delete_path(self):
        repo = HERE.parents[3]
        text = (repo / "stages/04-frontend/deploy/backup.sh").read_text(encoding="utf-8")
        self.assertNotIn("-mmin +10080 -delete", text)
        self.assertIn("backups.py", text)


if __name__ == "__main__":
    unittest.main()
