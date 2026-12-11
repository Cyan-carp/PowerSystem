#!/usr/bin/env python3
"""Real SQLite adapter checks in an owned temporary tree; no live resources."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import shutil
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import identity
import plan_guard
import report
import simulator_ledger
import test_capacity_resources as resource_fixtures


class SimulatorAdapterTests(unittest.TestCase):
    def setUp(self):
        fixture = resource_fixtures.ResourceTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.db = fixture.root / "simulator" / "simulator.sqlite"
        self.layout = identity.ProjectLayout(
            root=str(fixture.root), production_stack=str(fixture.root / "stack"),
            releases=str(fixture.root / "releases"), log_root=str(fixture.logs),
            backup_root=str(fixture.root / "backups"), simulator_root=str(self.db.parent),
            verified_resources=frozenset({"simulator_generated"}),
        )

    def create_db(self, *, indexed=True):
        with closing(sqlite3.connect(self.db)) as connection:
            connection.executescript("""
                CREATE TABLE generated(device_id TEXT, seq INTEGER, ts_ms INTEGER,
                    payload TEXT NOT NULL, PRIMARY KEY(device_id, seq));
                CREATE TABLE outbox(device_id TEXT, seq INTEGER);
                CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
                INSERT INTO generated VALUES('unit',1,1,'{"run_id":"owned-fixture"}');
                INSERT INTO generated VALUES('unit',2,2,'{"run_id":"owned-fixture"}');
                INSERT INTO outbox VALUES('unit',2);
            """)
            if indexed:
                connection.execute("CREATE INDEX generated_retention_idx ON generated(ts_ms,device_id,seq)")
            connection.commit()

    def policy(self, config=None):
        raw = dict(self.fixture.policy.raw)
        if config is not None:
            raw["simulator"] = config
        self.fixture.policy_path.write_text(json.dumps(raw), encoding="utf-8")
        loaded = identity.load_policy(self.fixture.policy_path)
        return dataclasses.replace(loaded, resources=tuple(
            row for row in loaded.resources if row.resource_id == "simulator_generated"))

    def planned(self, config=None):
        config = {"ledger_filename": "simulator.sqlite"} if config is None else config
        return report.build_report(self.policy(config), probe=self.fixture.probe,
                                   layout=self.layout)["resources"][0]

    def snapshot(self):
        return {str(path.relative_to(self.db.parent)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in self.db.parent.iterdir() if path.is_file()}

    def test_explicit_production_filename_report_is_readonly(self):
        self.create_db()
        before = self.snapshot()
        result = self.planned()
        self.assertEqual(result["status"], "planned", result)
        self.assertEqual(result["ledger_filename"], "simulator.sqlite")
        self.assertEqual([row["seq"] for row in result["eligible"]], [1])
        self.assertEqual(self.snapshot(), before)

    def test_default_filename_remains_outbox_without_guessing(self):
        self.create_db()
        result = report.build_report(self.policy(), probe=self.fixture.probe,
                                     layout=self.layout)["resources"][0]
        self.assertEqual(result["reason"], "simulator_ledger_db_missing")
        self.db.rename(self.db.with_name("outbox.sqlite"))
        result = report.build_report(self.policy(), probe=self.fixture.probe,
                                     layout=self.layout)["resources"][0]
        self.assertEqual(result["status"], "planned", result)
        self.assertEqual(result["ledger_filename"], "outbox.sqlite")

    def test_policy_rejects_filename_escape_and_unknown_options(self):
        for filename in ("", "..", "../simulator.sqlite", "/tmp/simulator.sqlite",
                         "sub/db.sqlite", "sub\\db.sqlite", "C:db.sqlite", None, 123):
            with self.subTest(filename=filename), self.assertRaises(identity.PolicyError):
                self.policy({"ledger_filename": filename})
        with self.assertRaises(identity.PolicyError):
            self.policy({"ledger_filename": "simulator.sqlite", "guess_filename": True})

    def test_missing_index_blocks_without_schema_changes(self):
        self.create_db(indexed=False)
        before = self.snapshot()
        result = self.planned()
        self.assertEqual(result["reason"], "simulator_ledger_report_failed", result)
        self.assertEqual(self.snapshot(), before)

    def test_database_symlink_blocks_without_mutation(self):
        self.create_db()
        real = self.db.with_name("real.sqlite")
        self.db.rename(real)
        try:
            self.db.symlink_to(real)
        except OSError:
            self.skipTest("symlink creation unavailable")
        digest = hashlib.sha256(real.read_bytes()).hexdigest()
        result = self.planned()
        self.assertEqual(result["reason"], "simulator_ledger_report_failed", result)
        self.assertEqual(hashlib.sha256(real.read_bytes()).hexdigest(), digest)

    def test_frozen_layout_loads_tool_and_missing_tool_fails_closed(self):
        self.create_db()
        packaged = self.fixture.root / "frozen" / "capacity" / "simulator_ledger.py"
        packaged.parent.mkdir(parents=True)
        tool = packaged.parent.parent / "simulator" / "ledger_maintenance.py"
        tool.parent.mkdir()
        source = Path(simulator_ledger._ledger_module().__file__)
        shutil.copyfile(source, tool)
        with patch.object(simulator_ledger, "__file__", str(packaged)):
            result = self.planned()
            self.assertEqual(result["status"], "planned", result)
            self.assertEqual(Path(simulator_ledger._ledger_module().__file__), tool)
            tool.unlink()
            result = self.planned()
            self.assertEqual(result["reason"], "simulator_ledger_report_failed", result)

    def test_filename_is_bound_into_immutable_plan(self):
        self.create_db()
        planned = self.planned()
        original = plan_guard._manifest_resource(planned)
        changed = plan_guard._manifest_resource({**planned, "ledger_filename": "other.sqlite"})
        self.assertNotEqual(plan_guard.manifest_sha256(original), plan_guard.manifest_sha256(changed))

    def test_apply_keeps_allow_lease_pending_and_audit_guards(self):
        self.create_db()
        planned = self.planned()
        before = self.snapshot()
        self.assertEqual(simulator_ledger.apply_simulator_ledger(planned)["reason"],
                         "simulator_apply_requires_explicit_allow")
        refused = simulator_ledger.apply_simulator_ledger(planned, allow=True)
        self.assertEqual(refused["reason"], "simulator_apply_blocked", refused)
        self.assertEqual(self.snapshot(), before)
        module = simulator_ledger._ledger_module()
        # Protocol marker creation is confined to this owned fixture, never a live database.
        with module.LedgerLease(self.db, create=True):
            held = simulator_ledger.apply_simulator_ledger(planned, allow=True)
            self.assertEqual(held["reason"], "simulator_apply_blocked", held)
        outcome = simulator_ledger.apply_simulator_ledger(planned, allow=True)
        self.assertEqual(outcome["status"], "applied", outcome)
        self.assertEqual(outcome["deleted_count"], 1)
        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(connection.execute("SELECT seq FROM generated").fetchall(), [(2,)])
            self.assertEqual(connection.execute("SELECT seq FROM outbox").fetchall(), [(2,)])
            self.assertEqual(connection.execute("SELECT value FROM meta WHERE key='seq_watermark:unit'").fetchone(), ("3",))
            self.assertEqual(connection.execute("SELECT SUM(count) FROM ledger_retention_audit").fetchone(), (1,))
        self.assertFalse(Path(str(self.db) + ".capacity-lease").exists())


if __name__ == "__main__":
    unittest.main()
