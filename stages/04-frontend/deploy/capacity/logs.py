#!/usr/bin/env python3
"""P1 application-file log executor (report/plan/apply, no Docker).

Deletion is allowed only with an explicit apply, a code-fixed/verified project
root, a closed-file proof, and a revalidated file identity. Linux /proc is used
for closed-file evidence; platforms where that cannot be proved stay blocked.
"""

from __future__ import annotations

import os
import platform
import time
from pathlib import Path
from typing import Any, Callable

from identity import Policy, ProjectLayout, ResourceSpec, _is_within, _path_component_violation
from budget import BudgetExhausted, RunBudget


OpenChecker = Callable[[str], bool | None]


def linux_open_paths() -> set[str] | None:
    if platform.system() != "Linux":
        return None
    paths: set[str] = set()
    complete = True
    try:
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                # Keep our enumeration FD alive while reading /proc/self/fd.
                # Path.iterdir() closes it before yielding the collected names,
                # leaving a vanished self-FD that incorrectly invalidates every scan.
                with os.scandir(proc / "fd") as descriptors:
                    for fd in descriptors:
                        try:
                            target = os.readlink(fd.path)
                        except OSError:
                            complete = False
                            continue
                        if target.startswith("/"):
                            paths.add(os.path.realpath(target))
            except OSError:
                complete = False
    except OSError:
        return None
    return paths if complete else None


def default_open_checker(paths: set[str] | None = None) -> OpenChecker:
    paths = linux_open_paths() if paths is None else paths
    def check(path: str) -> bool | None:
        if paths is None:
            return None
        return os.path.realpath(path) in paths
    return check


def _scan_files(root: str, extensions: tuple[str, ...], open_checker: OpenChecker, *, budget: RunBudget, cursor: str | None = None) -> tuple[list[dict[str, Any]], bool, int, str | None, int]:
    result: list[dict[str, Any]] = []
    complete = True
    total = 0
    base_count = 0
    root_path = Path(root)
    last = cursor
    try:
        entries = os.scandir(root)
    except OSError:
        return result, False, 0, last, 0
    with entries:
      for entry in entries:
        try:
            budget.consume_entry()
        except BudgetExhausted:
            complete = False
            break
        if cursor is not None and entry.name <= cursor:
            continue
        last = entry.name
        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
            continue
        if not any(entry.name.lower().endswith(ext.lower()) for ext in extensions):
            continue
        if entry.name.lower().endswith(".log"):
            base_count += 1
            continue
        try:
            stat_result = os.lstat(entry.path)
            real = str(Path(entry.path).resolve(strict=True))
        except OSError:
            complete = False
            continue
        if not _is_within(real, str(root_path.resolve())):
            continue
        opened = open_checker(entry.path)
        item = {
            "path": entry.path,
            "size_bytes": int(stat_result.st_size),
            "mtime_ns": int(stat_result.st_mtime_ns),
            "st_dev": int(getattr(stat_result, "st_dev", 0)),
            "st_ino": int(getattr(stat_result, "st_ino", 0)),
            "open_state": "unknown" if opened is None else ("open" if opened else "closed"),
        }
        total += item["size_bytes"]
        result.append(item)
    return result, complete, total, last, base_count


def _scan_cookie(root: str, extensions: tuple[str, ...], open_checker: OpenChecker, *, budget: RunBudget, cursor: dict[str, Any], max_rows: int) -> tuple[list[dict[str, Any]], bool, int, dict[str, Any], int]:
    from budget import read_directory_page
    result: list[dict[str, Any]] = []
    base_count = 0
    total = 0
    reset = False
    try:
        page = read_directory_page(root, int(cursor.get("cookie", 0)), max_entries=min(max_rows, max(1, budget.remaining_entries)))
    except BudgetExhausted:
        raise
    identity = page["identity"]
    if cursor.get("identity") not in (None, identity):
        # Directory identity changed: restart safely from the first page rather
        # than skipping entries under a stale cookie.
        cursor = {}
        reset = True
        page = read_directory_page(root, 0, max_entries=min(max_rows, max(1, budget.remaining_entries)))
        identity = page["identity"]
    for name in page["names"]:
        budget.consume_entry()
        path = Path(root) / name
        if path.is_symlink() or not path.is_file():
            continue
        if not any(name.lower().endswith(ext.lower()) for ext in extensions):
            continue
        if name.lower().endswith(".log"):
            base_count += 1
            continue
        info = os.lstat(path)
        opened = open_checker(str(path))
        item = {"path": str(path), "size_bytes": int(info.st_size), "mtime_ns": int(info.st_mtime_ns),
                "st_dev": int(getattr(info, "st_dev", 0)), "st_ino": int(getattr(info, "st_ino", 0)),
                "open_state": "unknown" if opened is None else ("open" if opened else "closed")}
        total += item["size_bytes"]
        result.append(item)
    next_cursor = None if page["eof"] else {"cookie": page["next_cookie"], "identity": identity,
                                                "reset": reset}
    return result, bool(page["eof"]), total, next_cursor, base_count

