"""PG process-boundary and confirmation tests; never use an existing database."""

import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from budget import RunBudget
from evidence import EvidenceError
import pg_retention as pg


PLAN = "a" * 64


def result(status="planned", **changes):
    value = {"schema_version": 1, "resource_id": "pg_inbox", "status": status,
             "plan_id": PLAN, "counts": {"source_rows": 500}, "budget": {"batch_rows": 500},
             "reclaim": {"os_bytes_released": 0, "physical_rewrite": "not_performed",
                         "internal_reuse": "eligible_after_mvcc_cleanup"}, "blocked_reasons": []}
    value.update(changes)
    return {"returncode": 0, "stdout": json.dumps(value), "stderr": ""}


class PGBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.binary = self.root / "retention-command"
        self.binary.write_bytes(b"pinned-test-command")
        self.binary.chmod(0o700)
        self.state = self.root / "private-state"
        self.state.mkdir(mode=0o700)
        self.config = {"enabled": True, "binary": str(self.binary),
                       "binary_sha256": hashlib.sha256(self.binary.read_bytes()).hexdigest(),
                       "state_dir": str(self.state), "dsn_env": "CAPACITY_BRIDGE_TEST_DSN",
                       "success_days": 30, "quarantined_days": 90}
        self.environ = patch.dict(os.environ, {"CAPACITY_BRIDGE_TEST_DSN": "postgres://user:SECRET@invalid/db"})
        self.environ.start()

    def tearDown(self):
        self.environ.stop()
        self.temp.cleanup()

    def test_disabled_and_missing_dsn_never_launch(self):
        with patch.object(pg, "run_bounded") as launch:
            self.assertEqual(pg.invoke_pg({}, mode="report")["status"], "disabled")
            with patch.dict(os.environ, {"CAPACITY_BRIDGE_TEST_DSN": ""}):
                self.assertEqual(pg.invoke_pg(self.config, mode="plan")["status"], "disabled")
            launch.assert_not_called()

    def test_command_uses_only_current_config_and_confirmed_pg_id(self):
        with patch.object(pg, "run_bounded", return_value=result("applied", audit_id="42/2026-01-02/3")) as launch:
            value = pg.invoke_pg(self.config, mode="apply", confirm_plan=PLAN)
        self.assertEqual(value["status"], "applied")
        argv = launch.call_args.args[0]
        self.assertEqual(argv[0], str(self.binary))
        self.assertEqual(argv[-2:], ["--confirm-plan", PLAN])
        self.assertIn("CAPACITY_BRIDGE_TEST_DSN", argv)
        self.assertNotIn("SECRET", json.dumps(argv) + json.dumps(value))
        self.assertEqual(launch.call_args.kwargs["max_output"], 65536)
        self.assertEqual(value["config_sha256"], pg.config_fingerprint(self.config))

    def test_invalid_confirmation_never_launches(self):
        for confirmed in (None, "other", "A" * 64, [PLAN]):
            with self.subTest(confirmed=confirmed), patch.object(pg, "run_bounded") as launch:
                self.assertEqual(pg.invoke_pg(self.config, mode="apply", confirm_plan=confirmed)["status"], "blocked")
                launch.assert_not_called()

    def test_config_cannot_expand_command_or_reduce_retention(self):
        for change in ({"args": ["--unsafe"]}, {"binary": "relative"}, {"dsn_env": "BAD=SECRET"},
                       {"success_days": 29}, {"quarantined_days": 89}, {"success_days": True},
                       {"enabled": 1}, {"binary_sha256": "0" * 63}):
            with self.subTest(change=change), patch.object(pg, "run_bounded") as launch:
                self.assertEqual(pg.invoke_pg({**self.config, **change}, mode="plan")["status"], "blocked")
                launch.assert_not_called()

    def test_binary_replaced_after_plan_rejected(self):
        fingerprint = pg.config_fingerprint(self.config)
        self.binary.write_bytes(b"replacement-command")
        with patch.object(pg, "run_bounded") as launch:
            value = pg.invoke_pg(self.config, mode="apply", confirm_plan=PLAN)
            self.assertEqual(value["status"], "blocked")
            self.assertEqual(value["config_sha256"], fingerprint)
            launch.assert_not_called()

    def test_missing_or_shared_state_never_launches(self):
        for state in (self.root / "missing-state", self.root):
            with self.subTest(state=state), patch.object(pg, "run_bounded") as launch:
                self.assertEqual(pg.invoke_pg({**self.config, "state_dir": str(state)}, mode="plan")["status"], "blocked")
                launch.assert_not_called()

    @unittest.skipIf(os.name == "nt", "Windows symlink creation may require privileges")
    def test_symlinked_parent_and_nonprivate_state_rejected(self):
        alias = self.root / "alias"
        alias.symlink_to(self.state, target_is_directory=True)
        with patch.object(pg, "run_bounded") as launch:
            self.assertEqual(pg.invoke_pg({**self.config, "state_dir": str(alias)}, mode="plan")["status"], "blocked")
            self.state.chmod(0o755)
            self.assertEqual(pg.invoke_pg(self.config, mode="plan")["status"], "blocked")
            launch.assert_not_called()

    def test_expired_budget_never_launches(self):
        with patch.object(pg, "run_bounded") as launch:
            budget = RunBudget(time.monotonic() - 1, 500, 100000)
            value = pg.invoke_pg(self.config, mode="plan", budget=budget)
            self.assertEqual(value["blocked_reasons"], ["pg_round_budget_exhausted"])
            launch.assert_not_called()

    def test_protocol_does_not_promote_budget_exhausted_to_applied(self):
        with patch.object(pg, "run_bounded", return_value=result("budget_exhausted", counts={"deleted_rows": 500})):
            value = pg.invoke_pg(self.config, mode="apply", confirm_plan=PLAN)
        self.assertEqual(value["status"], "budget_exhausted")
        self.assertEqual(value["counts"]["deleted_rows"], 500)
        self.assertEqual(value["reclaim"]["os_bytes_released"], 0)

    def test_foreign_identity_malformed_counts_and_unexpected_data_rejected(self):
        for change in ({"resource_id": "other"}, {"schema_version": True}, {"plan_id": "b" * 64},
                       {"counts": {"deleted_rows": -1}}, {"counts": {"deleted_rows": True}},
                       {"payload": "SECRET"}, {"blocked_reasons": ["SECRET"]},
                       {"reclaim": {"os_bytes_released": 1024}}, {"audit_id": "../../SECRET"}):
            with self.subTest(change=change), patch.object(pg, "run_bounded", return_value=result("applied", **change)):
                value = pg.invoke_pg(self.config, mode="apply", confirm_plan=PLAN)
                self.assertEqual(value["status"], "blocked")
                self.assertNotIn("SECRET", json.dumps(value))

    def test_report_rejects_execution_status(self):
        with patch.object(pg, "run_bounded", return_value=result("applied")):
            self.assertEqual(pg.invoke_pg(self.config, mode="report")["status"], "blocked")

    def test_nonzero_success_duplicate_keys_and_extra_json_rejected(self):
        bad = result()
        bad["returncode"] = 2
        duplicate = result()
        duplicate["stdout"] = duplicate["stdout"].replace('"schema_version": 1', '"schema_version": 1, "schema_version": 1')
        extra = result()
        extra["stdout"] += '\n{"password":"SECRET"}'
        for response in (bad, duplicate, extra):
            with self.subTest(response=response), patch.object(pg, "run_bounded", return_value=response):
                self.assertEqual(pg.invoke_pg(self.config, mode="plan")["status"], "blocked")

    def test_fixed_go_error_is_preserved_stderr_is_discarded(self):
        response = result("blocked", blocked_reasons=["retention_paused_health_or_space"])
        response.update(returncode=2, stderr="postgres://password=SECRET")
        with patch.object(pg, "run_bounded", return_value=response):
            value = pg.invoke_pg(self.config, mode="plan")
        self.assertEqual(value["blocked_reasons"], ["retention_paused_health_or_space"])
        self.assertNotIn("SECRET", json.dumps(value))

    def test_timeout_and_output_overflow_never_expose_child_error(self):
        for error in (EvidenceError("SECRET timeout"), EvidenceError("SECRET output too large"), OSError("SECRET")):
            with self.subTest(error=error), patch.object(pg, "run_bounded", side_effect=error):
                value = pg.invoke_pg(self.config, mode="apply", confirm_plan=PLAN)
                self.assertEqual(value["status"], "blocked")
                self.assertNotIn("SECRET", json.dumps(value))

    def test_config_fingerprint_changes_for_every_execution_setting(self):
        original = pg.config_fingerprint(self.config)
        for key, value in (("binary", str(self.root / "other")), ("binary_sha256", "b" * 64),
                           ("state_dir", str(self.root / "other-state")), ("success_days", 31),
                           ("quarantined_days", 91), ("dsn_env", "OTHER_DSN"), ("enabled", False)):
            with self.subTest(key=key):
                self.assertNotEqual(original, pg.config_fingerprint({**self.config, key: value}))

    @unittest.skipUnless(os.environ.get("CAPACITY_PG_TEST_BINARY"), "set only to an isolated locally built Go command")
    def test_real_go_process_protocol_without_database_connection(self):
        binary = Path(os.environ["CAPACITY_PG_TEST_BINARY"]).resolve()
        config = {**self.config, "binary": str(binary), "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest()}
        # pgx rejects this URL before Dial: no existing or new database is used.
        with patch.dict(os.environ, {"CAPACITY_BRIDGE_TEST_DSN": "postgres://%zz"}):
            for mode in ("report", "plan", "apply"):
                with self.subTest(mode=mode):
                    value = pg.invoke_pg(config, mode=mode, confirm_plan=PLAN if mode == "apply" else None)
                    self.assertEqual(value["status"], "blocked")
                    expected = "confirmed_plan_unavailable" if mode == "apply" else "database_configuration_invalid"
                    self.assertEqual(value["blocked_reasons"], [expected])
                    self.assertFalse((self.state / "retention.lock").exists())


if __name__ == "__main__":
    unittest.main()
