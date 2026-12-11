#!/usr/bin/env python3
"""Bounded online generated retention and separately locked offline tools."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sqlite3
import sys
import time
import stat as stat_module
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _connect(path: str, readonly: bool = False) -> sqlite3.Connection:
    if _path_component_violation(path) or not Path(path).is_file():
        raise RuntimeError("ledger must be an existing regular file without redirected ancestors")
    uri = Path(path).resolve().as_uri() + ("?mode=ro" if readonly else "?mode=rw")
    return sqlite3.connect(uri, uri=True, timeout=2.0, isolation_level=None)


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _path_component_violation(path: str) -> str | None:
    for candidate in [Path(path), *Path(path).parents]:
        try:
            info = os.lstat(candidate)
        except OSError:
            continue
        if stat_module.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            return str(candidate)
    return None


def _cutoff_ms(days: int, now: float | None) -> int:
    current = time.time() if now is None else now
    return int((current - days * 86400) * 1000)


INDEX = "generated_retention_idx"
CURSOR = "capacity_generated_cursor"

# Offline preparation is deliberately separate from the online 0.2 s batch
# budget. These limits are explicit and validated; callers may lower them but
# may not exceed the maxima.
OFFLINE_PLAN_BUDGET_SECONDS = 300.0
OFFLINE_PLAN_BUDGET_MAX_SECONDS = 900.0
OFFLINE_INDEX_BUDGET_SECONDS = 1800.0
OFFLINE_INDEX_BUDGET_MAX_SECONDS = 7200.0
STOP_EVIDENCE_MAX_AGE_SECONDS = 900.0
STOP_EVIDENCE_MAX_BYTES = 64 * 1024
PLAN_TTL_SECONDS = 900.0
PLAN_MAX_BYTES = 1024 * 1024
SPACE_MARGIN_MIN_BYTES = 64 * 1024 * 1024
# Conservative upper bound for simulator device_id values; used only for a
# space estimate, never for payload inspection.
INDEX_KEY_BYTES = 128


class OfflinePreparationError(RuntimeError):
    """A bounded, machine-readable refusal for offline preparation."""

    def __init__(self, reason: str, **payload: Any):
        super().__init__(reason)
        self.reason = reason
        self.payload = payload


def _canonical_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()


def _is_reparse(info: os.stat_result) -> bool:
    attributes = int(getattr(info, "st_file_attributes", 0))
    return bool(attributes & getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _final_redirect(path: str | Path) -> bool:
    try:
        info = os.lstat(str(path))
    except OSError:
        return False
    return stat_module.S_ISLNK(info.st_mode) or _is_reparse(info)


def _same_path(left: str | Path, right: str | Path) -> bool:
    try:
        return os.path.normcase(os.path.realpath(str(left))) == os.path.normcase(
            os.path.realpath(str(right)))
    except OSError:
        return False


def _sidecar_identity(path: str | Path, suffix: str) -> dict[str, int] | None:
    try:
        info = os.stat(str(path) + suffix, follow_symlinks=False)
    except OSError:
        return None
    return {"size": int(info.st_size), "mtime_ns": int(info.st_mtime_ns)}


def _identity(path: str | Path) -> dict[str, Any] | None:
    try:
        info = os.stat(str(path), follow_symlinks=False)
    except OSError:
        return None
    return {
        "path": os.path.realpath(str(path)),
        "device": int(info.st_dev),
        "inode": int(info.st_ino),
        "size": int(info.st_size),
        "mtime_ns": int(info.st_mtime_ns),
        # WAL sidecars are reported for evidence only; the fixed stop-evidence
        # schema still binds the main database fields above.
        "wal": _sidecar_identity(path, "-wal"),
        "shm": _sidecar_identity(path, "-shm"),
    }


def _identity_mismatch(expected: dict[str, Any], actual: dict[str, Any]) -> str | None:
    for key in ("path", "device", "inode", "size", "mtime_ns"):
        if key == "path":
            if not _same_path(str(expected.get(key) or ""), str(actual.get(key) or "")):
                return key
        elif expected.get(key) != actual.get(key):
            return key
    return None


def _read_bytes_nofollow(path: str | Path, max_bytes: int, label: str) -> tuple[bytes, os.stat_result]:
    text = str(path)
    if _final_redirect(text):
        raise OfflinePreparationError(f"{label}_redirected")
    try:
        descriptor = os.open(text, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise OfflinePreparationError(f"{label}_unreadable", detail=str(exc)) from exc
    try:
        info = os.fstat(descriptor)
        if not stat_module.S_ISREG(info.st_mode) or _is_reparse(info):
            raise OfflinePreparationError(f"{label}_redirected")
        if int(info.st_size) > max_bytes:
            raise OfflinePreparationError(f"{label}_too_large")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(descriptor, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise OfflinePreparationError(f"{label}_too_large")
        return data, info
    except OSError as exc:
        raise OfflinePreparationError(f"{label}_unreadable", detail=str(exc)) from exc
    finally:
        os.close(descriptor)


def _read_json_secure(path: str | Path, max_bytes: int, label: str) -> tuple[dict[str, Any], str, os.stat_result]:
    data, info = _read_bytes_nofollow(path, max_bytes, label)
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise OfflinePreparationError(f"{label}_unreadable", detail=str(exc)) from exc
    if not isinstance(value, dict):
        raise OfflinePreparationError(f"{label}_schema_invalid")
    return value, hashlib.sha256(data).hexdigest(), info


def _write_json_exclusive(path: str | Path, payload: dict[str, Any], label: str) -> None:
    target = Path(str(path))
    parent = target.parent
    if not parent.is_dir():
        raise OfflinePreparationError(f"{label}_parent_missing")
    if _final_redirect(target):
        raise OfflinePreparationError(f"{label}_redirected")
    data = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        descriptor = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_WRONLY
                             | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError as exc:
        raise OfflinePreparationError(f"{label}_exists") from exc
    except OSError as exc:
        raise OfflinePreparationError(f"{label}_unwritable", detail=str(exc)) from exc
    try:
        offset = 0
        while offset < len(data):
            written = os.write(descriptor, data[offset:])
            offset += written
        os.fsync(descriptor)
    except OSError as exc:
        try:
            target.unlink()
        except OSError:
            pass
        raise OfflinePreparationError(f"{label}_unwritable", detail=str(exc)) from exc
    finally:
        os.close(descriptor)


def _parse_epoch(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise OfflinePreparationError(f"{label}_invalid")
    if isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number):
            raise OfflinePreparationError(f"{label}_invalid")
        return number
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise OfflinePreparationError(f"{label}_invalid", detail=str(exc)) from exc
        if parsed.tzinfo is None:
            raise OfflinePreparationError(f"{label}_timestamp_without_timezone")
        return parsed.timestamp()
    raise OfflinePreparationError(f"{label}_invalid")


def _index_state(connection: sqlite3.Connection) -> dict[str, Any]:
    rows = connection.execute("PRAGMA index_list(generated)").fetchall()
    entry = next((row for row in rows if len(row) >= 3 and row[1] == INDEX), None)
    if entry is None:
        return {"present": False, "compatible": False, "columns": [],
                "unique": False, "partial": False, "has_where": False}
    columns = [str(row[2]) for row in connection.execute(f"PRAGMA index_info({INDEX})").fetchall()]
    unique = bool(entry[2])
    partial = bool(entry[4]) if len(entry) > 4 else False
    sql_row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (INDEX,)).fetchone()
    sql = str(sql_row[0]) if sql_row and sql_row[0] else ""
    has_where = " WHERE " in (" " + sql.upper() + " ")
    compatible = columns == ["ts_ms", "device_id", "seq"] and not unique and not partial and not has_where
    return {"present": True, "compatible": compatible, "columns": columns, "unique": unique,
            "partial": partial, "has_where": has_where, "sql": sql[:500]}


def _schema_state(connection: sqlite3.Connection) -> dict[str, Any]:
    tables = sorted(_tables(connection))
    complete = {"generated", "outbox", "meta"}.issubset(set(tables))
    columns = [str(row[1]) for row in connection.execute("PRAGMA table_info(generated)").fetchall()]
    required = {"device_id", "seq", "ts_ms", "payload", "fault_active"}
    return {"tables": tables, "complete": complete, "generated_columns": columns,
            "generated_complete": required.issubset(set(columns))}


def _generated_scale(connection: sqlite3.Connection) -> tuple[int, dict[str, Any]]:
    """Bounded scale estimate: MAX(rowid), never COUNT(*) or payload scans."""
    try:
        row = connection.execute("SELECT MAX(rowid) FROM generated").fetchone()
    except sqlite3.Error as exc:
        raise OfflinePreparationError("generated_scale_unavailable", detail=str(exc)) from exc
    upper = int(row[0]) if row and row[0] is not None else 0
    if upper < 0:
        upper = 0
    return upper, {"generated_rows_upper_bound": upper, "row_count_source": "max_rowid_upper_bound",
                   "row_count_exact": False, "upper_bound": True}


def _space_budget(rows_upper_bound: int) -> dict[str, int]:
    per_row = INDEX_KEY_BYTES + 8 + 8 + 8 + 16  # key, ts_ms, seq, rowid, page overhead
    index_bytes = (rows_upper_bound * per_row * 10 + 6) // 7  # ~70% B-tree fill
    temp_sort_bytes = index_bytes
    journal_bytes = index_bytes
    safety_margin = max(SPACE_MARGIN_MIN_BYTES, index_bytes // 10)
    required = index_bytes + temp_sort_bytes + journal_bytes + safety_margin
    return {
        "estimated_index_bytes": index_bytes,
        "estimated_temp_sort_bytes": temp_sort_bytes,
        "estimated_journal_or_wal_bytes": journal_bytes,
        "safety_margin_bytes": safety_margin,
        "required_free_bytes": required,
        "assumed_key_bytes": INDEX_KEY_BYTES,
    }


def _disk_free(db_path: str | Path) -> tuple[int, int]:
    try:
        usage = shutil.disk_usage(str(Path(str(db_path)).parent))
    except OSError as exc:
        raise OfflinePreparationError("disk_usage_unavailable", detail=str(exc)) from exc
    return int(usage.free), int(usage.total)


def _supplementary_evidence(reason: str) -> dict[str, Any]:
    return {
        "reason": reason,
        "read_only_commands": [
            "sqlite3 <db> \"SELECT MAX(rowid) FROM generated;\"",
            "sqlite3 <db> \"PRAGMA page_count; PRAGMA page_size; PRAGMA freelist_count; PRAGMA auto_vacuum;\"",
            "sqlite3 <db> \"SELECT name,sql FROM sqlite_master WHERE type='index' AND tbl_name='generated';\"",
        ],
        "note": ("Read-only only. Do not run unbounded COUNT(*) or payload scans. "
                 "Give the results to the lead to confirm scale/space before a new plan."),
    }


def _stop_evidence(path: str | Path | None, now: float,
                   db_identity: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {"provided": path is not None, "valid": False, "reason": None}
    if path is None:
        result["reason"] = "stop_evidence_missing"
        return result
    try:
        payload, digest, _ = _read_json_secure(path, STOP_EVIDENCE_MAX_BYTES, "stop_evidence")
    except OfflinePreparationError as exc:
        result["reason"] = exc.reason
        result["detail"] = exc.payload.get("detail")
        return result
    result["path"] = os.path.realpath(str(path))
    result["sha256"] = digest

    def invalid(reason: str) -> dict[str, Any]:
        result["reason"] = reason
        return result

    if payload.get("schema_version") != 1:
        return invalid("stop_evidence_schema_invalid")
    if payload.get("kind") != "simulator_stop_evidence":
        return invalid("stop_evidence_kind_invalid")
    if payload.get("simulator_running") is not False:
        return invalid("stop_evidence_simulator_running")
    container_id = payload.get("container_id")
    if (not isinstance(container_id, str) or not 6 <= len(container_id) <= 128
            or any(character not in "0123456789abcdefABCDEF" for character in container_id)):
        return invalid("stop_evidence_container_id_invalid")
    state = str(payload.get("container_state") or "").lower()
    if state not in {"exited", "stopped"}:
        return invalid("stop_evidence_container_not_exited")
    collector = payload.get("collector")
    if not isinstance(collector, str) or not collector.strip() or len(collector) > 128:
        return invalid("stop_evidence_collector_invalid")
    writer_result = str(payload.get("writer_check_result") or "").lower()
    if writer_result != "no_writer":
        return invalid("stop_evidence_writer_check_result_invalid")
    writer_method = payload.get("writer_check_method")
    if not isinstance(writer_method, str) or not writer_method.strip() or len(writer_method) > 512:
        return invalid("stop_evidence_writer_check_method_invalid")
    try:
        observed_at = _parse_epoch(payload.get("observed_at"), "stop_evidence_observed_at")
        writer_checked_at = _parse_epoch(payload.get("writer_checked_at"),
                                         "stop_evidence_writer_checked_at")
    except OfflinePreparationError as exc:
        return invalid(exc.reason)
    observed_age = now - observed_at
    writer_age = now - writer_checked_at
    if observed_age < -60 or writer_age < -60:
        return invalid("stop_evidence_from_future")
    if observed_age > STOP_EVIDENCE_MAX_AGE_SECONDS:
        return invalid("stop_evidence_stale")
    if writer_age > STOP_EVIDENCE_MAX_AGE_SECONDS:
        return invalid("stop_evidence_writer_check_stale")
    if not isinstance(payload.get("db_path"), str) or not _same_path(
            payload["db_path"], db_identity["path"]):
        return invalid("stop_evidence_db_path_mismatch")
    for key in ("device", "inode", "size", "mtime_ns"):
        value = payload.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            return invalid("stop_evidence_identity_field_invalid")
        if value != db_identity[key]:
            return invalid("stop_evidence_identity_mismatch")
    result.update({
        "valid": True,
        "reason": None,
        "proof_note": ("JSON is the lead-supplied carrier of the external stop proof; this tool "
                       "verifies content binding and freshness, not the authenticity of the claim."),
        "container_id": container_id,
        "container_state": state,
        "collector": collector,
        "writer_check_result": writer_result,
        "writer_check_method": writer_method,
        "observed_at": int(observed_at),
        "observed_age_seconds": int(max(0.0, observed_age)),
        "writer_checked_at": int(writer_checked_at),
        "writer_age_seconds": int(max(0.0, writer_age)),
    })
    return result



class LedgerLease:
    """Cooperative lifetime lock used by the simulator and offline tools.

    Two gates are used: the managed marker file (protocol identity) and an
    exclusive lease file (cross-process exclusion). A stale lease after a hard
    crash fails closed and requires explicit operator verification.
    """
    def __init__(self, db_path: str | Path, *, create: bool = False, strict_protocol: bool = False):
        path = Path(str(db_path) + ".capacity-lock")
        lease_path = Path(str(db_path) + ".capacity-lease")
        if _path_component_violation(str(path)) or _path_component_violation(str(lease_path)):
            raise RuntimeError("managed simulator lock is missing or redirected; legacy stop verification required")
        if not create and not path.is_file():
            raise RuntimeError("managed simulator lock is missing or redirected; legacy stop verification required")
        self.file = None
        self.lease_path = lease_path
        self.lease_pid = None
        try:
            lease_fd = os.open(lease_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError as exc:
            raise RuntimeError("simulator lease is held by another process") from exc
        try:
            os.write(lease_fd, str(os.getpid()).encode("ascii"))
            os.fsync(lease_fd)
        finally:
            os.close(lease_fd)
        self.lease_pid = str(os.getpid())
        descriptor = os.open(path, os.O_RDWR | (os.O_CREAT if create else 0) | getattr(os, "O_NOFOLLOW", 0), 0o600)
        handle = os.fdopen(descriptor, "r+b", buffering=0)
        try:
            if os.name == "nt":
                import msvcrt
                if os.fstat(descriptor).st_size == 0:
                    handle.write(b"1")
                handle.seek(0)
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            handle.seek(0)
            existing = handle.read(64)
            if strict_protocol and existing not in (b"", b"1"):
                raise RuntimeError("unknown simulator lock protocol; operator verification required")
            if not create and existing != b"1":
                raise RuntimeError("unknown simulator lock protocol")
            handle.seek(0)
            handle.write(b"1")
            handle.truncate(1)
            os.fsync(descriptor)
            self.file = handle
        except Exception as exc:
            handle.close()
            try:
                self.lease_path.unlink()
            except OSError:
                pass
            if isinstance(exc, RuntimeError) and "unknown simulator lock protocol" in str(exc):
                raise
            raise RuntimeError("simulator is running or its lock cannot be verified") from exc

    def close(self):
        if self.file is not None:
            self.file.close()
            self.file = None
        try:
            if self.lease_path.is_file() and self.lease_path.read_text(encoding="ascii") == str(self.lease_pid):
                self.lease_path.unlink()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def _limits(days: int, batch: int):
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in (days, batch)) or batch > 500:
        raise RuntimeError("days must be positive; batch must be between 1 and 500")


@contextmanager
def _bounded(connection, seconds=0.2):
    deadline = time.monotonic() + seconds
    connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    connection.execute("PRAGMA busy_timeout=100")
    try:
        yield
    finally:
        connection.set_progress_handler(None, 0)


def _check_index(connection):
    columns = [row[2] for row in connection.execute(f"PRAGMA index_info({INDEX})")]
    if columns != ["ts_ms", "device_id", "seq"]:
        raise RuntimeError("retention index missing/incompatible; explicit offline index preparation required")


def _candidate_page(connection: sqlite3.Connection, cutoff: int, limit: int, cursor=None) -> list[dict[str, int | str]]:
    _check_index(connection)
    cursor = cursor or [-9223372036854775808, "", -1]
    rows = connection.execute(
        f"""SELECT device_id,seq,ts_ms FROM generated INDEXED BY {INDEX}
           WHERE ts_ms < ? AND (ts_ms,device_id,seq) > (?,?,?)
           ORDER BY ts_ms,device_id,seq LIMIT ?""",
        (cutoff, *cursor, limit),
    ).fetchall()
    return [{"device_id": str(row[0]), "seq": int(row[1]), "ts_ms": int(row[2])} for row in rows]


def _day(ts_ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime((ts_ms / 1000) + 8 * 3600))


def _audit_rows(connection: sqlite3.Connection, rows: list[dict[str, int | str]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], list[dict[str, int | str]]] = {}
    for row in rows:
        grouped.setdefault((str(row["device_id"]), _day(int(row["ts_ms"]))), []).append(row)
    output: list[dict[str, Any]] = []
    for (device, day), items in grouped.items():
        material = "|".join(f"{item['device_id']}:{item['seq']}:{item['ts_ms']}" for item in sorted(items, key=lambda x: int(x["seq"])))
        output.append({
            "run_id": "legacy",
            "device_id": device,
            "bjt_day": day,
            "count": len(items),
            "min_seq": min(int(item["seq"]) for item in items),
            "max_seq": max(int(item["seq"]) for item in items),
            "min_ts_ms": min(int(item["ts_ms"]) for item in items),
            "max_ts_ms": max(int(item["ts_ms"]) for item in items),
            "identity_digest": hashlib.sha256(material.encode("utf-8")).hexdigest(),
        })
    return output


def report(db_path: str, *, days: int = 7, now: float | None = None, batch: int = 500, state_dir: str | None = None) -> dict[str, Any]:
    _limits(days, batch)
    connection = _connect(db_path, readonly=True)
    try:
        if "generated" not in _tables(connection) or "outbox" not in _tables(connection) or "meta" not in _tables(connection):
            raise RuntimeError("simulator ledger schema is incomplete")
        with _bounded(connection):
            scanned = _candidate_page(connection, _cutoff_ms(days, now), batch)
            rows = [row for row in scanned if connection.execute("SELECT 1 FROM outbox WHERE device_id=? AND seq=?", (row["device_id"], row["seq"])).fetchone() is None]
            explain = [list(row) for row in connection.execute(f"EXPLAIN QUERY PLAN SELECT device_id,seq,ts_ms FROM generated INDEXED BY {INDEX} WHERE ts_ms < ? ORDER BY ts_ms,device_id,seq LIMIT ?", (_cutoff_ms(days, now), batch))]
        auto_vacuum = int(connection.execute("PRAGMA auto_vacuum").fetchone()[0])
        page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        return {
            "status": "planned" if rows else "no_candidates",
            "mode": "report",
            "days": days,
            "batch": batch,
            "candidate_count": len(rows),
            "candidates": rows,
            "candidate_sample": rows[:50],
            "audit_preview": _audit_rows(connection, rows),
            "auto_vacuum": auto_vacuum,
            "incremental_vacuum_available": auto_vacuum == 2,
            "page_count": page_count,
            "page_size": page_size,
            "needs_offline_rebuild": auto_vacuum != 2,
            "query_plan": explain,
            "state_dir": state_dir,
        }
    finally:
        connection.close()


def apply(db_path: str, *, days: int = 7, batch: int = 500, now: float | None = None,
          stopped: bool = False, expected_candidates: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if not stopped:
        raise RuntimeError("simulator must be stopped and confirmed before ledger cleanup")
    with LedgerLease(db_path):
        connection = _connect(db_path, readonly=False)
        try:
            return maintain_connection(connection, days=days, batch=batch, now=now,
                                       expected_candidates=expected_candidates)
        finally:
            connection.close()


def maintain_connection(connection, *, days=7, batch=500, now=None, expected_candidates=None):
    """One bounded transaction. Caller owns the simulator's connection RLock."""
    _limits(days, batch)
    with _bounded(connection):
        tables = _tables(connection)
        if "generated" not in tables or "outbox" not in tables or "meta" not in tables:
            raise RuntimeError("simulator ledger schema is incomplete")
        _check_index(connection)
        connection.execute("""CREATE TABLE IF NOT EXISTS ledger_retention_audit(
            at REAL NOT NULL, run_id TEXT, device_id TEXT, bjt_day TEXT, count INTEGER,
            min_seq INTEGER, max_seq INTEGER, min_ts_ms INTEGER, max_ts_ms INTEGER, identity_digest TEXT)""")
        connection.execute("BEGIN IMMEDIATE")
        try:
            prior = connection.execute("SELECT value FROM meta WHERE key=?", (CURSOR,)).fetchone()
            try:
                cursor = json.loads(prior[0]) if prior else None
                if cursor is not None and (not isinstance(cursor, list) or len(cursor) != 3
                    or type(cursor[0]) is not int or not isinstance(cursor[1], str)
                    or type(cursor[2]) is not int or len(cursor[1]) > 256):
                    raise ValueError("invalid tuple")
            except (ValueError, TypeError) as exc:
                raise RuntimeError("invalid persisted retention cursor; manual review required") from exc
            scanned = _candidate_page(connection, _cutoff_ms(days, now), batch, cursor)
            if not scanned:
                connection.execute("DELETE FROM meta WHERE key=?", (CURSOR,))
                connection.execute("COMMIT")
                return {"status": "no_candidates", "deleted": 0}
            last = scanned[-1]
            connection.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (CURSOR, json.dumps([last["ts_ms"], last["device_id"], last["seq"]])))
            rows = [row for row in scanned if connection.execute("SELECT 1 FROM outbox WHERE device_id=? AND seq=?", (row["device_id"], row["seq"])).fetchone() is None]
            if expected_candidates is not None:
                expected = sorted((str(item.get("device_id")), int(item.get("seq")),
                                   int(item.get("ts_ms"))) for item in expected_candidates
                                  if isinstance(item, dict))
                actual = sorted((str(row["device_id"]), int(row["seq"]), int(row["ts_ms"])) for row in rows)
                if expected != actual:
                    raise RuntimeError("confirmed simulator candidate list changed")
            devices = sorted({str(row["device_id"]) for row in rows})
            for device in devices:
                row = connection.execute("SELECT MAX(seq) FROM generated WHERE device_id=?", (device,)).fetchone()
                pending_max = connection.execute("SELECT MAX(seq) FROM outbox WHERE device_id=?", (device,)).fetchone()[0]
                maximum = max(int(row[0]) if row and row[0] is not None else -1, int(pending_max) if pending_max is not None else -1)
                key = "seq_watermark:" + device
                current = connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                watermark = max(int(current[0]), maximum + 1) if current else max(1, maximum + 1)
                connection.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, str(watermark)))
            # Run identity is read from each row, not the current process run.
            grouped = {}
            for row in rows:
                payload = connection.execute("SELECT substr(payload,1,16385) FROM generated WHERE device_id=? AND seq=?", (row["device_id"], row["seq"])).fetchone()[0]
                try:
                    parsed = json.loads(payload) if len(payload) <= 16384 else {}
                    run_id = parsed.get("run_id", "legacy_unavailable") if isinstance(parsed, dict) else "legacy_unavailable"
                    if not isinstance(run_id, str) or len(run_id) > 128:
                        run_id = "legacy_unavailable"
                except (ValueError, TypeError):
                    run_id = "legacy_unavailable"
                grouped.setdefault(run_id, []).append(row)
            audits = []
            for run_id, items in grouped.items():
                for event in _audit_rows(connection, items):
                    event["run_id"] = run_id
                    audits.append(event)
            for event in audits:
                connection.execute(
                    "INSERT INTO ledger_retention_audit(at,run_id,device_id,bjt_day,count,min_seq,max_seq,min_ts_ms,max_ts_ms,identity_digest) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (time.time(), event["run_id"], event["device_id"], event["bjt_day"], event["count"], event["min_seq"], event["max_seq"], event["min_ts_ms"], event["max_ts_ms"], event["identity_digest"]),
                )
            for row in rows:
                connection.execute("DELETE FROM generated WHERE device_id=? AND seq=? AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.device_id=generated.device_id AND o.seq=generated.seq)", (row["device_id"], row["seq"]))
            # Keep a compact cumulative counter even as detailed audit batches
            # age out. No payload, and no sequence watermark is ever aged out.
            total = connection.execute("SELECT value FROM meta WHERE key='capacity_generated_total_deleted'").fetchone()
            connection.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('capacity_generated_total_deleted',?)", (str((int(total[0]) if total else 0) + len(rows)),))
            connection.execute("DELETE FROM ledger_retention_audit WHERE at < ?", (time.time() - 365 * 86400,))
            connection.execute("DELETE FROM ledger_retention_audit WHERE rowid NOT IN (SELECT rowid FROM ledger_retention_audit ORDER BY at DESC LIMIT 1000)")
            connection.execute("COMMIT")
        except Exception:
            connection.set_progress_handler(None, 0)
            connection.execute("ROLLBACK")
            raise
        auto_vacuum = int(connection.execute("PRAGMA auto_vacuum").fetchone()[0])
        # DELETE creates reusable pages; no online whole-file rewrite/checkpoint.
        return {
            "status": "applied",
            "deleted": len(rows),
            "scanned": len(scanned),
            "page_full": len(scanned) == batch,
            "audit_rows": len(audits),
            "watermarks": {device: int(connection.execute("SELECT value FROM meta WHERE key=?", ("seq_watermark:" + device,)).fetchone()[0]) for device in devices},
            "auto_vacuum": auto_vacuum,
        }


def _validated_seconds(value: Any, default: float, maximum: float, reason: str) -> float:
    if value is None:
        value = default
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or value <= 0 or value > maximum):
        raise OfflinePreparationError(reason)
    return float(value)


def _schema_matches(planned: dict[str, Any], live: dict[str, Any]) -> bool:
    keys = ("tables", "complete", "generated_columns", "generated_complete")
    return all(planned.get(key) == live.get(key) for key in keys)


def _index_matches(planned: dict[str, Any], live: dict[str, Any]) -> bool:
    keys = ("present", "compatible", "columns", "unique", "partial", "has_where", "sql")
    return all(planned.get(key) == live.get(key) for key in keys)


def _lock_reason(message: str) -> str:
    text = message.lower()
    if "lease is held" in text:
        return "simulator_lease_held_or_residual"
    if "unknown simulator lock protocol" in text:
        return "unknown_lock_protocol"
    if "missing or redirected" in text:
        return "lock_path_redirected"
    return "lock_unavailable"


def _apply_refused(reason: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"status": "refused", "reason": reason}
    payload.update(extra)
    return payload


def _preparation_plan(db_path: str | Path, *, stop_evidence_path: str | Path | None = None,
                      plan_budget_seconds: float | None = None,
                      now: float | None = None) -> dict[str, Any]:
    """Read-only offline preparation plan. Never creates a lock, index or DB."""
    budget_seconds = _validated_seconds(plan_budget_seconds, OFFLINE_PLAN_BUDGET_SECONDS,
                                        OFFLINE_PLAN_BUDGET_MAX_SECONDS, "invalid_plan_budget")
    current = int(time.time()) if now is None else int(now)
    plan: dict[str, Any] = {
        "schema_version": 1,
        "kind": "simulator_offline_index_plan",
        "task": "DEV-20261206-CAP-R4-SIM",
        "created_at": current,
        "expires_at": current + int(PLAN_TTL_SECONDS),
        "status": "refused",
        "action": "refuse",
        "reason": None,
        "db": None,
        "db_state": None,
        "schema": None,
        "index": None,
        "scale": None,
        "budget": None,
        "space": None,
        "stop_evidence": None,
        "supplementary_evidence": None,
        "budget_seconds": int(budget_seconds),
        "index_budget_seconds_default": int(OFFLINE_INDEX_BUDGET_SECONDS),
        "index_budget_seconds_max": int(OFFLINE_INDEX_BUDGET_MAX_SECONDS),
    }

    def finish() -> dict[str, Any]:
        plan["plan_id"] = _canonical_digest({key: value for key, value in plan.items()
                                             if key != "plan_id"})
        return plan

    def refuse(reason: str, detail: Any = None, *, supplement: bool = False) -> dict[str, Any]:
        plan["status"] = "refused"
        plan["action"] = "refuse"
        plan["reason"] = reason
        if detail not in (None, ""):
            plan["detail"] = str(detail)[:300]
        if supplement:
            plan["supplementary_evidence"] = _supplementary_evidence(reason)
        return finish()

    text = str(db_path)
    violation = _path_component_violation(text)
    if violation is not None:
        return refuse("db_path_redirected", violation)
    target = Path(text)
    if not target.exists():
        return refuse("db_missing")
    if not target.is_file():
        return refuse("db_not_regular")
    identity = _identity(text)
    if identity is None:
        return refuse("db_unreadable")
    plan["db"] = identity

    connection = None
    try:
        connection = _connect(text, readonly=True)
        with _bounded(connection, seconds=budget_seconds):
            schema = _schema_state(connection)
            plan["schema"] = schema
            if not schema["complete"]:
                return refuse("schema_incomplete")
            if not schema["generated_complete"]:
                return refuse("generated_schema_incompatible")
            index = _index_state(connection)
            plan["index"] = index
            if index["present"] and not index["compatible"]:
                return refuse("index_incompatible")
            plan["db_state"] = {
                "page_count": int(connection.execute("PRAGMA page_count").fetchone()[0]),
                "page_size": int(connection.execute("PRAGMA page_size").fetchone()[0]),
                "freelist_count": int(connection.execute("PRAGMA freelist_count").fetchone()[0]),
                "auto_vacuum": int(connection.execute("PRAGMA auto_vacuum").fetchone()[0]),
                "journal_mode": str(connection.execute("PRAGMA journal_mode").fetchone()[0]),
            }
            rows, scale = _generated_scale(connection)
            plan["scale"] = scale
    except OfflinePreparationError as exc:
        return refuse(exc.reason, exc.payload.get("detail"),
                      supplement=exc.reason in {"generated_scale_unavailable"})
    except sqlite3.Error as exc:
        interrupted = "interrupt" in str(exc).lower()
        reason = "plan_budget_exhausted" if interrupted else "db_unreadable"
        return refuse(reason, exc, supplement=interrupted)
    except (OSError, RuntimeError) as exc:
        return refuse("db_unreadable", exc)
    finally:
        if connection is not None:
            connection.close()

    budget = _space_budget(rows)
    plan["budget"] = budget
    try:
        free, total = _disk_free(text)
    except OfflinePreparationError as exc:
        return refuse(exc.reason, exc.payload.get("detail"), supplement=True)
    plan["space"] = {
        "free_bytes": free,
        "total_bytes": total,
        "required_free_bytes": budget["required_free_bytes"],
        "sufficient": free >= budget["required_free_bytes"],
    }
    evidence = _stop_evidence(stop_evidence_path, current, identity)
    plan["stop_evidence"] = evidence

    if index["present"] and index["compatible"]:
        plan["status"] = "no_change"
        plan["action"] = "noop"
        plan["reason"] = None
    elif free < budget["required_free_bytes"]:
        return refuse("insufficient_space",
                      f"free={free} required={budget['required_free_bytes']}", supplement=True)
    elif not evidence["valid"]:
        return refuse(str(evidence["reason"]))
    else:
        plan["status"] = "planned"
        plan["action"] = "create_index"
        plan["reason"] = None
    return finish()


def prepare_index_plan(db_path: str | Path, *, stop_evidence_path: str | Path | None = None,
                       plan_budget_seconds: float | None = None, now: float | None = None,
                       plan_out: str | Path | None = None) -> dict[str, Any]:
    """Read-only entry: print or write a plan, never mutate the ledger."""
    plan = _preparation_plan(db_path, stop_evidence_path=stop_evidence_path,
                             plan_budget_seconds=plan_budget_seconds, now=now)
    if plan_out is not None:
        try:
            _write_json_exclusive(plan_out, plan, "plan_out")
        except OfflinePreparationError as exc:
            plan["status"] = "refused"
            plan["action"] = "refuse"
            plan["reason"] = exc.reason
            plan["detail"] = str(exc.payload.get("detail") or "")[:300]
            plan["plan_id"] = _canonical_digest({key: value for key, value in plan.items()
                                                 if key != "plan_id"})
    return plan


def prepare_index_apply(db_path: str | Path, *, stopped: bool = False,
                        stop_evidence_path: str | Path | None = None,
                        plan_file: str | Path | None = None,
                        confirm_plan: str | None = None,
                        index_budget_seconds: float | None = None,
                        now: float | None = None) -> dict[str, Any]:
    """Execute a previously approved plan under the managed offline lease."""
    current = int(time.time()) if now is None else int(now)
    if not stopped:
        return _apply_refused("confirm_stopped_required")
    if plan_file is None:
        return _apply_refused("plan_file_required")
    if not confirm_plan:
        return _apply_refused("confirm_plan_required")
    try:
        plan, _, _ = _read_json_secure(plan_file, PLAN_MAX_BYTES, "plan_file")
    except OfflinePreparationError as exc:
        return _apply_refused(exc.reason, detail=exc.payload.get("detail"))
    if plan.get("schema_version") != 1 or plan.get("kind") != "simulator_offline_index_plan":
        return _apply_refused("plan_schema_invalid")
    stored = plan.get("plan_id")
    if not isinstance(stored, str) or not stored:
        return _apply_refused("plan_schema_invalid")
    computed = _canonical_digest({key: value for key, value in plan.items() if key != "plan_id"})
    if computed != stored:
        return _apply_refused("plan_id_mismatch")
    if confirm_plan != stored:
        return _apply_refused("confirm_plan_mismatch")
    if (plan.get("status") not in {"planned", "no_change"}
            or plan.get("action") not in {"create_index", "noop"}):
        return _apply_refused("plan_not_approved", plan_reason=plan.get("reason"))
    try:
        created_at = int(plan.get("created_at"))
        expires_at = int(plan.get("expires_at"))
    except (TypeError, ValueError):
        return _apply_refused("plan_schema_invalid")
    if current > expires_at:
        return _apply_refused("plan_expired")
    if current + 60 < created_at:
        return _apply_refused("plan_from_future")
    planned_db = plan.get("db") if isinstance(plan.get("db"), dict) else {}
    if not _same_path(str(db_path), str(planned_db.get("path") or "")):
        return _apply_refused("plan_db_mismatch")
    if _path_component_violation(str(db_path)) is not None:
        return _apply_refused("db_path_redirected")
    live = _identity(str(db_path))
    if live is None:
        return _apply_refused("db_unavailable")
    mismatch = _identity_mismatch(planned_db, live)
    if mismatch is not None:
        return _apply_refused("db_identity_changed", field=mismatch)
    if not _same_path(str(db_path), str(live["path"])):
        return _apply_refused("plan_db_mismatch")

    connection = None
    try:
        connection = _connect(str(db_path), readonly=True)
        with _bounded(connection, seconds=min(OFFLINE_PLAN_BUDGET_SECONDS, 60.0)):
            live_schema = _schema_state(connection)
            live_index = _index_state(connection)
    except (sqlite3.Error, OSError, RuntimeError) as exc:
        return _apply_refused("db_unreadable", detail=str(exc)[:300])
    finally:
        if connection is not None:
            connection.close()

    planned_schema = plan.get("schema") if isinstance(plan.get("schema"), dict) else {}
    planned_index = plan.get("index") if isinstance(plan.get("index"), dict) else {}
    if not _schema_matches(planned_schema, live_schema):
        return _apply_refused("schema_changed")
    if not _index_matches(planned_index, live_index):
        return _apply_refused("index_state_changed")
    if plan.get("action") == "noop":
        if not live_index.get("compatible"):
            return _apply_refused("index_state_changed")
        return {"status": "no_change", "plan_id": stored, "index": INDEX,
                "index_state": live_index, "identity": live,
                "message": "retention index already compatible"}
    if live_index.get("present") and not live_index.get("compatible"):
        return _apply_refused("index_incompatible")
    if live_index.get("present") and live_index.get("compatible"):
        return {"status": "no_change", "plan_id": stored, "index": INDEX,
                "index_state": live_index, "identity": live,
                "message": "retention index became compatible before apply"}

    try:
        free, _ = _disk_free(str(db_path))
    except OfflinePreparationError as exc:
        return _apply_refused(exc.reason, detail=exc.payload.get("detail"))
    planned_budget = plan.get("budget") if isinstance(plan.get("budget"), dict) else {}
    required = int(planned_budget.get("required_free_bytes") or 0)
    if required <= 0 or free < required:
        return _apply_refused("insufficient_space", free_bytes=free,
                              required_free_bytes=required,
                              supplementary_evidence=_supplementary_evidence("insufficient_space"))

    if stop_evidence_path is None:
        return _apply_refused("stop_evidence_missing")
    evidence = _stop_evidence(stop_evidence_path, current, live)
    if not evidence["valid"]:
        return _apply_refused(str(evidence["reason"]), detail=evidence.get("detail"))
    planned_evidence = plan.get("stop_evidence") if isinstance(plan.get("stop_evidence"), dict) else {}
    if evidence.get("sha256") != planned_evidence.get("sha256"):
        return _apply_refused("stop_evidence_changed")
    if evidence.get("path") != planned_evidence.get("path"):
        return _apply_refused("stop_evidence_path_changed")

    try:
        budget_seconds = _validated_seconds(index_budget_seconds, OFFLINE_INDEX_BUDGET_SECONDS,
                                            OFFLINE_INDEX_BUDGET_MAX_SECONDS,
                                            "invalid_index_budget")
    except OfflinePreparationError as exc:
        return _apply_refused(exc.reason)

    try:
        lease = LedgerLease(str(db_path), create=True, strict_protocol=True)
    except RuntimeError as exc:
        return _apply_refused(_lock_reason(str(exc)), detail=str(exc)[:300])

    connection = None
    started = time.monotonic()
    try:
        connection = _connect(str(db_path), readonly=False)
        state = _index_state(connection)
        if state["present"] and not state["compatible"]:
            return _apply_refused("index_incompatible")
        if state["present"] and state["compatible"]:
            return {"status": "no_change", "plan_id": stored, "index": INDEX,
                    "index_state": state, "identity": live,
                    "message": "retention index became compatible under lease"}
        with _bounded(connection, seconds=budget_seconds):
            connection.execute("BEGIN IMMEDIATE")
            try:
                state = _index_state(connection)
                if state["present"] and not state["compatible"]:
                    raise OfflinePreparationError("index_incompatible")
                if state["present"] and state["compatible"]:
                    connection.execute("COMMIT")
                    return {"status": "no_change", "plan_id": stored, "index": INDEX,
                            "index_state": state, "identity": live,
                            "message": "retention index already compatible in transaction"}
                connection.execute(f"CREATE INDEX IF NOT EXISTS {INDEX} ON generated(ts_ms,device_id,seq)")
                _check_index(connection)
                connection.execute("COMMIT")
            except Exception as exc:
                connection.set_progress_handler(None, 0)
                rollback_ok = True
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error as rollback_error:
                    rollback_ok = "no transaction is active" in str(rollback_error).lower()
                index_after = _index_state(connection)
                if isinstance(exc, OfflinePreparationError):
                    reason = exc.reason
                elif "interrupt" in str(exc).lower():
                    reason = "index_budget_exhausted"
                else:
                    reason = "index_creation_failed"
                return {"status": "rolled_back", "reason": reason,
                        "detail": str(exc)[:300], "plan_id": stored,
                        "rollback_ok": rollback_ok,
                        "identity_before": live,
                        "identity_after": _identity(str(db_path)),
                        "index_state": index_after,
                        "duration_seconds": round(time.monotonic() - started, 3)}
        index_after = _index_state(connection)
        return {"status": "index_ready", "plan_id": stored, "index": INDEX,
                "index_state": index_after, "identity_before": live,
                "identity_after": _identity(str(db_path)),
                "budget": planned_budget, "space_free_bytes": free,
                "index_budget_seconds": budget_seconds,
                "duration_seconds": round(time.monotonic() - started, 3)}
    except (sqlite3.Error, OSError, RuntimeError) as exc:
        return _apply_refused("index_creation_failed", detail=str(exc)[:300])
    finally:
        if connection is not None:
            connection.close()
        lease.close()


