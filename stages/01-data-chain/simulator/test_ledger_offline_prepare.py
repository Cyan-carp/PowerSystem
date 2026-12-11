#!/usr/bin/env python3
"""R4 simulator offline preparation: read-only plan, stop evidence and index apply."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ledger_maintenance as lm
from simulator import Ledger

Usage = namedtuple("Usage", "total used free")


class OfflinePrepareTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-r4-sim-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = str(self.root / "simulator.sqlite")
        self.ledger = Ledger(self.db_path)
        self.ledger.db.execute("DROP INDEX IF EXISTS generated_retention_idx")
        now_ms = int(time.time() * 1000)
        for seq in range(4):
            self.ledger.add("DEV-1", seq, now_ms - 9 * 86400 * 1000, "payload", False)
        self.ledger.db.close()

    def _stat(self):
        return os.stat(self.db_path, follow_symlinks=False)

    def _index_columns(self):
        connection = sqlite3.connect(self.db_path)
        try:
            return [row[2] for row in connection.execute(
                "PRAGMA index_info(generated_retention_idx)").fetchall()]
        finally:
            connection.close()

    def _index_sql(self):
        connection = sqlite3.connect(self.db_path)
        try:
            row = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='generated_retention_idx'"
            ).fetchone()
            return row[0] if row else None
        finally:
            connection.close()

    def _counts(self):
        connection = sqlite3.connect(self.db_path)
        try:
            generated = connection.execute("SELECT COUNT(*) FROM generated").fetchone()[0]
            outbox = connection.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
            return int(generated), int(outbox)
        finally:
            connection.close()

    def _evidence(self, name="stop-evidence.json", **overrides):
        stat = self._stat()
        payload = {
            "schema_version": 1,
            "kind": "simulator_stop_evidence",
            "simulator_running": False,
            "container_id": "abcdef123456",
            "container_state": "exited",
            "collector": "lead-codex-test",
            "writer_check_result": "no_writer",
            "writer_check_method": "docker inspect State.Status plus host writer check",
            "writer_checked_at": int(time.time()),
            "observed_at": int(time.time()),
            "db_path": os.path.realpath(self.db_path),
            "device": int(stat.st_dev),
            "inode": int(stat.st_ino),
            "size": int(stat.st_size),
            "mtime_ns": int(stat.st_mtime_ns),
        }
        payload.update(overrides)
        path = self.root / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _plan(self, evidence=None, **kwargs):
        return lm.prepare_index_plan(
            self.db_path, stop_evidence_path=str(evidence) if evidence else None, **kwargs)

    def _write_plan(self, plan, name="plan.json"):
        path = self.root / name
        path.write_text(json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8")
        return path

    def _apply(self, plan_file, evidence, plan_id, **kwargs):
        return lm.prepare_index_apply(
            self.db_path, stopped=True, stop_evidence_path=str(evidence),
            plan_file=str(plan_file), confirm_plan=plan_id, **kwargs)

    def _assert_no_lock_or_index(self):
        self.assertFalse(Path(self.db_path + ".capacity-lock").exists())
        self.assertFalse(Path(self.db_path + ".capacity-lease").exists())
        self.assertEqual(self._index_columns(), [])

    def test_plan_is_read_only_and_reports_bounded_budget(self):
        before = self._stat()
        evidence = self._evidence()
        plan = self._plan(evidence)
        self.assertEqual(plan["status"], "planned", plan)
        self.assertEqual(plan["action"], "create_index")
        self.assertTrue(plan["plan_id"])
        self.assertEqual(plan["db"]["size"], before.st_size)
        self.assertEqual(plan["scale"]["row_count_source"], "max_rowid_upper_bound")
        self.assertFalse(plan["scale"]["row_count_exact"])
        self.assertGreater(plan["budget"]["required_free_bytes"], 0)
        self.assertTrue(plan["space"]["sufficient"])
        self.assertTrue(plan["stop_evidence"]["valid"], plan["stop_evidence"])
        self.assertEqual(plan["stop_evidence"]["container_id"], "abcdef123456")
        self.assertEqual(plan["stop_evidence"]["writer_check_result"], "no_writer")
        after = self._stat()
        self.assertEqual(after.st_size, before.st_size)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
        self._assert_no_lock_or_index()

    def test_apply_creates_index_and_is_idempotent(self):
        counts_before = self._counts()
        evidence = self._evidence()
        plan = self._plan(evidence)
        plan_file = self._write_plan(plan)
        result = self._apply(plan_file, evidence, plan["plan_id"])
        self.assertEqual(result["status"], "index_ready", result)
        self.assertEqual(self._index_columns(), ["ts_ms", "device_id", "seq"])
        marker = Path(self.db_path + ".capacity-lock")
        self.assertTrue(marker.is_file())
        self.assertEqual(marker.read_bytes(), b"1")
        self.assertFalse(Path(self.db_path + ".capacity-lease").exists())
        self.assertEqual(self._counts(), counts_before)

        again = self._plan(evidence)
        self.assertEqual(again["status"], "no_change", again)
        again_file = self._write_plan(again, "plan-noop.json")
        noop = self._apply(again_file, evidence, again["plan_id"])
        self.assertEqual(noop["status"], "no_change", noop)
        self.assertEqual(self._counts(), counts_before)

    def test_missing_stop_evidence_refuses_without_write(self):
        plan = self._plan(None)
        self.assertEqual(plan["status"], "refused")
        self.assertEqual(plan["reason"], "stop_evidence_missing")
        self._assert_no_lock_or_index()

    def test_stale_and_future_stop_evidence_refused(self):
        now = int(time.time())
        stale = self._evidence("stale.json", observed_at=now - 901)
        plan = self._plan(stale)
        self.assertEqual(plan["status"], "refused")
        self.assertEqual(plan["reason"], "stop_evidence_stale")
        future = self._evidence("future.json", observed_at=now + 120,
                                writer_checked_at=now + 120)
        plan = self._plan(future)
        self.assertEqual(plan["status"], "refused")
        self.assertEqual(plan["reason"], "stop_evidence_from_future")
        self._assert_no_lock_or_index()

    def test_identity_drift_and_path_mismatch_refused(self):
        stat = self._stat()
        drift = self._evidence("drift.json", size=int(stat.st_size) + 1)
        plan = self._plan(drift)
        self.assertEqual(plan["status"], "refused")
        self.assertEqual(plan["reason"], "stop_evidence_identity_mismatch")
        other = self._evidence("path.json", db_path=str(self.root / "other.sqlite"))
        plan = self._plan(other)
        self.assertEqual(plan["status"], "refused")
        self.assertEqual(plan["reason"], "stop_evidence_db_path_mismatch")

    def test_missing_writer_check_container_and_collector_refused(self):
        for field, reason in (
                ("container_id", "stop_evidence_container_id_invalid"),
                ("container_state", "stop_evidence_container_not_exited"),
                ("collector", "stop_evidence_collector_invalid"),
                ("writer_check_result", "stop_evidence_writer_check_result_invalid"),
                ("writer_check_method", "stop_evidence_writer_check_method_invalid")):
            with self.subTest(field=field):
                evidence = self._evidence(f"missing-{field}.json")
                payload = json.loads(evidence.read_text(encoding="utf-8"))
                if field in {"container_id", "collector", "writer_check_method"}:
                    payload[field] = ""
                elif field == "container_state":
                    payload[field] = "running"
                else:
                    payload[field] = "writer_seen"
                evidence.write_text(json.dumps(payload), encoding="utf-8")
                plan = self._plan(evidence)
                self.assertEqual(plan["status"], "refused", plan)
                self.assertEqual(plan["reason"], reason, plan)
        self._assert_no_lock_or_index()

    def test_symlinked_db_and_evidence_refused(self):
        target = self.root / "db-link.sqlite"
        evidence = self._evidence()
        try:
            target.symlink_to(self.db_path)
        except OSError:
            self.skipTest("symlink creation not permitted")
        plan = lm.prepare_index_plan(str(target), stop_evidence_path=str(evidence))
        self.assertEqual(plan["status"], "refused")
        self.assertEqual(plan["reason"], "db_path_redirected")
        evidence_link = self.root / "evidence-link.json"
        try:
            evidence_link.symlink_to(evidence)
        except OSError:
            self.skipTest("symlink creation not permitted")
        plan = lm.prepare_index_plan(self.db_path, stop_evidence_path=str(evidence_link))
        self.assertEqual(plan["status"], "refused")
        self.assertEqual(plan["reason"], "stop_evidence_redirected")

    def test_residual_lease_and_unknown_marker_refused(self):
        evidence = self._evidence()
        plan = self._plan(evidence)
        plan_file = self._write_plan(plan)
        lease = Path(self.db_path + ".capacity-lease")
        lease.write_text("99999", encoding="ascii")
        result = self._apply(plan_file, evidence, plan["plan_id"])
        self.assertEqual(result["status"], "refused", result)
        self.assertEqual(result["reason"], "simulator_lease_held_or_residual")
        lease.unlink()
        self.assertEqual(self._index_columns(), [])

        marker = Path(self.db_path + ".capacity-lock")
        marker.write_bytes(b"2")
        result = self._apply(plan_file, evidence, plan["plan_id"])
        self.assertEqual(result["status"], "refused", result)
        self.assertEqual(result["reason"], "unknown_lock_protocol")
        self.assertEqual(marker.read_bytes(), b"2")
        self.assertEqual(self._index_columns(), [])

    def test_incompatible_indexes_are_refused_and_preserved(self):
        statements = {
            "wrong_columns": "CREATE INDEX generated_retention_idx ON generated(device_id)",
            "unique": ("CREATE UNIQUE INDEX generated_retention_idx ON generated"
                       "(ts_ms,device_id,seq)"),
            "partial": ("CREATE INDEX generated_retention_idx ON generated"
                        "(ts_ms,device_id,seq) WHERE ts_ms > 0"),
        }
        evidence = self._evidence()
        for label, statement in statements.items():
            with self.subTest(index=label):
                connection = sqlite3.connect(self.db_path)
                try:
                    connection.execute("DROP INDEX IF EXISTS generated_retention_idx")
                    connection.execute(statement)
                    connection.commit()
                    before_sql = connection.execute(
                        "SELECT sql FROM sqlite_master WHERE name='generated_retention_idx'"
                    ).fetchone()[0]
                finally:
                    connection.close()
                plan = self._plan(evidence)
                self.assertEqual(plan["status"], "refused", plan)
                self.assertEqual(plan["reason"], "index_incompatible", plan)
                self.assertEqual(self._index_sql(), before_sql)
                self.assertFalse(Path(self.db_path + ".capacity-lock").exists())

    def test_insufficient_space_refused_with_supplement(self):
        evidence = self._evidence()
        with patch.object(lm.shutil, "disk_usage", return_value=Usage(100, 99, 1)):
            plan = self._plan(evidence)
        self.assertEqual(plan["status"], "refused")
        self.assertEqual(plan["reason"], "insufficient_space")
        self.assertIn("supplementary_evidence", plan)
        self.assertIn("MAX(rowid)", plan["supplementary_evidence"]["read_only_commands"][0])
        self._assert_no_lock_or_index()

    def test_plan_expiry_tamper_and_confirm_mismatch_refused(self):
        now = int(time.time())
        evidence = self._evidence("expiry.json", observed_at=now, writer_checked_at=now)
        plan = self._plan(evidence, now=now)
        plan_file = self._write_plan(plan, "expiry-plan.json")
        expired = self._apply(plan_file, evidence, plan["plan_id"], now=now + 901)
        self.assertEqual(expired["status"], "refused")
        self.assertEqual(expired["reason"], "plan_expired")

        tampered = json.loads(json.dumps(plan))
        tampered["budget"]["required_free_bytes"] += 1
        tampered_file = self._write_plan(tampered, "tampered-plan.json")
        bad = self._apply(tampered_file, evidence, plan["plan_id"], now=now)
        self.assertEqual(bad["status"], "refused")
        self.assertEqual(bad["reason"], "plan_id_mismatch")

        mismatch = self._apply(plan_file, evidence, "0" * 64, now=now)
        self.assertEqual(mismatch["status"], "refused")
        self.assertEqual(mismatch["reason"], "confirm_plan_mismatch")
        self._assert_no_lock_or_index()

    def test_db_identity_drift_after_plan_refused(self):
        evidence = self._evidence()
        plan = self._plan(evidence)
        plan_file = self._write_plan(plan)
        with open(self.db_path, "ab") as handle:
            handle.write(b"identity-drift")
        result = self._apply(plan_file, evidence, plan["plan_id"])
        self.assertEqual(result["status"], "refused", result)
        self.assertEqual(result["reason"], "db_identity_changed")

    def test_corrupt_evidence_and_plan_fail_closed(self):
        bad_evidence = self.root / "bad-evidence.json"
        bad_evidence.write_bytes(b"\xff\xfe\x00not-json")
        plan = self._plan(bad_evidence)
        self.assertEqual(plan["status"], "refused")
        self.assertEqual(plan["reason"], "stop_evidence_unreadable")

        evidence = self._evidence()
        plan = self._plan(evidence)
        plan_file = self._write_plan(plan)
        bad_plan = self.root / "bad-plan.json"
        bad_plan.write_bytes(b"\xff\xfe\x00not-json")
        result = self._apply(bad_plan, evidence, plan["plan_id"])
        self.assertEqual(result["status"], "refused")
        self.assertEqual(result["reason"], "plan_file_unreadable")
        self._assert_no_lock_or_index()

    def test_schema_incomplete_and_missing_db_refused(self):
        missing = self.root / "missing.sqlite"
        plan = lm.prepare_index_plan(str(missing))
        self.assertEqual(plan["status"], "refused")
        self.assertEqual(plan["reason"], "db_missing")
        self.assertFalse(missing.exists())

        broken = self.root / "broken.sqlite"
        connection = sqlite3.connect(broken)
        try:
            connection.execute("CREATE TABLE generated(device_id TEXT, seq INTEGER, ts_ms INTEGER, payload TEXT, fault_active INTEGER)")
            connection.execute("CREATE TABLE outbox(device_id TEXT, seq INTEGER)")
            connection.commit()
        finally:
            connection.close()
        plan = lm.prepare_index_plan(str(broken))
        self.assertEqual(plan["status"], "refused")
        self.assertEqual(plan["reason"], "schema_incomplete")
        self.assertFalse(Path(str(broken) + ".capacity-lock").exists())

    def test_existing_compatible_index_is_no_change(self):
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute("CREATE INDEX generated_retention_idx ON generated(ts_ms,device_id,seq)")
            connection.commit()
        finally:
            connection.close()
        evidence = self._evidence()
        plan = self._plan(evidence)
        self.assertEqual(plan["status"], "no_change", plan)
        self.assertEqual(plan["action"], "noop")
        plan_file = self._write_plan(plan)
        result = self._apply(plan_file, evidence, plan["plan_id"])
        self.assertEqual(result["status"], "no_change", result)
        self.assertFalse(Path(self.db_path + ".capacity-lock").exists())

    def test_index_budget_timeout_rolls_back_and_keeps_rows(self):
        connection = sqlite3.connect(self.db_path)
        try:
            connection.executemany(
                "INSERT INTO generated(device_id,seq,ts_ms,payload,fault_active) VALUES(?,?,?,?,0)",
                (("DEV-2", seq, 1700000000000 + seq, "x") for seq in range(120000)))
            connection.commit()
            total = connection.execute("SELECT COUNT(*) FROM generated").fetchone()[0]
        finally:
            connection.close()
        evidence = self._evidence()
        plan = self._plan(evidence)
        self.assertEqual(plan["status"], "planned", plan)
        plan_file = self._write_plan(plan, "timeout-plan.json")
        result = self._apply(plan_file, evidence, plan["plan_id"],
                             index_budget_seconds=0.001)
        self.assertEqual(result["status"], "rolled_back", result)
        self.assertIn(result["reason"], {"index_budget_exhausted", "index_creation_failed"})
        self.assertTrue(result["rollback_ok"])
        self.assertEqual(self._index_columns(), [])
        self.assertEqual(self._counts()[0], int(total))

    def test_plan_out_existing_file_is_not_overwritten(self):
        evidence = self._evidence()
        target = self.root / "existing-plan.json"
        target.write_text("keep-me", encoding="utf-8")
        plan = lm.prepare_index_plan(
            self.db_path, stop_evidence_path=str(evidence), plan_out=str(target))
        self.assertEqual(plan["status"], "refused")
        self.assertEqual(plan["reason"], "plan_out_exists")
        self.assertEqual(target.read_text(encoding="utf-8"), "keep-me")
        self._assert_no_lock_or_index()

    def _run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(HERE / "ledger_maintenance.py"), *args],
            capture_output=True, text=True, timeout=120)

    def test_cli_plan_only_then_apply(self):
        evidence = self._evidence()
        plan_out = self.root / "cli-plan.json"
        run = self._run_cli("prepare-index", "--db", self.db_path,
                            "--stop-evidence", str(evidence), "--plan-out", str(plan_out))
        self.assertEqual(run.returncode, 0, run.stderr or run.stdout[-1200:])
        plan = json.loads(plan_out.read_text(encoding="utf-8"))
        self.assertEqual(plan["status"], "planned", plan)
        self.assertEqual(self._index_columns(), [])
        self.assertFalse(Path(self.db_path + ".capacity-lock").exists())

        run = self._run_cli("prepare-index", "--db", self.db_path)
        self.assertEqual(run.returncode, 2, run.stdout)
        self.assertEqual(json.loads(run.stdout)["reason"], "stop_evidence_missing")
        self.assertEqual(self._index_columns(), [])

        run = self._run_cli("prepare-index", "--db", self.db_path, "--apply",
                            "--plan-file", str(plan_out), "--confirm-plan", plan["plan_id"],
                            "--confirm-stopped", "--stop-evidence", str(evidence))
        self.assertEqual(run.returncode, 0, run.stderr or run.stdout[-1500:])
        payload = json.loads(run.stdout)
        self.assertEqual(payload["status"], "index_ready", payload)
        self.assertEqual(self._index_columns(), ["ts_ms", "device_id", "seq"])

        run = self._run_cli("prepare-index", "--db", self.db_path, "--apply",
                            "--confirm-stopped", "--stop-evidence", str(evidence))
        self.assertEqual(run.returncode, 2, run.stdout)
        self.assertEqual(json.loads(run.stdout)["reason"], "plan_file_required")

        run = self._run_cli("prepare-index", "--db", self.db_path)
        self.assertEqual(run.returncode, 0, run.stdout)
        self.assertEqual(json.loads(run.stdout)["status"], "no_change")


if __name__ == "__main__":
    unittest.main()
