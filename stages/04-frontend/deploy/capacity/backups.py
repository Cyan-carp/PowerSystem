#!/usr/bin/env python3
"""P1 backup-set planner/executor.

A backup set is verified only when a hash-bound isolated restore receipt exists.
Opening or checksumming an archive alone is deliberately insufficient. Apply
revalidates the candidate and the remaining minimum verified sets; it never
re-scans or re-hashes the whole directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from identity import Policy, ProjectLayout, ResourceSpec, _is_within, _path_component_violation
from budget import BudgetExhausted, RunBudget, page_entries

ARCHIVE = re.compile(r"powersystem-\d{8}T\d{6}Z\.tar\.gz\.gpg$")
ALLOWED_SIDECARS = (".sha256", ".timing.json", ".v4-maintenance.json", ".restore-verified.json", ".manifest.json")
MAX_METADATA_BYTES = 1024 * 1024


def _sha256(path: Path, budget: RunBudget | None = None) -> str | None:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                if budget is not None:
                    budget.consume_hash(len(chunk))
                digest.update(chunk)
    except OSError:
        return None
    except BudgetExhausted:
        raise
    return digest.hexdigest()


def _sidecars(archive: Path) -> list[Path]:
    """Exact sidecar paths from the fixed allow-list; no directory globbing."""
    return [Path(str(archive) + suffix) for suffix in ALLOWED_SIDECARS]


def _existing_sidecars(archive: Path) -> list[Path]:
    return [path for path in _sidecars(archive) if path.exists()]


def _read_json_limited(path: Path) -> dict[str, Any] | None:
    try:
        if path.stat().st_size > MAX_METADATA_BYTES:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _directory_names(root: Path, *, run: RunBudget | None = None, cap: int = 4096) -> set[str] | None:
    names: set[str] = set()
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if len(names) >= cap:
                    return None
                names.add(entry.name)
    except (OSError, BudgetExhausted):
        return None
    return names


def _receipt(archive: Path, digest: str, *, names: set[str] | None = None,
             run: RunBudget | None = None) -> tuple[bool, str]:
    receipt_path = Path(str(archive) + ".restore-verified.json")
    manifest = Path(str(archive) + ".manifest.json")
    if not receipt_path.is_file() or not manifest.is_file():
        return False, "restore_receipt_or_manifest_missing"
    try:
        if manifest.stat().st_size > MAX_METADATA_BYTES:
            return False, "manifest_too_large"
        manifest_digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    except OSError:
        return False, "restore_receipt_or_manifest_missing"
    data = _read_json_limited(receipt_path)
    if data is None:
        return False, "restore_receipt_invalid"
    if data.get("status") != "ok" or data.get("isolated_restore") is not True:
        return False, "isolated_restore_not_proven"
    if data.get("archive_sha256") != digest:
        return False, "receipt_archive_hash_mismatch"
    if data.get("collection_manifest_sha256") != manifest_digest or data.get("collection_content_hash") != manifest_digest:
        return False, "receipt_content_hash_not_bound"
    if names is None:
        names = _directory_names(archive.parent, run=run)
    if names is None:
        return False, "sidecar_scan_unbounded"
    allowed = {archive.name + suffix for suffix in ALLOWED_SIDECARS}
    for name in names:
        if name == archive.name:
            continue
        if name.startswith(archive.name + ".") and name not in allowed:
            return False, "unknown_sidecar"
    for sidecar in _sidecars(archive):
        if sidecar.exists() and (not sidecar.is_file() or sidecar.is_symlink()):
            return False, "unknown_sidecar"
    return True, "verified"


def _newest_entry(item: dict[str, Any]) -> dict[str, Any]:
    return {key: item.get(key) for key in ("archive", "sha256", "age_seconds", "st_dev", "st_ino", "size_bytes", "mtime_ns")}


def plan_backups(policy: Policy, spec: ResourceSpec, layout: ProjectLayout, *, now: float | None = None,
                 deadline: float | None = None, max_rows: int = 200, budget: RunBudget | None = None,
                 cursor: dict[str, Any] | None = None, spill_dir: str | None = None,
                 hold_completed: bool = False) -> dict[str, Any]:
    now = time.time() if now is None else float(now)
    retention = policy.raw["retention"]["backup_sets"]
    result: dict[str, Any] = {
        "resource_id": spec.resource_id,
        "kind": spec.kind,
        "root": spec.root,
        "root_identity": ({"st_dev": int(os.stat(Path(spec.root)).st_dev), "st_ino": int(os.stat(Path(spec.root)).st_ino),
                            "realpath": os.path.realpath(Path(spec.root))} if Path(spec.root).exists() else None),
        "project_ownership": "unverified",
        "status": "blocked",
        "reason": None,
        "sets": [],
        "verified_sets": 0,
        "newest_verified": [],
        "scan_complete": True,
        "budget_exhausted": None,
        "min_sets_count": int(retention["min_sets_count"]),
        "cursor_next": None,
        "cursor_used": cursor,
        "pagination": "pending",
        "protected": {},
        "eligible": [],
        "deleted": [],
    }
    ownership = layout.ownership(spec.resource_id, spec.root)
    result["project_ownership"] = ownership["status"]
    if ownership["status"] != "verified":
        result["reason"] = ownership["reason"]
        return result
    root = Path(spec.root)
    if _path_component_violation(spec.root) is not None:
        result["reason"] = "backup_root_reparse"
        return result
    if not root.exists() or not root.is_dir():
        result["reason"] = "backup_root_missing_or_not_directory"
        return result
    run = budget or RunBudget(deadline=deadline or (time.monotonic() + 30), max_entries=max_rows,
                              max_bytes=int(policy.raw["budgets"]["max_bytes_per_round_bytes"]))
    page = page_entries(root, cursor, page_size=max_rows)
    if page.get("mode") == "no_cookie_blocked":
        result["status"] = "blocked"
        result["reason"] = "no_cookie_pagination_unavailable"
        return result
    reset = bool(page["reset"])
    scan_start = cursor.get("scan_start") if isinstance(cursor, dict) else None
    result["cursor_used"] = scan_start
    from budget import SpillError, spill_append, spill_clear, spill_load
    spill_name = f"pending-{spec.resource_id}.ndjson"
    spill_path = Path(spill_dir) / spill_name if spill_dir else None
    if (hold_completed and spill_path is not None and isinstance(cursor, dict)
            and cursor.get("complete_scan") is True and spill_path.is_file()):
        buffer = spill_load(spill_path)
        minimum = int(retention["min_sets_count"])
        keep = sorted(buffer, key=lambda item: float(item.get("age_seconds", 0)))[:minimum]
        keep_names = {item.get("archive") for item in keep}
        result["eligible"] = [item for item in buffer
                              if item.get("archive") not in keep_names
                              and float(item.get("age_seconds", 0)) >= int(retention["duration_seconds"])]
        result["verified_sets"] = len(buffer)
        result["newest_verified"] = [_newest_entry(item) for item in keep]
        result["cursor_used"] = cursor.get("scan_start")
        result["cursor_next"] = cursor
        result["pagination"] = "complete"
        result["scan_complete"] = True
        result["status"] = "planned" if result["eligible"] else "no_op"
        return result
    buffer: list[dict[str, Any]] = []
    if cursor is None or reset:
        if spill_path is not None:
            spill_clear(spill_path)
    elif spill_path is not None and isinstance(cursor, dict) and cursor.get("spill") == spill_name:
        buffer = spill_load(spill_path)
    elif spill_path is None and isinstance(cursor, dict) and isinstance(cursor.get("buffer"), list):
        buffer = list(cursor["buffer"])
    new_items: list[dict[str, Any]] = []
    summary = {} if reset else (cursor if isinstance(cursor, dict) else {})
    verified_total = int(summary.get("verified_total", 0)) if not reset else 0
    newest = list(summary.get("newest_verified", [])) if not reset and isinstance(summary.get("newest_verified"), list) else []
    minimum = int(retention["min_sets_count"])
    archives: list[Path] = []
    for name in page["names"]:
        try:
            run.consume_entry()
        except BudgetExhausted:
            result["scan_complete"] = False
            result["budget_exhausted"] = "max_rows_per_round_count"
            result["status"] = "blocked"
            result["reason"] = "budget_exhausted_before_page_complete"
            result["cursor_next"] = cursor
            return result
        if ARCHIVE.fullmatch(name):
            archives.append(root / name)
    page_sets: list[dict[str, Any]] = []
    name_cache: dict[Path, set[str] | None] = {}
    for archive in sorted(archives, key=lambda path: path.name):
        if archive.is_symlink() or not archive.is_file():
            continue
        try:
            info = archive.stat()
        except OSError:
            continue
        if int(info.st_size) > run.remaining_bytes:
            # Do not read a file that cannot fit in the remaining round budget.
            result["protected"]["verification_budget"] = result["protected"].get("verification_budget", 0) + 1
            continue
        try:
            digest = _sha256(archive, run)
        except BudgetExhausted:
            result["protected"]["verification_budget"] = result["protected"].get("verification_budget", 0) + 1
            continue
        if archive.parent not in name_cache:
            name_cache[archive.parent] = _directory_names(archive.parent, run=run)
        verified, reason = (False, "archive_hash_unreadable") if digest is None else _receipt(
            archive, digest, names=name_cache[archive.parent], run=run)
        age = max(0.0, now - info.st_mtime)
        item = {"archive": str(archive), "sha256": digest, "verified": verified, "reason": reason,
                "age_seconds": age, "st_dev": int(getattr(info, "st_dev", 0)),
                "st_ino": int(getattr(info, "st_ino", 0)), "size_bytes": int(info.st_size),
                "mtime_ns": int(info.st_mtime_ns), "status": "complete" if digest else "incomplete"}
        page_sets.append(item)
        if verified:
            verified_total += 1
            newest.append(_newest_entry(item))
            newest.sort(key=lambda entry: float(entry.get("age_seconds", 0)))
            newest = newest[: minimum + 2]
        else:
            result["protected"]["unverified_or_bad_receipt"] = result["protected"].get("unverified_or_bad_receipt", 0) + 1
    for item in page_sets:
        if item["verified"]:
            new_items.append({**item, "decision": "defer_apply"})
    if spill_path is not None:
        try:
            spill_append(spill_path, new_items)
        except SpillError:
            result["status"] = "blocked"
            result["reason"] = "candidate_spill_limit"
            result["cursor_next"] = cursor
            return result
        buffer = spill_load(spill_path)
    else:
        buffer.extend(new_items)
    result["eligible"] = []
    result["sets"] = page_sets
    result["verified_sets"] = verified_total
    result["newest_verified"] = newest
    result["pagination"] = "complete" if page["eof"] else "pending"
    cursor_next = None if page["eof"] else {**page["cursor"], "verified_total": verified_total,
                                             "newest_verified": newest, "scan_start": scan_start}
    if cursor_next is not None:
        if spill_path is not None:
            cursor_next["spill"] = spill_name
        else:
            cursor_next["buffer"] = buffer
    result["cursor_next"] = cursor_next
    result["scan_complete"] = bool(page["eof"])
    if not page["eof"]:
        result["status"] = "planned" if buffer else "no_op"
        result["reason"] = "pagination_pending"
        return result
    if len(buffer) < minimum:
        result["status"] = "blocked"
        result["reason"] = "insufficient_verified_sets"
        result["protected"]["all"] = len(page_sets)
        result["eligible"] = []
        if spill_path is not None:
            spill_clear(spill_path)
        return result
    keep = sorted(buffer, key=lambda item: float(item.get("age_seconds", 0)))[:minimum]
    keep_names = {item.get("archive") for item in keep}
    eligible = [item for item in buffer
                if item.get("archive") not in keep_names
                and float(item.get("age_seconds", 0)) >= int(retention["duration_seconds"])]
    result["eligible"] = eligible
    result["verified_sets"] = len(buffer)
    result["newest_verified"] = [_newest_entry(item) for item in keep]
    result["protected"]["minimum_verified_sets"] = len(keep_names)
    result["protected"]["retention_window"] = len(buffer) - len(keep_names) - len(eligible)
    if hold_completed and spill_path is not None:
        result["cursor_next"] = {"complete_scan": True, "spill": spill_name,
                                 "scan_start": scan_start}
    elif spill_path is not None:
        spill_clear(spill_path)
    result["status"] = "planned" if result["eligible"] else "no_op"
    if not result["eligible"]:
        result["reason"] = "no_eligible_verified_set"
    return result


def _verify_remaining_sets(plan: dict[str, Any], candidate: str, run: RunBudget,
                           names: set[str] | None = None) -> int:
    minimum = int(plan.get("min_sets_count", 3))
    verified = 0
    for entry in plan.get("newest_verified", []):
        archive = str(entry.get("archive") or "")
        if not archive or archive == candidate:
            continue
        path = Path(archive)
        try:
            info = path.stat()
        except OSError:
            continue
        if int(info.st_size) > run.remaining_bytes:
            continue
        try:
            digest = _sha256(path, run)
        except BudgetExhausted:
            break
        if digest is None:
            continue
        if digest != entry.get("sha256"):
            continue
        if _receipt(path, digest, names=names, run=run)[0]:
            verified += 1
        if verified >= minimum:
            break
    return verified


def apply_backups(plan: dict[str, Any], *, budget: RunBudget | None = None) -> dict[str, Any]:
    if plan.get("status") != "planned":
        return {**plan, "status": "blocked", "reason": plan.get("reason") or "plan_not_applicable"}
    if not plan.get("eligible"):
        return {**plan, "status": "blocked", "reason": "no_verified_eligible_set"}
    deleted: list[str] = []
    skipped: list[dict[str, str]] = []
    run = budget or RunBudget(deadline=time.monotonic() + 30, max_entries=1_000_000, max_bytes=1_000_000_000_000)
    root = Path(plan.get("root", ""))
    root_identity = plan.get("root_identity") or {}
    try:
        current_root = root.stat()
    except OSError:
        return {**plan, "status": "blocked", "reason": "root_identity_changed"}
    if root_identity and (int(current_root.st_dev) != root_identity.get("st_dev")
                          or int(current_root.st_ino) != root_identity.get("st_ino")
                          or os.path.realpath(root) != root_identity.get("realpath")):
        return {**plan, "status": "blocked", "reason": "root_identity_changed"}
    minimum = int(plan.get("min_sets_count", 3))
    names_cache: dict[Path, set[str] | None] = {}
    for item in plan.get("eligible", []):
        archive = Path(item["archive"])
        if archive.is_symlink() or not _is_within(os.path.realpath(archive), os.path.realpath(root)):
            skipped.append({"archive": str(archive), "reason": "archive_outside_verified_root"})
            continue
        try:
            info = archive.stat()
        except OSError:
            skipped.append({"archive": str(archive), "reason": "archive_identity_changed"})
            continue
        if (int(getattr(info, "st_dev", 0)) != item.get("st_dev") or int(getattr(info, "st_ino", 0)) != item.get("st_ino")
                or int(info.st_size) != item.get("size_bytes") or int(info.st_mtime_ns) != item.get("mtime_ns")):
            skipped.append({"archive": str(archive), "reason": "archive_identity_changed"})
            continue
        try:
            current = _sha256(archive, run)
        except BudgetExhausted as exc:
            skipped.append({"archive": str(archive), "reason": "budget_exhausted:" + exc.reason})
            break
        if current != item.get("sha256"):
            skipped.append({"archive": str(archive), "reason": "archive_identity_changed"})
            continue
        if archive.parent not in names_cache:
            names_cache[archive.parent] = _directory_names(archive.parent, run=run)
        receipt, reason = _receipt(archive, current or "", names=names_cache[archive.parent], run=run)
        if not receipt:
            skipped.append({"archive": str(archive), "reason": reason})
            continue
        sidecars = _existing_sidecars(archive)
        if any(sidecar.is_symlink() or not sidecar.is_file() for sidecar in sidecars):
            skipped.append({"archive": str(archive), "reason": "sidecar_identity_unverified"})
            continue
        remaining = _verify_remaining_sets(plan, str(archive), run, names=names_cache[archive.parent])
        if remaining < minimum:
            skipped.append({"archive": str(archive), "reason": "remaining_verified_sets_below_policy_minimum"})
            continue
        try:
            total_bytes = sum(sidecar.stat().st_size for sidecar in sidecars) + archive.stat().st_size
            run.consume_delete(total_bytes)
            for sidecar in sidecars:
                sidecar.unlink()
            archive.unlink()
            deleted.append(str(archive))
        except BudgetExhausted as exc:
            skipped.append({"archive": str(archive), "reason": "budget_exhausted:" + exc.reason})
            break
        except OSError:
            skipped.append({"archive": str(archive), "reason": "delete_error"})
    return {**plan, "status": "applied" if not skipped else "partial", "deleted": deleted, "skipped_apply": skipped}
