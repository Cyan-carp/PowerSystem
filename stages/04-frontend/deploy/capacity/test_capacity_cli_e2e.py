#!/usr/bin/env python3
"""Two-process CLI integration for real evidence, simulator lease and cache."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
from contextlib import closing
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
SIM = HERE.parents[2] / "01-data-chain" / "simulator"
sys.path.insert(0, str(SIM))

import identity
import report
import simulator_ledger
from simulator import Ledger
import ledger_maintenance


def _make_backup(root: Path, name: str, old_days: int = 0) -> Path:
    archive = root / f"powersystem-{name}.tar.gz.gpg"
    archive.write_bytes(name.encode("utf-8"))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest = Path(str(archive) + ".manifest.json")
    manifest.write_text(json.dumps({"set": name, "archive_sha256": digest}), encoding="utf-8")
    manifest_digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    receipt = {"status": "ok", "isolated_restore": True, "archive_sha256": digest,
               "collection_manifest_sha256": manifest_digest,
               "collection_content_hash": manifest_digest}
    Path(str(archive) + ".restore-verified.json").write_text(json.dumps(receipt), encoding="utf-8")
    if old_days:
        stamp = time.time() - old_days * 86400
        os.utime(archive, (stamp, stamp))
    return archive


def build_fixture(root: Path) -> tuple[identity.Policy, Path]:
    data = json.loads((HERE / "policy.json").read_text(encoding="utf-8"))
    layout = identity.layout_from_root(str(root))
    data["identity"]["capacity_root"] = str(root / "capacity")
    data["identity"]["hostname"] = __import__("platform").node()
    machine = identity.machine_id_sha256()
    if machine:
        data["identity"]["machine_id_sha256"] = machine
    data["state"]["state_dir"] = str(root / "state")
    roots = {
        "application_logs": layout.log_root,
        "runtime_releases": layout.releases,
        "backup_sets": layout.backup_root,
        "simulator_generated": layout.simulator_root,
        "pg_inbox": str(root / "pg"),
        "container_logs": os.path.join(layout.docker_root, "containers"),
        "build_cache": layout.docker_root,
    }
    for path in roots.values():
        Path(path).mkdir(parents=True, exist_ok=True)
    (root / "capacity").mkdir(exist_ok=True)
    (root / "state").mkdir(exist_ok=True)
    data["identity"]["filesystem_id"] = str(os.stat(root / "capacity").st_dev)
    for item in data["resources"]:
        item["root"] = roots[item["resource_id"]]
    stack = Path(layout.production_stack)
    stack.mkdir(parents=True, exist_ok=True)
    for index, name in enumerate(("r1", "r2", "r3")):
        release = Path(layout.releases) / name
        release.mkdir()
        parent = None if name == "r1" else f"r{index}"
        manifest = release / "manifest.json"
        manifest.write_text(json.dumps({"release": name, "parent": parent}), encoding="utf-8")
        digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
        (stack / f"acceptance-{name}.json").write_text(
            json.dumps({"passed": True, "manifest_sha256": digest}), encoding="utf-8")
    active_manifest = (Path(layout.releases) / "r3" / "manifest.json").read_bytes()
    (stack / "active.json").write_text(json.dumps({
        "release": "r3", "manifest_sha256": hashlib.sha256(active_manifest).hexdigest()}), encoding="utf-8")
    for index in range(3):
        _make_backup(Path(layout.backup_root), f"2026010{index + 1}T000000Z")
    _make_backup(Path(layout.backup_root), "20251220T000000Z", old_days=20)
    policy_path = root / "policy.json"
    policy_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    # Simulator ledger: old acked row is cleanable; old outbox and recent stay.
    db_path = Path(layout.simulator_root) / "outbox.sqlite"
    ledger = Ledger(str(db_path))
    now_ms = int(time.time() * 1000)
    ledger.add("DEV-1", 0, now_ms - 9 * 86400 * 1000, "old-acked", False)
    ledger.add("DEV-1", 1, now_ms - 8 * 86400 * 1000, "old-pending", False)
    ledger.add("DEV-1", 2, now_ms - 3600 * 1000, "recent", False)
    ledger.acknowledge("DEV-1", 0)
    with ledger_maintenance.LedgerLease(str(db_path), create=True):
        pass
    ledger.db.close()
    return identity.load_policy(policy_path), db_path


class CliE2ETests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cap-e2e-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.policy, self.db_path = build_fixture(self.root)
        self.old_env = {key: os.environ.get(key) for key in
                        ("CAPACITY_FAKE_ROOT", "CAPACITY_DOCKER_FAKE", "CAPACITY_LAYOUT_ROOT")}
        os.environ["CAPACITY_FAKE_ROOT"] = str(self.root)
        os.environ["CAPACITY_DOCKER_FAKE"] = str(HERE / "testing_fake_docker.py")
        os.environ["CAPACITY_LAYOUT_ROOT"] = str(self.root)
        self.addCleanup(self._restore_env)
        self.state = self.root / "state"

    def _restore_env(self):
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run([sys.executable, "-B", str(HERE / "maintenance.py"), *args,
                               "--policy", str(self.root / "policy.json")],
                              capture_output=True, text=True, cwd=str(HERE), env=env, timeout=60)

    def test_two_process_plan_apply_updates_real_simulator_sqlite(self):
        plan_run = self._run("plan", "--state-dir", str(self.state))
        self.assertEqual(plan_run.returncode, 0, plan_run.stderr or plan_run.stdout[-2000:])
        plan = json.loads(plan_run.stdout)
        simulator = next(item for item in plan["resources"] if item["resource_id"] == "simulator_generated")
        self.assertEqual(simulator["status"], "planned", simulator)
        self.assertTrue(simulator["eligible"])
        plan_file = self.root / "plan.json"
        plan_file.write_text(plan_run.stdout, encoding="utf-8")
        apply_run = self._run("apply", "--state-dir", str(self.state), "--plan-file", str(plan_file),
                              "--confirm-plan", plan["plan_id"],
                              "--allow-simulator-apply", "--allow-builder-prune")
        self.assertIn(apply_run.returncode, {0, 4}, apply_run.stderr or apply_run.stdout[-3000:])
        applied = json.loads(apply_run.stdout)
        resources = {item.get("resource_id") or "result": item for item in applied.get("resources", [])}
        self.assertTrue(any(item.get("kind") == "simulator_ledger" and item.get("status") == "applied"
                            for item in applied.get("resources", [])),
                        json.dumps(applied, ensure_ascii=False)[:2000])
        with closing(sqlite3.connect(self.db_path)) as connection:
            generated = {row[0]: row[1] for row in connection.execute("SELECT seq, payload FROM generated")}
            outbox = {row[0] for row in connection.execute("SELECT seq FROM outbox")}
        self.assertNotIn(0, generated)
        self.assertIn(1, generated)
        self.assertEqual(generated[1], "old-pending")
        self.assertIn(2, generated)
        self.assertIn(1, outbox)
        with closing(sqlite3.connect(self.db_path)) as connection:
            watermark = connection.execute("SELECT value FROM meta WHERE key='seq_watermark:DEV-1'").fetchone()
        self.assertIsNotNone(watermark)
        self.assertGreaterEqual(int(watermark[0]), 3)

    def test_apply_without_simulator_allow_keeps_rows(self):
        plan_run = self._run("plan", "--state-dir", str(self.state))
        self.assertEqual(plan_run.returncode, 0, plan_run.stderr)
        plan = json.loads(plan_run.stdout)
        plan_file = self.root / "plan.json"
        plan_file.write_text(plan_run.stdout, encoding="utf-8")
        apply_run = self._run("apply", "--state-dir", str(self.state), "--plan-file", str(plan_file),
                              "--confirm-plan", plan["plan_id"], "--allow-builder-prune")
        applied = json.loads(apply_run.stdout)
        self.assertTrue(any(item.get("kind") == "simulator_ledger" and item.get("status") == "blocked"
                            for item in applied.get("resources", [])))
        with closing(sqlite3.connect(self.db_path)) as connection:
            generated = {row[0] for row in connection.execute("SELECT seq FROM generated")}
        self.assertIn(0, generated)

    def test_another_process_holding_lease_rejects_apply(self):
        holder_code = (
            "import sys,time;sys.path.insert(0,sys.argv[1]);"
            "import ledger_maintenance;l=ledger_maintenance.LedgerLease(sys.argv[2]);"
            "print('ready',flush=True);sys.stdin.readline()"
        )
        holder = subprocess.Popen([sys.executable, "-B", "-c", holder_code, str(SIM), str(self.db_path)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def _stop_holder():
            try:
                holder.stdin.close()
            except OSError:
                pass
            holder.kill()
            holder.wait(timeout=5)
            holder.stdout.close()
            holder.stderr.close()
        self.addCleanup(_stop_holder)
        ready = holder.stdout.readline().strip()
        if ready != "ready":
            self.fail("lease holder did not start: " + holder.stderr.read(500))
        self.assertIsNone(holder.poll(), "lease holder exited before apply")
        layout = identity.layout_from_root(str(self.root))
        layout = identity.ProjectLayout(
            root=layout.root, production_stack=layout.production_stack, releases=layout.releases,
            log_root=layout.log_root, backup_root=layout.backup_root, simulator_root=layout.simulator_root,
            docker_root=layout.docker_root, verified_resources=frozenset({"simulator_generated"}))
        spec = next(item for item in self.policy.resources if item.resource_id == "simulator_generated")
        plan = simulator_ledger.plan_simulator_ledger(self.policy, spec, layout)
        self.assertEqual(plan["status"], "planned", plan)
        blocked = simulator_ledger.apply_simulator_ledger(plan, allow=True)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["reason"], "simulator_apply_blocked")
        holder.stdin.close()



    def test_schedule_two_independent_processes_sample_without_apply(self):
        first = self._run("schedule", "--state-dir", str(self.state))
        self.assertEqual(first.returncode, 0, first.stderr or first.stdout[-1000:])
        payload = json.loads(first.stdout)
        self.assertEqual(payload["status"], "disabled_sampled")
        second = self._run("schedule", "--state-dir", str(self.state))
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout)["status"], "disabled_sampled")
        with closing(sqlite3.connect(self.db_path)) as connection:
            generated = {row[0] for row in connection.execute("SELECT seq FROM generated")}
        self.assertIn(0, generated)

    def test_tampered_manifest_candidate_is_rejected_without_deletion(self):
        import plan_guard
        plan_run = self._run("plan", "--state-dir", str(self.state))
        self.assertEqual(plan_run.returncode, 0, plan_run.stderr)
        plan = json.loads(plan_run.stdout)
        tampered = json.loads(json.dumps(plan))
        target = next(item for item in tampered["manifest"]["resources"]
                      if item["resource_id"] == "simulator_generated")
        target["eligible"] = [{"device_id": "DEV-1", "seq": 0, "ts_ms": 0}]
        tampered["plan_id"] = plan_guard.plan_id(tampered["manifest"])
        tampered["manifest_sha256"] = plan_guard.manifest_sha256(tampered["manifest"])
        plan_file = self.root / "tampered.json"
        plan_file.write_text(json.dumps(tampered), encoding="utf-8")
        run = self._run("apply", "--state-dir", str(self.state), "--plan-file", str(plan_file),
                        "--confirm-plan", tampered["plan_id"],
                        "--allow-simulator-apply", "--allow-builder-prune")
        self.assertEqual(run.returncode, 4, run.stderr or run.stdout[-1000:])
        payload = json.loads(run.stdout)
        self.assertIn(payload["reason"], {"plan_content_changed_or_stale", "plan_candidates_invalid",
                                              "plan_content_digest_mismatch"})
        with closing(sqlite3.connect(self.db_path)) as connection:
            generated = {row[0] for row in connection.execute("SELECT seq FROM generated")}
        self.assertIn(0, generated)

    def test_new_simulator_rows_after_plan_are_not_deleted(self):
        plan_run = self._run("plan", "--state-dir", str(self.state))
        self.assertEqual(plan_run.returncode, 0, plan_run.stderr)
        plan = json.loads(plan_run.stdout)
        db_path = str(self.db_path)
        with closing(sqlite3.connect(db_path)) as connection:
            now_ms = int(time.time() * 1000)
            connection.execute(
                "INSERT INTO generated(device_id,seq,ts_ms,payload,fault_active) VALUES(?,?,?,?,?)",
                ("DEV-1", 99, now_ms - 9 * 86400 * 1000, "new-after-plan", 0))
            connection.commit()
        plan_file = self.root / "plan.json"
        plan_file.write_text(plan_run.stdout, encoding="utf-8")
        run = self._run("apply", "--state-dir", str(self.state), "--plan-file", str(plan_file),
                        "--confirm-plan", plan["plan_id"],
                        "--allow-simulator-apply", "--allow-builder-prune")
        self.assertEqual(run.returncode, 4, run.stderr or run.stdout[-1000:])
        payload = json.loads(run.stdout)
        self.assertIn(payload["reason"], {"plan_content_changed_or_stale", "journal_plan_binding_mismatch"})
        with closing(sqlite3.connect(db_path)) as connection:
            generated = {row[0] for row in connection.execute("SELECT seq FROM generated")}
        self.assertIn(0, generated)
        self.assertIn(99, generated)

    def test_tampered_journal_is_rejected_without_deletion(self):
        plan_run = self._run("plan", "--state-dir", str(self.state))
        self.assertEqual(plan_run.returncode, 0, plan_run.stderr)
        plan = json.loads(plan_run.stdout)
        plan_file = self.root / "plan.json"
        plan_file.write_text(plan_run.stdout, encoding="utf-8")
        from state import StateStore
        store = StateStore(str(self.state), audit_retention_seconds=365 * 86400,
                           audit_limit_bytes=64 * 1024)
        store.begin_apply(plan["plan_id"], "p1", plan=plan,
                          manifest=plan["manifest"], manifest_sha256=plan["manifest_sha256"])
        journal = json.loads(store.journal_path.read_text(encoding="utf-8"))
        journal["manifest"]["resources"][0]["root"] = str(self.root / "outside")
        store.journal_path.write_text(json.dumps(journal), encoding="utf-8")
        run = self._run("apply", "--state-dir", str(self.state), "--plan-file", str(plan_file),
                        "--confirm-plan", plan["plan_id"],
                        "--allow-simulator-apply", "--allow-builder-prune")
        self.assertEqual(run.returncode, 4, run.stderr or run.stdout[-1000:])
        payload = json.loads(run.stdout)
        self.assertTrue(str(payload["reason"]).startswith("journal_"))
        with closing(sqlite3.connect(self.db_path)) as connection:
            generated = {row[0] for row in connection.execute("SELECT seq FROM generated")}
        self.assertIn(0, generated)

    def test_expired_plan_is_rejected_without_deletion(self):
        import plan_guard
        plan_run = self._run("plan", "--state-dir", str(self.state))
        plan = json.loads(plan_run.stdout)
        plan["manifest"]["expires_at"] = int(time.time()) - 1
        plan["expires_at"] = plan["manifest"]["expires_at"]
        plan["manifest_sha256"] = plan_guard.manifest_sha256(plan["manifest"])
        plan_file = self.root / "expired.json"
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        run = self._run("apply", "--state-dir", str(self.state), "--plan-file", str(plan_file),
                        "--confirm-plan", plan["plan_id"],
                        "--allow-simulator-apply", "--allow-builder-prune")
        self.assertEqual(run.returncode, 4, run.stderr)
        self.assertIn(json.loads(run.stdout)["reason"], {"plan_expired", "plan_id_digest_mismatch"})
        with closing(sqlite3.connect(self.db_path)) as connection:
            generated = {row[0] for row in connection.execute("SELECT seq FROM generated")}
        self.assertIn(0, generated)

    def test_simulator_executor_rejects_reselected_candidates(self):
        layout = identity.layout_from_root(str(self.root))
        layout = identity.ProjectLayout(
            root=layout.root, production_stack=layout.production_stack, releases=layout.releases,
            log_root=layout.log_root, backup_root=layout.backup_root, simulator_root=layout.simulator_root,
            docker_root=layout.docker_root, verified_resources=frozenset({"simulator_generated"}))
        spec = next(item for item in self.policy.resources if item.resource_id == "simulator_generated")
        plan = simulator_ledger.plan_simulator_ledger(self.policy, spec, layout)
        with closing(sqlite3.connect(self.db_path)) as connection:
            now_ms = int(time.time() * 1000)
            connection.execute(
                "INSERT INTO generated(device_id,seq,ts_ms,payload,fault_active) VALUES(?,?,?,?,?)",
                ("DEV-1", 77, now_ms - 9 * 86400 * 1000, "new", 0))
            connection.commit()
        blocked = simulator_ledger.apply_simulator_ledger(plan, allow=True)
        self.assertEqual(blocked["status"], "blocked")
        self.assertIn(blocked.get("reason"), {"simulator_apply_blocked", "simulator_apply_not_applied"})
        with closing(sqlite3.connect(self.db_path)) as connection:
            generated = {row[0] for row in connection.execute("SELECT seq FROM generated")}
        self.assertIn(0, generated)
        self.assertIn(77, generated)
if __name__ == "__main__":
    unittest.main()
