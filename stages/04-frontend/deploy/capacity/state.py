#!/usr/bin/env python3
"""P1 bounded state, lock, sampling and audit support.

The state directory is the only place this module writes. It is intentionally
kept outside every resource root and is only used when a caller explicitly
selects it (P0 report/plan remains read-only).
"""

from __future__ import annotations

import json
import os
import time
from collections import deque
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from identity import _path_component_violation


STATE_JSON_LIMIT = 4 * 1024 * 1024
JOURNAL_LIMIT = 48 * 1024 * 1024


class StateError(RuntimeError):
    pass


class LockBusy(StateError):
    pass


def _mode(path: str, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError as exc:
        raise StateError(f"cannot set private mode on {path}: {exc}") from exc


def _secure_dir(path: str) -> None:
    violation = _path_component_violation(path)
    if violation is not None:
        raise StateError(f"state path contains symlink/junction/reparse: {violation}")
    os.makedirs(path, mode=0o700, exist_ok=True)
    _mode(path, 0o700)


class FileLock(AbstractContextManager):
    def __init__(self, path: str):
        self.path = path
        self.fd: int | None = None

    def __enter__(self) -> "FileLock":
        _secure_dir(str(Path(self.path).parent))
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, ImportError) as exc:
            os.close(self.fd)
            self.fd = None
            raise LockBusy(f"state lock busy: {self.path}") from exc
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)
            self.fd = None


@dataclass(frozen=True)
class Sample:
    at: float
    used_bytes: int | None
    free_bytes: int | None
    inode_used: int | None
    inode_total: int | None


def _sample_dict(snapshot: Any, at: float) -> dict[str, Any]:
    return {
        "at": float(at),
        "used_bytes": getattr(snapshot, "used_bytes", None),
        "free_bytes": getattr(snapshot, "free_bytes", None),
        "inode_used": getattr(snapshot, "inode_used", None),
        "inode_total": getattr(snapshot, "inode_total", None),
    }


