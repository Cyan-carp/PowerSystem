#!/usr/bin/env python3
"""Shared read-only PostgreSQL multixact measurements for host maintenance.

All SQL runs through ``docker exec`` inside the existing PostgreSQL container,
using the container's own POSTGRES_USER / POSTGRES_DB environment. No password
is read, logged or passed on the command line.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import subprocess
import tempfile

CONTAINER = "powersystem-stage4-postgres-1"
DASHBOARD = pathlib.Path("/var/lib/powersystem-capacity/dashboard")


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def container_name() -> str:
    return os.environ.get("PG_MAINTENANCE_CONTAINER", "").strip() or CONTAINER


def run_psql(container: str, database: str, sql: str, timeout: float = 30) -> str:
    command = [
        "docker", "exec", "-i", container, "sh", "-c",
        'psql -U "$POSTGRES_USER" -d "$1" -At -v ON_ERROR_STOP=1',
        "--", database,
    ]
    try:
        proc = subprocess.run(command, input=sql, text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("psql_timeout") from error
    if proc.returncode != 0:
        lines = [line.strip() for line in (proc.stderr or proc.stdout or "").splitlines() if line.strip()]
        detail = lines[-1][:160] if lines else ""
        raise RuntimeError("psql_failed:rc=%d:%s" % (proc.returncode, detail))
    return proc.stdout


def run_psql_json(container: str, database: str, sql: str, timeout: float = 30) -> dict:
    output = run_psql(container, database, sql, timeout=timeout)
    lines = [line for line in output.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("psql_no_json")
    return json.loads(lines[-1])


MONITORING_SQL = """
SELECT json_build_object(
  'checkpoint_time', extract(epoch from c.checkpoint_time)::bigint,
  'oldest_multi_xid', (c.oldest_multi_xid::text)::bigint,
  'next_multixact_id', c.next_multixact_id,
  'databases', (
    SELECT coalesce(json_agg(json_build_object(
      'datname', datname,
      'datminmxid', (datminmxid::text)::bigint,
      'datallowconn', datallowconn
    ) ORDER BY (datminmxid::text)::bigint, datname), '[]'::json)
    FROM pg_database
  ),
  'inbox_relminmxid', (
    SELECT (relminmxid::text)::bigint FROM pg_class
    WHERE oid = 'public.telemetry_inbox'::regclass
  )
)
FROM pg_control_checkpoint() c;
"""


def pg_multixact_bytes(container: str, timeout: float = 20) -> int:
    try:
        proc = subprocess.run(
            ["docker", "exec", container, "sh", "-c", 'du -sb "${PGDATA:-/var/lib/postgresql/data}/pg_multixact"'],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("du_timeout") from error
    if proc.returncode != 0:
        raise RuntimeError("du_failed:rc=%d" % proc.returncode)
    first = proc.stdout.strip().split()
    if not first:
        raise RuntimeError("du_no_output")
    value = int(first[0])
    if value < 0:
        raise RuntimeError("du_invalid")
    return value


def empty_snapshot(observed_at: str) -> dict:
    return {
        "schema_version": 1,
        "observed_at": observed_at,
        "pg_multixact_bytes": None,
        "oldest_multi_xid": None,
        "next_multixact_id": None,
        "lag": None,
        "oldest_database": None,
        "oldest_datminmxid": None,
        "telemetry_inbox_relminmxid": None,
        "errors": [],
    }


def summarize(snapshot: dict) -> dict:
    return {key: snapshot.get(key) for key in (
        "pg_multixact_bytes", "oldest_multi_xid", "next_multixact_id", "lag",
        "oldest_database", "oldest_datminmxid", "telemetry_inbox_relminmxid", "errors",
    )}


def collect_monitoring(container: str, observed_at: str | None = None) -> dict:
    at = observed_at or utc_now()
    snapshot = empty_snapshot(at)
    errors: list[str] = []
    try:
        data = run_psql_json(container, "powersystem", MONITORING_SQL, timeout=20)
        oldest = int(data["oldest_multi_xid"])
        next_id = int(data["next_multixact_id"])
        if oldest <= 0 or next_id <= 0 or next_id < oldest:
            raise RuntimeError("invalid_multixact_bounds")
        databases = data.get("databases") or []
        if not isinstance(databases, list) or not databases:
            raise RuntimeError("database_list_empty")
        holder = min(databases, key=lambda item: (int(item["datminmxid"]), str(item["datname"])))
        inbox_relminmxid = data.get("inbox_relminmxid")
        snapshot.update({
            "oldest_multi_xid": oldest,
            "next_multixact_id": next_id,
            "lag": next_id - oldest,
            "oldest_database": str(holder["datname"]),
            "oldest_datminmxid": int(holder["datminmxid"]),
            "telemetry_inbox_relminmxid": None if inbox_relminmxid is None else int(inbox_relminmxid),
        })
    except Exception as error:  # bounded error text, never raw SQL output
        errors.append("psql:" + type(error).__name__ + ":" + str(error)[:120])
    try:
        snapshot["pg_multixact_bytes"] = pg_multixact_bytes(container)
    except Exception as error:
        errors.append("du:" + type(error).__name__ + ":" + str(error)[:120])
    if errors:
        snapshot = empty_snapshot(at)
        snapshot["errors"] = errors
    return snapshot


def atomic_write_json(path: pathlib.Path, payload: dict, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise
