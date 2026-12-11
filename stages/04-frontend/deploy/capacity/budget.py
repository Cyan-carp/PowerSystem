#!/usr/bin/env python3
"""Shared mutable run budget and Linux directory-cookie pages."""

from __future__ import annotations

import ctypes
import json
import os
import platform
import stat as stat_module
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class BudgetExhausted(RuntimeError):
    def __init__(self, reason: str, *, deleted: list[str] | None = None, remaining: list[str] | None = None):
        super().__init__(reason)
        self.reason = reason
        self.deleted = deleted or []
        self.remaining = remaining or []


@dataclass
class RunBudget:
    deadline: float
    max_entries: int
    max_bytes: int
    entries: int = 0
    hash_bytes: int = 0
    delete_bytes: int = 0

    @classmethod
    def from_policy(cls, policy: Any, now: float | None = None) -> "RunBudget":
        current = time.monotonic() if now is None else now
        budgets = policy.raw["budgets"]
        return cls(
            deadline=current + float(budgets["round_budget_seconds"]),
            max_entries=int(budgets["max_rows_per_round_count"]),
            max_bytes=int(budgets["max_bytes_per_round_bytes"]),
        )

    def check_time(self) -> None:
        if time.monotonic() >= self.deadline:
            raise BudgetExhausted("round_budget_seconds")

    def consume_entry(self, count: int = 1) -> None:
        self.check_time()
        if self.entries + count > self.max_entries:
            raise BudgetExhausted("max_rows_per_round_count")
        self.entries += count

    def consume_hash(self, count: int) -> None:
        self.check_time()
        if self.hash_bytes + self.delete_bytes + count > self.max_bytes:
            raise BudgetExhausted("max_bytes_per_round_bytes")
        self.hash_bytes += count

    def consume_delete(self, count: int) -> None:
        self.check_time()
        if self.hash_bytes + self.delete_bytes + count > self.max_bytes:
            raise BudgetExhausted("max_bytes_per_round_bytes")
        self.delete_bytes += count

    @property
    def remaining_entries(self) -> int:
        return max(0, self.max_entries - self.entries)

    @property
    def remaining_bytes(self) -> int:
        return max(0, self.max_bytes - self.hash_bytes - self.delete_bytes)




class SpillError(RuntimeError):
    pass


def spill_append(path: str | os.PathLike[str], items: list[dict], *, limit_bytes: int = 8 * 1024 * 1024) -> int:
    """Append compact candidate metadata without growing the cursor JSON."""
    target = Path(path)
    if target.is_symlink():
        raise SpillError("spill file must not be a symlink")
    target.parent.mkdir(parents=True, exist_ok=True)
    current = target.stat().st_size if target.exists() else 0
    encoded = "".join(json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + chr(10)
                      for item in items)
    width = len(encoded.encode("utf-8"))
    if current + width > limit_bytes:
        raise SpillError("candidate spill limit reached")
    with target.open("a", encoding="utf-8") as handle:
        handle.write(encoded)
        handle.flush()
    return current + width


def spill_load(path: str | os.PathLike[str]) -> list[dict]:
    target = Path(path)
    if target.is_symlink():
        return []
    if not target.exists():
        return []
    result = []
    with target.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                result.append(item)
    return result


def spill_clear(path: str | os.PathLike[str]) -> None:
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass


def page_entries(path: str | os.PathLike[str], cursor: dict | None = None, *, page_size: int = 500) -> dict[str, Any]:
    cursor = cursor if isinstance(cursor, dict) else {}
    if pagination_available():
        page = read_directory_page(path, int(cursor.get("cookie", 0)), max_entries=page_size)
        identity = page["identity"]
        reset = cursor.get("identity") not in (None, identity)
        if reset:
            page = read_directory_page(path, 0, max_entries=page_size)
            identity = page["identity"]
            cursor = {}
        return {"names": page["names"], "eof": bool(page["eof"]), "cursor": {"cookie": page["next_cookie"], "identity": identity}, "identity": identity, "reset": reset, "mode": "linux_cookie"}
    # Windows/no cookie: one bounded page only. If more than page_size entries
    # exist, the caller must block rather than pretend a name cursor is stable.
    names = []
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if len(names) >= page_size:
                    return {"names": names, "eof": False, "cursor": {"mode": "unsupported"}, "identity": None, "reset": False, "mode": "no_cookie_blocked"}
                names.append(entry.name)
    except OSError:
        raise BudgetExhausted("directory_scan_failed")
    return {"names": names, "eof": True, "cursor": {"mode": "complete"}, "identity": None, "reset": False, "mode": "no_cookie_complete"}

def _libc():
    candidates = [None, "libc.so.6", "libc.so", "libc.musl-x86_64.so.1"]
    for candidate in candidates:
        try:
            library = ctypes.CDLL(candidate, use_errno=True) if candidate else ctypes.CDLL(None, use_errno=True)
        except OSError:
            continue
        if hasattr(library, "getdents64"):
            return library
    return None


def pagination_available() -> bool:
    if platform.system() != "Linux":
        return False
    return _libc() is not None


def _parse_dirents(buffer: bytes, limit: int | None = None) -> tuple[list[str], int]:
    names: list[str] = []
    offset = 0
    last_cookie = 0
    while offset + 19 <= len(buffer):
        ino, off, reclen, dtype = __import__("struct").unpack_from("=QqHB", buffer, offset)
        if reclen <= 0 or offset + reclen > len(buffer):
            break
        name_bytes = buffer[offset + 19:offset + reclen].split(b"\0", 1)[0]
        if name_bytes not in {b"", b".", b".."}:
            names.append(name_bytes.decode("utf-8", errors="surrogateescape"))
        last_cookie = int(off)
        offset += reclen
        if limit is not None and len(names) >= limit:
            break
    return names, last_cookie


def read_directory_page(path: str | os.PathLike[str], cookie: int = 0, *, max_entries: int = 500) -> dict[str, Any]:
    """Read one Linux getdents64 page; cookie is opaque and resumable."""
    if not pagination_available():
        raise BudgetExhausted("linux_directory_cookie_unavailable")
    libc = _libc()
    if libc is None:
        raise BudgetExhausted("linux_directory_cookie_unavailable")
    libc.getdents64.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t]
    libc.getdents64.restype = ctypes.c_int
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        identity = os.fstat(fd)
        if cookie:
            os.lseek(fd, cookie, os.SEEK_SET)
        buffer = ctypes.create_string_buffer(32768)
        names: list[str] = []
        last_cookie = int(cookie)
        eof = False
        while len(names) < max_entries:
            count = libc.getdents64(fd, ctypes.byref(buffer), len(buffer))
            if count < 0:
                raise BudgetExhausted("getdents64_failed")
            if count == 0:
                eof = True
                break
            page, last_cookie = _parse_dirents(buffer.raw[:count], max_entries - len(names))
            names.extend(page)
        after = os.fstat(fd)
        if (after.st_dev, after.st_ino, after.st_mtime_ns) != (identity.st_dev, identity.st_ino, identity.st_mtime_ns):
            raise BudgetExhausted("directory_changed_during_page")
        return {
            "names": names,
            "next_cookie": last_cookie,
            "eof": eof,
            "identity": [int(identity.st_dev), int(identity.st_ino), int(identity.st_mtime_ns)],
        }
    finally:
        os.close(fd)