class StateStore:
    def __init__(self, state_dir: str, *, audit_retention_seconds: int, audit_limit_bytes: int):
        self.dir = Path(state_dir)
        self.identity_path = self.dir / "identity.json"
        self.audit_retention_seconds = int(audit_retention_seconds)
        self.audit_limit_bytes = int(audit_limit_bytes)
        _secure_dir(str(self.dir))
        self.lock_path = self.dir / "capacity.lock"
        self.state_path = self.dir / "state.json"
        self.cursor_path = self.dir / "cursors.json"
        self.journal_path = self.dir / "apply-journal.json"
        self.audit_path = self.dir / "audit.ndjson"
        self.audit_dropped_path = self.dir / "audit-dropped.json"

    def lock(self) -> FileLock:
        return FileLock(str(self.lock_path))

    def _read_json(self, path: Path, default: Any, *, limit: int = STATE_JSON_LIMIT) -> Any:
        try:
            if path.is_symlink():
                raise StateError(f"state path is a symlink: {path}")
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                                 | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            return default
        except OSError as exc:
            raise StateError(f"cannot read state {path}: {exc}") from exc
        try:
            before = os.fstat(descriptor)
            if int(before.st_size) > limit:
                raise StateError(f"state file exceeds size limit: {path}")
            chunks = []
            total = 0
            while total <= limit:
                chunk = os.read(descriptor, min(65536, limit + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            if total > limit:
                raise StateError(f"state file exceeds size limit: {path}")
            after = os.fstat(descriptor)
            if int(after.st_size) != int(before.st_size) or int(after.st_mtime_ns) != int(before.st_mtime_ns):
                raise StateError(f"state file changed during read: {path}")
            text = b"".join(chunks).decode("utf-8")
        except UnicodeError as exc:
            raise StateError(f"state is not UTF-8: {path}") from exc
        finally:
            os.close(descriptor)
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise StateError(f"corrupt state {path}") from exc

    def _write_json(self, path: Path, value: Any, *, limit: int = STATE_JSON_LIMIT) -> None:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > limit:
            raise StateError("state write exceeds size limit")
        _secure_dir(str(self.dir))
        temporary = self.dir / (path.name + f".tmp-{os.getpid()}-{time.time_ns()}")
        try:
            with temporary.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            _mode(str(temporary), 0o600)
            os.replace(temporary, path)
            _mode(str(path), 0o600)
        finally:
            try:
                temporary.unlink()
            except OSError:
                pass

    def bind_identity(self, *, hostname: str, filesystem_id: str | None, capacity_root: str, policy_sha256: str) -> dict[str, Any]:
        identity = {"hostname": hostname, "filesystem_id": filesystem_id, "capacity_root": capacity_root, "policy_sha256": policy_sha256}
        existing = self._read_json(self.identity_path, None)
        if existing is not None and existing != identity:
            raise StateError("state identity/policy binding changed")
        self._write_json(self.identity_path, identity)
        return identity

    def _bind_state(self, state: dict[str, Any]) -> dict[str, Any]:
        existing = self._read_json(self.identity_path, None)
        if existing is not None:
            state.setdefault("_identity", existing)
            if state["_identity"] != existing:
                raise StateError("state content identity does not match state directory binding")
        return state

    def ttf_effective_status(self, status: str, growth: dict[str, Any]) -> str:
        ttf = growth.get("time_to_full_seconds")
        if isinstance(ttf, (int, float)) and ttf < 86400 and status in {"normal", "warning"}:
            return "critical"
        return status

    def load(self) -> dict[str, Any]:
        value = self._read_json(self.state_path, {})
        return value if isinstance(value, dict) else {}

    def save(self, value: dict[str, Any]) -> None:
        self._write_json(self.state_path, self._bind_state(value))

    def observe(self, snapshot: Any, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else float(now)
        state = self.load()
        samples = state.get("samples", [])
        if not isinstance(samples, list):
            samples = []
        samples.append(_sample_dict(snapshot, now))
        state["samples"] = samples[-288:]
        state["last_sample_at"] = now
        self.save(state)
        return state

    def growth(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else float(now)
        state = self.load()
        samples = [s for s in state.get("samples", []) if isinstance(s, dict)]
        valid = [s for s in samples if isinstance(s.get("at"), (int, float)) and isinstance(s.get("used_bytes"), int)]
        if len(valid) < 2:
            return {"status": "insufficient_samples", "samples": len(valid)}
        first, last = valid[0], valid[-1]
        dt = float(last["at"]) - float(first["at"])
        if dt <= 0:
            return {"status": "invalid_or_reversed_time", "samples": len(valid)}
        delta = int(last["used_bytes"]) - int(first["used_bytes"])
        if delta < 0:
            return {"status": "negative_growth_ignored", "samples": len(valid), "delta_bytes": delta}
        rate = delta / dt
        free = last.get("free_bytes")
        time_to_full = (float(free) / rate) if rate > 0 and isinstance(free, int) else None
        return {
            "status": "ok",
            "samples": len(valid),
            "window_seconds": dt,
            "delta_bytes": delta,
            "rate_bytes_per_second": rate,
            "time_to_full_seconds": time_to_full,
        }

    def set_last_status(self, status: str) -> None:
        state = self.load()
        state["last_status"] = status
        self.save(state)

    def hysteresis(self, current_status: str, snapshot: Any) -> dict[str, Any]:
        """Require a real recovery band; never let a negative recovery line pass."""
        state = self.load()
        previous = state.get("last_status")
        used = getattr(snapshot, "used_bytes", None)
        total = getattr(snapshot, "total_bytes", None)
        inode_used = getattr(snapshot, "inode_used", None)
        inode_total = getattr(snapshot, "inode_total", None)
        if previous is None:
            return {"status": "no_previous_sample", "previous": None, "current": current_status}
        rank = {"normal": 0, "warning": 1, "critical": 2, "emergency": 3}
        if previous not in {"warning", "critical", "emergency"}:
            return {"status": "no_previous_high_water", "previous": previous, "current": current_status}
        if current_status in rank and rank[current_status] >= rank[previous]:
            return {"status": "not_recovering", "previous": previous, "current": current_status}
        thresholds = state.get("thresholds")
        if not isinstance(thresholds, dict):
            return {"status": "thresholds_unavailable", "previous": previous, "current": current_status}
        delta = float(thresholds.get("hysteresis_ratio", 0.05))
        if used is None or total in (None, 0) or inode_used is None or inode_total in (None, 0):
            return {"status": "unknown_metrics", "previous": previous, "current": current_status}
        used_ok = used / total <= float(thresholds.get(previous + "_used_ratio", thresholds["warning_used_ratio"])) - delta
        inode_ok = inode_used / inode_total <= float(thresholds.get(previous + "_inode_ratio", thresholds["warning_inode_ratio"])) - delta
        if getattr(snapshot, "free_bytes", None) is None:
            return {"status": "unknown_metrics", "previous": previous, "current": current_status}
        free_ok = getattr(snapshot, "free_bytes") >= int(thresholds.get(previous + "_free_bytes", thresholds["warning_free_bytes"]))
        recovered = bool(used_ok and inode_ok and free_ok)
        return {"status": "recovered" if recovered else "not_recovered", "previous": previous, "current": current_status}

    def _audit_segment_limit(self) -> int:
        return max(64, min(8 * 1024 * 1024, int(self.audit_limit_bytes) // 4))

    def _audit_files(self) -> list[Path]:
        files = []
        for path in self.dir.iterdir():
            if path.name == "audit.ndjson" or (path.name.startswith("audit-") and path.name.endswith(".ndjson")):
                if _path_component_violation(str(path)) is not None or path.is_symlink():
                    raise StateError(f"audit path contains symlink/reparse: {path}")
                if path.is_file():
                    files.append(path)
        return files

    def _count_and_range(self, path: Path) -> tuple[int, float | None, float | None]:
        lines = 0
        first = last = None
        try:
            with path.open("r", encoding="utf-8") as handle:
                for raw in handle:
                    lines += 1
                    try:
                        item = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(item, dict) and isinstance(item.get("at"), (int, float)):
                        timestamp = float(item["at"])
                        first = timestamp if first is None else min(first, timestamp)
                        last = timestamp if last is None else max(last, timestamp)
        except OSError:
            return 0, None, None
        return lines, first, last

    def _enforce_audit_budget(self) -> None:
        files = self._audit_files()
        active = self.audit_path
        cutoff = time.time() - int(self.audit_retention_seconds)
        dropped_state = self._read_json(self.audit_dropped_path, {"dropped_total": 0}) or {}
        dropped_total = int(dropped_state.get("dropped_total", 0))
        ranges = list(dropped_state.get("dropped_ranges", [])) if isinstance(dropped_state.get("dropped_ranges", []), list) else []
        total = 0
        sizes = {}
        for path in files:
            try:
                sizes[path] = path.stat().st_size
                total += sizes[path]
            except OSError:
                continue
        removable = sorted((path for path in files if path != active), key=lambda p: (p.stat().st_mtime_ns, p.name))
        changed = False
        for path in removable:
            try:
                too_old = path.stat().st_mtime < cutoff
            except OSError:
                too_old = True
            if not too_old and total <= self.audit_limit_bytes:
                continue
            lines, first, last = self._count_and_range(path)
            try:
                path.unlink()
            except OSError:
                continue
            total -= sizes.get(path, 0)
            dropped_total += lines
            ranges.append({"segment": path.name, "lines": lines, "first_at": first, "last_at": last})
            ranges = ranges[-8:]
            changed = True
        if changed:
            self._write_json(self.audit_dropped_path, {"dropped_total": dropped_total,
                                                       "dropped_ranges": ranges})

    def _rotate_audit(self) -> None:
        if not self.audit_path.exists():
            return
        segment = self.dir / f"audit-{time.time_ns()}.ndjson"
        os.replace(self.audit_path, segment)
        _mode(str(segment), 0o600)
        self._enforce_audit_budget()
        dropped_state = self._read_json(self.audit_dropped_path, {"dropped_total": 0}) or {}
        dropped = int(dropped_state.get("dropped_total", 0))
        summary = json.dumps({"event": "audit_rollover", "at": time.time(), "dropped_total": dropped},
                             ensure_ascii=False, sort_keys=True, separators=(",", ":")) + chr(10)
        with self.audit_path.open("w", encoding="utf-8") as handle:
            handle.write(summary)
            handle.flush()
            os.fsync(handle.fileno())
        _mode(str(self.audit_path), 0o600)

    def audit(self, event: dict[str, Any]) -> None:
        _secure_dir(str(self.dir))
        if _path_component_violation(str(self.audit_path)) is not None or self.audit_path.is_symlink():
            raise StateError("audit path contains symlink/reparse")
        record = dict(event)
        record.setdefault("at", time.time())
        line = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + chr(10)
        with self.audit_path.open("a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        _mode(str(self.audit_path), 0o600)
        try:
            size = self.audit_path.stat().st_size
        except OSError:
            return
        if size > self._audit_segment_limit():
            self._rotate_audit()
        else:
            self._enforce_audit_budget()

    def _trim_audit(self) -> None:
        self._enforce_audit_budget()

    def cursor(self, key: str) -> str | None:
        cursors = self._read_json(self.cursor_path, {})
        value = cursors.get(key) if isinstance(cursors, dict) else None
        return value if isinstance(value, str) else None

    def set_cursor(self, key: str, value: Any | None) -> None:
        cursors = self._read_json(self.cursor_path, {})
        if not isinstance(cursors, dict):
            cursors = {}
        if value is None:
            cursors.pop(key, None)
        else:
            cursors[key] = value
        self._write_json(self.cursor_path, cursors)

    def cursor_data(self, key: str) -> Any | None:
        cursors = self._read_json(self.cursor_path, {})
        return cursors.get(key) if isinstance(cursors, dict) else None

    def resource_cursor(self, key: str) -> Any | None:
        value = self._read_json(self.cursor_path, {})
        return value.get(key) if isinstance(value, dict) else None

    def set_resource_cursor(self, key: str, cursor: Any | None) -> None:
        value = self._read_json(self.cursor_path, {})
        if not isinstance(value, dict):
            value = {}
        if cursor is None:
            value.pop(key, None)
        else:
            value[key] = cursor
        self._write_json(self.cursor_path, value)

    def rotation_index(self) -> int:
        value = self.load().get("rotation_index", 0)
        return int(value) if isinstance(value, int) else 0

    def scan_round(self) -> int:
        value = self.load().get("scan_round", 0)
        return int(value) if isinstance(value, int) else 0

    def set_scan_round(self, value: int) -> None:
        state = self.load()
        state["scan_round"] = int(value)
        self.save(state)

    def advance_scan_round(self) -> None:
        self.set_scan_round(self.scan_round() + 1)

    def advance_rotation(self, count: int) -> None:
        if count <= 0:
            return
        state = self.load()
        state["rotation_index"] = (self.rotation_index() + 1) % count
        self.save(state)

    def begin_apply(self, plan_id: str, resource_id: str, *, plan: dict | None = None,
                    manifest: dict | None = None, manifest_sha256: str | None = None) -> None:
        if _path_component_violation(str(self.journal_path)) is not None or self.journal_path.is_symlink():
            raise StateError("apply journal path is a symlink/reparse")
        if self.incomplete_apply() is not None:
            raise StateError("cannot overwrite incomplete apply journal")
        self._write_json(self.journal_path, {
            "plan_id": plan_id,
            "resource_id": resource_id,
            "state": "in_progress",
            "at": time.time(),
            "manifest": manifest,
            "manifest_sha256": manifest_sha256,
            "plan": plan,
        }, limit=JOURNAL_LIMIT)

    def save_apply_plan(self, plan: dict) -> None:
        if _path_component_violation(str(self.journal_path)) is not None or self.journal_path.is_symlink():
            raise StateError("apply journal path is a symlink/reparse")
        journal = self.incomplete_apply()
        if journal is None or journal.get("plan_id") != plan.get("plan_id"):
            raise StateError("apply journal binding changed")
        journal["plan"] = plan
        self._write_json(self.journal_path, journal, limit=JOURNAL_LIMIT)

    def finish_apply(self) -> None:
        self._write_json(self.journal_path, {"state": "complete", "at": time.time()}, limit=JOURNAL_LIMIT)

    def incomplete_apply(self) -> dict[str, Any] | None:
        if _path_component_violation(str(self.journal_path)) is not None or self.journal_path.is_symlink():
            raise StateError("apply journal path is a symlink/reparse")
        journal = self._read_json(self.journal_path, {}, limit=JOURNAL_LIMIT)
        return journal if isinstance(journal, dict) and journal.get("state") == "in_progress" else None