def plan_logs(policy: Policy, spec: ResourceSpec, layout: ProjectLayout, *, open_checker: OpenChecker | None = None, now: float | None = None, deadline: float | None = None, max_rows: int = 5000, cursor: str | None = None, budget: RunBudget | None = None, spill_dir: str | None = None, hold_completed: bool = False) -> dict[str, Any]:
    retention = policy.raw["retention"]["file_logs"]
    now = time.time() if now is None else float(now)
    ownership = layout.ownership(spec.resource_id, spec.root)
    result: dict[str, Any] = {
        "resource_id": spec.resource_id,
        "kind": spec.kind,
        "root": spec.root,
        "project_ownership": ownership["status"],
        "ownership_reason": ownership["reason"],
        "status": "blocked",
        "reason": None,
        "files": [],
        "eligible": [],
        "protected": {},
        "total_bytes_lower_bound": 0,
        "total_status": "lower_bound",
        "limit_bytes": int(retention["limit_bytes"]),
        "limit_status": "unknown",
        "scan_complete": False,
        "deleted": [],
        "deleted_bytes": 0,
    }
    if ownership["status"] != "verified":
        result["reason"] = ownership["reason"]
        return result
    violation = _path_component_violation(spec.root)
    if violation is not None:
        result["reason"] = f"root_reparse: {violation}"
        return result
    root = Path(spec.root)
    if not root.exists() or not root.is_dir():
        result["reason"] = "root_missing_or_not_directory"
        return result
    root_stat = os.lstat(root)
    result["root_identity"] = {"st_dev": int(getattr(root_stat, "st_dev", 0)), "st_ino": int(getattr(root_stat, "st_ino", 0)), "realpath": os.path.realpath(root)}
    checker = open_checker or default_open_checker()
    run = budget or RunBudget(deadline=deadline or (time.monotonic() + 30), max_entries=max_rows, max_bytes=int(policy.raw["budgets"]["max_bytes_per_round_bytes"]))
    from budget import SpillError, pagination_available, spill_append, spill_clear, spill_load
    scan_start = cursor.get("scan_start") if isinstance(cursor, dict) else None
    result["cursor_used"] = scan_start
    spill_name = f"pending-{spec.resource_id}.ndjson"
    spill_path = Path(spill_dir) / spill_name if spill_dir else None
    if (hold_completed and spill_path is not None and isinstance(cursor, dict)
            and cursor.get("complete_scan") is True and spill_path.is_file()):
        result["eligible"] = spill_load(spill_path)
        result["cursor_next"] = cursor
        result["pagination"] = "complete"
        result["scan_complete"] = True
        result["status"] = "planned"
        return result
    summary = cursor if isinstance(cursor, dict) else {}
    prior_total = int(summary.get("total_seen_bytes", 0)) if summary else 0
    try:
        if isinstance(cursor, dict) or pagination_available():
            files, complete, total, last_cursor, base_count = _scan_cookie(spec.root, spec.extensions, checker, budget=run, cursor=cursor or {}, max_rows=max_rows)
        else:
            files, complete, total, last_cursor, base_count = _scan_files(spec.root, spec.extensions, checker, budget=run, cursor=cursor)
    except BudgetExhausted as exc:
        result["reason"] = "budget_exhausted_before_page_complete"
        result["budget_exhausted"] = exc.reason
        result["cursor_next"] = cursor
        return result
    reset = isinstance(last_cursor, dict) and last_cursor.get("reset")
    if reset:
        prior_total = 0
    page_complete = complete or (isinstance(last_cursor, dict) and "cookie" in last_cursor)
    if not page_complete:
        result["status"] = "blocked"
        result["reason"] = "scan_incomplete"
        result["budget_exhausted"] = "deadline_or_page_limit"
        result["eligible"] = []
        result["cursor_next"] = cursor
        return result
    total_seen = prior_total + total
    result["budget"] = {"entries": run.entries, "hash_bytes": run.hash_bytes, "delete_bytes": run.delete_bytes}
    result["protected"]["active_base_log"] = base_count
    result["files"] = files
    result["total_bytes_lower_bound"] = total_seen
    result["total_status"] = "complete" if complete else "lower_bound"
    result["scan_complete"] = bool(complete)
    result["pagination"] = "complete" if complete else "pending"
    over = total_seen > result["limit_bytes"]
    result["limit_status"] = "over_limit" if over else ("within_limit" if complete else "lower_bound")
    minimum_age = int(retention["min_guard_seconds"]) if over else int(retention["duration_seconds"])
    page_eligible: list[dict[str, Any]] = []
    for item in files:
        age = max(0.0, now - item["mtime_ns"] / 1_000_000_000)
        if age < minimum_age:
            continue
        if item["open_state"] != "closed":
            result["protected"][item["open_state"]] = result["protected"].get(item["open_state"], 0) + 1
            continue
        page_eligible.append({**item, "age_seconds": age})
    page_eligible.sort(key=lambda item: (item["mtime_ns"], item["path"]))
    buffer: list[dict[str, Any]] = []
    if cursor is None or reset:
        if spill_path is not None:
            spill_clear(spill_path)
    elif spill_path is not None and isinstance(cursor, dict) and cursor.get("spill") == spill_name:
        buffer = spill_load(spill_path)
    elif spill_path is None and isinstance(cursor, dict) and isinstance(cursor.get("buffer"), list):
        buffer = list(cursor["buffer"])
    if spill_path is not None:
        try:
            spill_append(spill_path, page_eligible)
        except SpillError:
            result["status"] = "blocked"
            result["reason"] = "candidate_spill_limit"
            result["cursor_next"] = cursor
            result["eligible"] = []
            return result
        buffer = spill_load(spill_path)
    else:
        buffer.extend(page_eligible)
    if not complete:
        cursor_next = {**last_cursor, "total_seen_bytes": total_seen, "scan_start": scan_start}
        if spill_path is not None:
            cursor_next["spill"] = spill_name
        else:
            cursor_next["buffer"] = buffer
        result["cursor_next"] = cursor_next
        result["eligible"] = []
        result["status"] = "planned"
        return result
    result["eligible"] = buffer
    result["delete_planned_bytes"] = sum(item["size_bytes"] for item in buffer)
    if hold_completed and spill_path is not None:
        result["cursor_next"] = {"complete_scan": True, "spill": spill_name,
                                 "scan_start": scan_start}
    else:
        if spill_path is not None:
            spill_clear(spill_path)
        result["cursor_next"] = None
    result["status"] = "planned"
    return result


