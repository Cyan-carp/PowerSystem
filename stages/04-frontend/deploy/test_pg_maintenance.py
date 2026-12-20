"""Unit checks for host multixact monitoring and freeze worker guardrails."""

import importlib.util
import io
import pathlib
import sys
import unittest
from unittest import mock

DEPLOY = pathlib.Path(__file__).parent
if str(DEPLOY) not in sys.path:
    sys.path.insert(0, str(DEPLOY))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, DEPLOY / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


common = load("pg_maintenance_common", "pg_maintenance_common.py")
worker = load("pg_freeze_worker", "pg-freeze-worker.py")


class CommonTest(unittest.TestCase):
    def test_collect_monitoring_selects_oldest_and_reports_lag(self):
        fake = {
            "checkpoint_time": 1, "oldest_multi_xid": 585035664, "next_multixact_id": 693437252,
            "databases": [
                {"datname": "template0", "datminmxid": 657180252, "datallowconn": False},
                {"datname": "powersystem", "datminmxid": 585035664, "datallowconn": True},
            ],
            "inbox_relminmxid": 585035664,
        }
        with mock.patch.object(common, "run_psql_json", return_value=fake), \
             mock.patch.object(common, "pg_multixact_bytes", return_value=4404019200):
            snapshot = common.collect_monitoring("pg", observed_at="2026-12-20T08:00:00Z")
        self.assertEqual(snapshot["errors"], [])
        self.assertEqual(snapshot["oldest_database"], "powersystem")
        self.assertEqual(snapshot["oldest_datminmxid"], 585035664)
        self.assertEqual(snapshot["lag"], 693437252 - 585035664)
        self.assertEqual(snapshot["pg_multixact_bytes"], 4404019200)
        self.assertEqual(snapshot["telemetry_inbox_relminmxid"], 585035664)

    def test_collect_monitoring_failure_does_not_invent_values(self):
        with mock.patch.object(common, "run_psql_json", side_effect=RuntimeError("psql_timeout")), \
             mock.patch.object(common, "pg_multixact_bytes", return_value=10):
            snapshot = common.collect_monitoring("pg", observed_at="2026-12-20T08:00:00Z")
        self.assertTrue(snapshot["errors"])
        self.assertIsNone(snapshot["pg_multixact_bytes"])
        self.assertIsNone(snapshot["lag"])


class WorkerTest(unittest.TestCase):
    def test_database_order_function_and_template_restore(self):
        self.assertEqual(worker.database_order(["powersystem", "ma_ops", "template0", "postgres"]),
                         ["template0", "ma_ops", "postgres", "powersystem"])
        self.assertEqual(worker.sql_literal("a'b"), "'a''b'")

    def test_execute_freeze_updates_all_databases_and_restores_template0(self):
        state = {"template0": False}
        calls = []

        def fake_psql(container, database, sql, timeout=30):
            calls.append((database, sql))
            if "datallowconn" in sql:
                return "t" if state["template0"] else "f"
            if "ALLOW_CONNECTIONS true" in sql:
                state["template0"] = True
                return "ALTER DATABASE"
            if "ALLOW_CONNECTIONS false" in sql:
                state["template0"] = False
                return "ALTER DATABASE"
            if sql.startswith("VACUUM"):
                return "finished vacuuming\n"
            if sql.startswith("CHECKPOINT"):
                return "CHECKPOINT"
            return ""

        before = {"errors": [], "pg_multixact_bytes": 100, "oldest_multi_xid": 1, "next_multixact_id": 10,
                  "lag": 9, "oldest_database": "template0", "oldest_datminmxid": 1,
                  "telemetry_inbox_relminmxid": 1}
        after = dict(before, pg_multixact_bytes=20, lag=2)
        log = io.StringIO()
        with mock.patch.object(worker, "run_psql", side_effect=fake_psql), \
             mock.patch.object(worker, "collect_monitoring", side_effect=[before, after]), \
             mock.patch.object(worker, "check_guards", return_value=None), \
             mock.patch.object(worker, "list_databases", return_value=["powersystem", "postgres", "template0"]):
            result, errors = worker.execute_freeze("pg", log)
        self.assertEqual(errors, [])
        self.assertEqual([item["datname"] for item in result["databases"]], ["template0", "postgres", "powersystem"])
        self.assertTrue(all(item["status"] == "ok" for item in result["databases"]))
        self.assertEqual(result["checkpoint"], "ok")
        self.assertTrue(result["template0_restored"])
        self.assertFalse(state["template0"])
        self.assertEqual(result["after"]["pg_multixact_bytes"], 20)
        self.assertIn("template0 ALLOW_CONNECTIONS false verified", log.getvalue())

    def test_execute_freeze_continues_after_failure_and_restores(self):
        state = {"template0": False}

        def fake_psql(container, database, sql, timeout=30):
            if "datallowconn" in sql:
                return "t" if state["template0"] else "f"
            if "ALLOW_CONNECTIONS true" in sql:
                state["template0"] = True
                return "ALTER DATABASE"
            if "ALLOW_CONNECTIONS false" in sql:
                state["template0"] = False
                return "ALTER DATABASE"
            if database == "ma_ops" and sql.startswith("VACUUM"):
                raise RuntimeError("psql_failed:rc=1:boom")
            return "INFO"

        snapshot = {"errors": [], "pg_multixact_bytes": 1, "oldest_multi_xid": 1, "next_multixact_id": 2,
                    "lag": 1, "oldest_database": "template0", "oldest_datminmxid": 1,
                    "telemetry_inbox_relminmxid": 1}
        with mock.patch.object(worker, "run_psql", side_effect=fake_psql), \
             mock.patch.object(worker, "collect_monitoring", return_value=snapshot), \
             mock.patch.object(worker, "check_guards", return_value=None), \
             mock.patch.object(worker, "list_databases", return_value=["powersystem", "ma_ops", "template0"]):
            result, errors = worker.execute_freeze("pg", io.StringIO())
        self.assertTrue(any(item.startswith("ma_ops:") for item in errors))
        statuses = {item["datname"]: item["status"] for item in result["databases"]}
        self.assertEqual(statuses, {"template0": "ok", "ma_ops": "failed", "powersystem": "ok"})
        self.assertTrue(result["template0_restored"])
        self.assertFalse(state["template0"])

    def test_finish_job_rejects_unknown_status(self):
        with self.assertRaises(ValueError):
            worker.finish_job("pg", 1, "cancelled", {}, None)

    def test_expire_missed_parses_returning_ids(self):
        with mock.patch.object(worker, "run_psql", return_value="4\n7\n"):
            self.assertEqual(worker.expire_missed("pg"), [4, 7])

    def test_parse_claim_output_ignores_psql_command_tag(self):
        self.assertIsNone(worker.parse_claim_output("UPDATE 0\n"))
        parsed = worker.parse_claim_output('{"id": 2, "scheduled_at": "2026-12-20T09:54:34+00:00"}\nUPDATE 1\n')
        self.assertEqual(parsed["id"], 2)


if __name__ == "__main__":
    unittest.main()
