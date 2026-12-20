#!/usr/bin/env python3
"""Host-side scheduler and executor for the observatory's freeze reservation.

Runs from a systemd timer every 30 seconds. It claims at most one due row from
pg_freeze_schedule, verifies production guards, runs VACUUM (FREEZE, VERBOSE)
for every database (including a short, restored ALLOW_CONNECTIONS window for
template0), runs CHECKPOINT, and writes a bounded JSON receipt back to the row.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import shutil
import sys
import time

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows test host only
    fcntl = None

from pg_maintenance_common import (
    collect_monitoring,
    container_name,
    run_psql,
    summarize,
    utc_now,
)

STATE_DIR = pathlib.Path("/var/lib/powersystem-capacity/pg-freeze")
DATA_ROOT = pathlib.Path("/srv/powersystem-data")
PENDING_FILE = pathlib.Path("/opt/powersystem/runtime/production-stack/pending.json")
MISSED_GRACE_SECONDS = 120
MIN_FREE_BYTES = 15 << 30
VACUUM_TIMEOUT_MAIN = 3600
VACUUM_TIMEOUT_OTHER = 900
MAX_ERROR_TEXT = 500


class FreezeBlocked(RuntimeError):
    """A guard stopped the job before or during execution."""


def short_error(error: BaseException) -> str:
    return (type(error).__name__ + ":" + str(error))[:180]


def sql_literal(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def database_order(databases: list[str]) -> list[str]:
    ordered: list[str] = []
    if "template0" in databases:
        ordered.append("template0")
    ordered.extend(sorted(name for name in databases if name not in ("template0", "powersystem")))
    if "powersystem" in databases:
        ordered.append("powersystem")
    return ordered


def acquire_lock(state_dir: pathlib.Path):
    state_dir.mkdir(parents=True, exist_ok=True)
    handle = open(state_dir / "worker.lock", "a+", encoding="utf-8")
    if fcntl is None:
        return handle
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def close_template0(container: str) -> bool:
    allow = run_psql(container, "postgres",
                     "SELECT datallowconn FROM pg_database WHERE datname='template0';", timeout=15).strip()
    if allow == "t":
        run_psql(container, "postgres",
                 "ALTER DATABASE template0 WITH ALLOW_CONNECTIONS false;", timeout=20)
        allow = run_psql(container, "postgres",
                         "SELECT datallowconn FROM pg_database WHERE datname='template0';", timeout=15).strip()
    return allow == "f"


def recover_running(container: str) -> list[int]:
    output = run_psql(
        container, "powersystem",
        "SELECT coalesce(string_agg(id::text, ',' ORDER BY id), '') FROM pg_freeze_schedule WHERE status='running';",
        timeout=20,
    )
    raw = output.strip()
    if raw:
        ids = [int(part) for part in raw.split(",") if part.strip()]
        run_psql(
            container, "powersystem",
            "UPDATE pg_freeze_schedule SET status='failed', finished_at=now(), error='worker_interrupted' "
            "WHERE status='running';",
            timeout=20,
        )
    else:
        ids = []
    # A killed worker may have left template0 connectable; repair before any new run.
    close_template0(container)
    return ids


def expire_missed(container: str, grace_seconds: int = MISSED_GRACE_SECONDS) -> list[int]:
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=grace_seconds)
    output = run_psql(
        container, "powersystem",
        "UPDATE pg_freeze_schedule SET status='missed', finished_at=now(), error='missed_schedule_window' "
        "WHERE status='scheduled' AND scheduled_at < " +
        sql_literal(cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")) + " RETURNING id;",
        timeout=20,
    )
    return [int(line.strip()) for line in output.splitlines() if line.strip().isdigit()]


CLAIM_SQL = """
WITH picked AS (
  SELECT id FROM pg_freeze_schedule
  WHERE status='scheduled' AND scheduled_at <= now()
  ORDER BY scheduled_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
)
UPDATE pg_freeze_schedule s SET status='running', started_at=now()
FROM picked WHERE s.id=picked.id
RETURNING json_build_object(
  'id', s.id,
  'scheduled_at', s.scheduled_at,
  'created_by_name', s.created_by_name,
  'created_by_role', s.created_by_role,
  'reason', s.reason
);
"""


def parse_claim_output(output: str) -> dict | None:
    # psql prints an ``UPDATE n`` command tag after the RETURNING rows even with -At.
    for line in reversed(output.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    return None


def claim_due(container: str) -> dict | None:
    output = run_psql(container, "powersystem", CLAIM_SQL, timeout=20)
    return parse_claim_output(output)


def finish_job(container: str, job_id: int, status: str, result: dict, error: str | None) -> None:
    if status not in ("succeeded", "failed"):
        raise ValueError("invalid_job_status")
    result_sql = "NULL"
    if result is not None:
        payload = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        result_sql = sql_literal(payload) + "::jsonb"
    error_sql = "NULL" if not error else sql_literal(error[:MAX_ERROR_TEXT])
    run_psql(
        container, "powersystem",
        "UPDATE pg_freeze_schedule SET status=" + sql_literal(status) +
        ", finished_at=now(), result=" + result_sql + ", error=" + error_sql +
        " WHERE id=" + str(int(job_id)) + ";",
        timeout=30,
    )


def list_databases(container: str) -> list[str]:
    output = run_psql(container, "powersystem", "SELECT datname FROM pg_database ORDER BY datname;", timeout=20)
    return [line.strip() for line in output.splitlines() if line.strip()]


def check_guards(container: str) -> None:
    free_bytes = shutil.disk_usage(DATA_ROOT).free
    if free_bytes < MIN_FREE_BYTES:
        raise FreezeBlocked("insufficient_disk_space:%d" % free_bytes)
    if PENDING_FILE.exists():
        raise FreezeBlocked("deployment_pending")
    gate = run_psql(
        container, "powersystem",
        "SELECT enabled FROM alarm_maintenance_state WHERE id=1;", timeout=15,
    ).strip()
    if gate == "t":
        raise FreezeBlocked("telemetry_maintenance_active")
    if gate != "f":
        raise FreezeBlocked("maintenance_gate_unavailable")


def execute_freeze(container: str, log) -> tuple[dict, list[str]]:
    started = utc_now()
    result: dict = {
        "schema_version": 1,
        "started_at": started,
        "databases": [],
        "checkpoint": "not_run",
        "template0_restored": True,
    }
    errors: list[str] = []
    before = collect_monitoring(container)
    result["before"] = summarize(before)
    if before.get("errors"):
        raise FreezeBlocked("monitoring_before_failed:" + ";".join(before["errors"])[:200])
    check_guards(container)
    databases = list_databases(container)
    if not databases:
        raise FreezeBlocked("database_list_empty")
    order = database_order(databases)
    log.write("freeze order: " + ", ".join(order) + "\n")
    log.flush()
    try:
        for database in order:
            item = {"datname": database, "status": "ok", "seconds": 0.0}
            begin = time.monotonic()
            try:
                if database == "template0":
                    allow = run_psql(
                        container, "postgres",
                        "SELECT datallowconn FROM pg_database WHERE datname='template0';", timeout=15,
                    ).strip()
                    if allow == "f":
                        run_psql(container, "postgres",
                                 "ALTER DATABASE template0 WITH ALLOW_CONNECTIONS true;", timeout=20)
                        log.write("template0 ALLOW_CONNECTIONS true\n")
                    elif allow != "t":
                        raise RuntimeError("template0_allowconn_unknown")
                timeout = VACUUM_TIMEOUT_MAIN if database == "powersystem" else VACUUM_TIMEOUT_OTHER
                log.write("== %s VACUUM (FREEZE, VERBOSE) ==\n" % database)
                log.flush()
                output = run_psql(container, database, "VACUUM (FREEZE, VERBOSE);", timeout=timeout)
                if output.strip():
                    log.write(output if output.endswith("\n") else output + "\n")
            except Exception as error:
                item["status"] = "failed"
                item["error"] = short_error(error)
                errors.append(database + ":" + item["error"])
                log.write("failed %s: %s\n" % (database, item["error"]))
            item["seconds"] = round(time.monotonic() - begin, 1)
            result["databases"].append(item)
        try:
            run_psql(container, "powersystem", "CHECKPOINT;", timeout=120)
            result["checkpoint"] = "ok"
        except Exception as error:
            result["checkpoint"] = "failed"
            errors.append("checkpoint:" + short_error(error))
    finally:
        try:
            if close_template0(container):
                log.write("template0 ALLOW_CONNECTIONS false verified\n")
            else:
                result["template0_restored"] = False
                errors.append("template0_restore_unverified")
        except Exception as error:
            result["template0_restored"] = False
            errors.append("template0_restore_failed:" + short_error(error))
        try:
            after = collect_monitoring(container)
            result["after"] = summarize(after)
            if after.get("errors"):
                errors.append("monitoring_after_failed:" + ";".join(after["errors"])[:160])
        except Exception as error:
            result["after"] = None
            errors.append("monitoring_after_failed:" + short_error(error))
        result["finished_at"] = utc_now()
    return result, errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", default=container_name())
    parser.add_argument("--state-dir", type=pathlib.Path, default=STATE_DIR)
    args = parser.parse_args()
    state_dir = args.state_dir
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    lock = acquire_lock(state_dir)
    if lock is None:
        return 0
    try:
        try:
            recovered = recover_running(args.container)
            missed = expire_missed(args.container)
            job = claim_due(args.container)
        except Exception as error:
            print(json.dumps({"ok": False, "stage": "scheduler", "error": short_error(error)},
                             ensure_ascii=False))
            return 1
        if recovered:
            print(json.dumps({"ok": False, "stage": "recovered", "ids": recovered}, ensure_ascii=False))
        if missed:
            print(json.dumps({"ok": False, "stage": "missed", "ids": missed}, ensure_ascii=False))
        if not job:
            return 0
        job_id = int(job["id"])
        logs_dir = state_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(logs_dir, 0o700)
        log_path = logs_dir / ("%d.log" % job_id)
        result: dict = {
            "schema_version": 1,
            "started_at": utc_now(),
            "scheduled_at": job.get("scheduled_at"),
            "created_by_name": job.get("created_by_name"),
            "created_by_role": job.get("created_by_role"),
            "reason": job.get("reason"),
        }
        status = "failed"
        error_text: str | None = None
        with open(log_path, "a", encoding="utf-8") as log:
            os.chmod(log_path, 0o600)
            log.write("started %s job=%d scheduled_at=%s operator=%s(%s) reason=%s\n" % (
                result["started_at"], job_id, job.get("scheduled_at"),
                job.get("created_by_name"), job.get("created_by_role"), job.get("reason")))
            try:
                freeze_result, errors = execute_freeze(args.container, log)
                result.update(freeze_result)
                if errors:
                    error_text = ";".join(errors)[:MAX_ERROR_TEXT]
                    log.write("errors: " + error_text + "\n")
                else:
                    status = "succeeded"
            except Exception as error:
                error_text = short_error(error)
                log.write("failed: " + error_text + "\n")
            result["finished_at"] = result.get("finished_at") or utc_now()
            log.write("finished %s\n" % status)
            log.flush()
        try:
            finish_job(args.container, job_id, status, result, error_text)
        except Exception as error:
            print(json.dumps({"ok": False, "stage": "finish", "job_id": job_id,
                              "error": short_error(error)}, ensure_ascii=False))
            return 1
        print(json.dumps({"ok": status == "succeeded", "job_id": job_id, "status": status,
                          "error": error_text}, ensure_ascii=False))
        return 0
    finally:
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