def apply_logs(plan: dict[str, Any], *, open_checker: OpenChecker | None = None, budget: RunBudget | None = None) -> dict[str, Any]:
    if plan.get("status") != "planned":
        return {**plan, "status": "blocked", "reason": plan.get("reason") or "plan_not_applicable"}
    checker = open_checker or default_open_checker()
    run = budget or RunBudget(deadline=time.monotonic() + 30, max_entries=1_000_000, max_bytes=1_000_000_000_000)
    expected = plan.get("root_identity") or {}
    root = Path(plan["root"])
    try:
        current_root = os.lstat(root)
    except OSError:
        return {**plan, "status": "blocked", "reason": "root_identity_changed"}
    if expected and (int(getattr(current_root, "st_dev", 0)) != expected.get("st_dev") or int(getattr(current_root, "st_ino", 0)) != expected.get("st_ino") or os.path.realpath(root) != expected.get("realpath")):
        return {**plan, "status": "blocked", "reason": "root_identity_changed"}
    deleted: list[str] = []
    skipped: list[dict[str, str]] = []
    for item in plan.get("eligible", []):
        path = item["path"]
        try:
            current = os.lstat(path)
        except OSError:
            skipped.append({"path": path, "reason": "missing_or_lstat_error"})
            continue
        if (current.st_size != item["size_bytes"]
                or getattr(current, "st_ino", 0) != item["st_ino"]
                or abs(int(current.st_mtime_ns) - int(item["mtime_ns"])) > 1_000_000):
            skipped.append({"path": path, "reason": "identity_changed"})
            continue
        if checker(path) is not False:
            skipped.append({"path": path, "reason": "open_state_unverified_or_open"})
            continue
        violation = _path_component_violation(path)
        if violation is not None:
            skipped.append({"path": path, "reason": "reparse_path"})
            continue
        try:
            if not _is_within(str(Path(path).resolve(strict=True)), str(root.resolve(strict=True))):
                skipped.append({"path": path, "reason": "path_outside_verified_root"})
                continue
        except OSError:
            skipped.append({"path": path, "reason": "path_identity_changed"})
            continue
        try:
            run.consume_delete(int(item["size_bytes"]))
            os.unlink(path)
            deleted.append(path)
        except BudgetExhausted as exc:
            skipped.append({"path": path, "reason": "budget_exhausted:" + exc.reason})
            break
        except OSError:
            skipped.append({"path": path, "reason": "unlink_error"})
    return {
        **plan,
        "status": "applied" if not skipped else "partial",
        "deleted": deleted,
        "deleted_bytes": sum(item["size_bytes"] for item in plan.get("eligible", []) if item["path"] in deleted),
        "skipped_apply": skipped,
    }