def prepare_index(db_path: str, *, stopped=False):
    if not stopped:
        raise RuntimeError("index preparation requires a stopped managed simulator")
    with LedgerLease(db_path):
        connection = _connect(db_path)
        try:
            if not {"generated", "outbox", "meta"}.issubset(_tables(connection)):
                raise RuntimeError("simulator ledger schema is incomplete")
            with _bounded(connection, seconds=30):
                connection.execute("BEGIN IMMEDIATE")
                try:
                    connection.execute(f"CREATE INDEX IF NOT EXISTS {INDEX} ON generated(ts_ms,device_id,seq)")
                    _check_index(connection)
                    connection.execute("COMMIT")
                except Exception:
                    connection.set_progress_handler(None, 0)
                    connection.execute("ROLLBACK")
                    raise
            return {"status": "index_ready", "index": INDEX}
        finally:
            connection.close()


def offline_compact(source: str, destination: str, *, stopped: bool = False) -> dict[str, Any]:
    if not stopped:
        raise RuntimeError("offline compaction requires a stopped simulator")
    with LedgerLease(source):
        return _offline_compact(source, destination)


def _offline_compact(source, destination):
    source_path, destination_path = Path(source), Path(destination)
    if not source_path.exists() or not source_path.is_file() or source_path.is_symlink():
        raise RuntimeError("source must be an existing regular non-symlink file")
    if _path_component_violation(str(source_path)) is not None:
        raise RuntimeError("source has symlink/junction/reparse ancestor")
    if _path_component_violation(str(destination_path)) is not None:
        raise RuntimeError("destination has symlink/junction/reparse ancestor")
    if destination_path.exists() or destination_path.resolve() == source_path.resolve():
        raise RuntimeError("destination must be a new path")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(destination_path.parent).free
    if free < 2 * source_path.stat().st_size + 16 * 1024 * 1024:
        raise RuntimeError("insufficient space for offline compaction copy")
    source_connection = _connect(source, readonly=True)
    descriptor = os.open(destination_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(descriptor)
    destination_connection = sqlite3.connect(destination_path)
    deadline = time.monotonic() + 30
    def progress(*_):
        if time.monotonic() >= deadline:
            raise RuntimeError("offline copy exceeded 30 second round budget; source retained")
    destination_connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    try:
        source_connection.backup(destination_connection, pages=128, progress=progress, sleep=0.01)
        destination_connection.execute("VACUUM")
        integrity = destination_connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError("offline copy integrity check failed")
    except Exception:
        source_connection.close()
        destination_connection.close()
        destination_path.unlink(missing_ok=True)
        raise
    else:
        source_connection.close()
        destination_connection.close()
    return {"status": "ok" if integrity == "ok" else "integrity_failed", "source_bytes": source_path.stat().st_size, "destination_bytes": destination_path.stat().st_size, "integrity": integrity}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="bounded simulator ledger maintenance")
    parser.add_argument("command", choices=("report", "plan", "apply", "offline-compact", "prepare-index"))
    parser.add_argument("--db", required=True)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--batch", type=int, default=500)
    parser.add_argument("--state-dir")
    parser.add_argument("--confirm-stopped", action="store_true")
    parser.add_argument("--destination")
    parser.add_argument("--stop-evidence")
    parser.add_argument("--plan-out")
    parser.add_argument("--plan-file")
    parser.add_argument("--confirm-plan")
    parser.add_argument("--apply", action="store_true",
                        help="execute a previously written prepare-index plan")
    parser.add_argument("--plan-budget-seconds", type=float)
    parser.add_argument("--index-budget-seconds", type=float)
    args = parser.parse_args(argv)
    try:
        if args.command in ("report", "plan"):
            payload = report(args.db, days=args.days, batch=args.batch, state_dir=args.state_dir)
        elif args.command == "apply":
            payload = apply(args.db, days=args.days, batch=args.batch, stopped=args.confirm_stopped)
        elif args.command == "prepare-index":
            if args.apply:
                payload = prepare_index_apply(
                    args.db, stopped=args.confirm_stopped,
                    stop_evidence_path=args.stop_evidence, plan_file=args.plan_file,
                    confirm_plan=args.confirm_plan,
                    index_budget_seconds=args.index_budget_seconds)
            else:
                payload = prepare_index_plan(
                    args.db, stop_evidence_path=args.stop_evidence,
                    plan_budget_seconds=args.plan_budget_seconds, plan_out=args.plan_out)
        else:
            if not args.destination:
                raise RuntimeError("--destination is required")
            payload = offline_compact(args.db, args.destination, stopped=args.confirm_stopped)
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        if args.command == "prepare-index" and payload.get("status") in {
                "refused", "rolled_back", "error"}:
            return 2
        return 0
    except OfflinePreparationError as exc:
        payload = {"status": "refused", "reason": exc.reason}
        payload.update(exc.payload)
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return 2
    except (RuntimeError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
