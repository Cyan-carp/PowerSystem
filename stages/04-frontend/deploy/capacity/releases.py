#!/usr/bin/env python3
"""P1 release-asset planner/executor. Read-only by default.

Only the code-fixed production-stack layout is considered. Active, pending,
rollback/parent chain, live mounts and unknown references are protected.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat as stat_module
import time
from pathlib import Path
from typing import Any, Iterable

from identity import Policy, ProjectLayout, ResourceSpec, _is_within, _path_component_violation
from budget import BudgetExhausted, RunBudget, page_entries


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        if path.stat().st_size > 1024 * 1024:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def parse_mountinfo(text: str) -> list[dict[str, str]]:
    """Parse /proc/self/mountinfo into mountpoint/root/fstype entries.

    An ordinary filesystem mount has root="/"; only those are exempt from
    ancestor protection. A bind/subtree mount has root!=None and stays
    protected both as an ancestor and as a descendant.
    """
    mounts: list[dict[str, str]] = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 5 or not fields[4].startswith("/"):
            continue
        root = fields[3]
        mountpoint = os.path.realpath(fields[4])
        fstype = ""
        if "-" in fields:
            separator = fields.index("-")
            if len(fields) > separator + 1:
                fstype = fields[separator + 1]
        mounts.append({"mountpoint": mountpoint, "root": root, "fstype": fstype})
    dedup = {(m["mountpoint"], m["root"], m["fstype"]) for m in mounts}
    return [{"mountpoint": a, "root": b, "fstype": c} for a, b, c in sorted(dedup)]


def collect_live_mounts(mountinfo: str = "/proc/self/mountinfo") -> list[dict[str, str]] | None:
    """Read-only mount evidence; no Docker or daemon access."""
    try:
        lines = Path(mountinfo).read_text(encoding="utf-8")
    except OSError:
        return None
    return parse_mountinfo(lines)


def _normalize_mounts(live_mounts: Iterable[Any]) -> list[dict[str, str]]:
    mounts: list[dict[str, str]] = []
    for item in live_mounts:
        if isinstance(item, dict):
            mounts.append({"mountpoint": os.path.realpath(str(item.get("mountpoint") or "")),
                           "root": str(item.get("root") or ""),
                           "fstype": str(item.get("fstype") or "")})
        elif isinstance(item, str) and item:
            # Injected plain paths are treated as bind mounts by design.
            mounts.append({"mountpoint": os.path.realpath(item), "root": item, "fstype": "injected"})
    return mounts


def _mount_protects(path: str, mount: dict[str, str]) -> bool:
    mountpoint = mount.get("mountpoint") or ""
    root = mount.get("root") or ""
    if not mountpoint:
        return False
    if os.path.realpath(path) == mountpoint:
        return True
    if root == "/" and mount.get("fstype") != "injected":
        return False
    return _paths_intersect(path, mountpoint)

MAX_TREE_ENTRIES = 4096
MAX_TREE_PATH_BYTES = 1024 * 1024


def _candidate_identity(path: Path, budget: RunBudget | None = None) -> dict[str, Any] | None:
    """Bounded metadata identity for a release directory tree.

    Directories retain their inode; files retain size/mtime/dev/ino. Added or
    replaced entries change the identity. Directory mtime is intentionally not
    part of the identity so that a partially completed deletion can resume.
    """
    try:
        root_info = os.lstat(path)
    except OSError:
        return None
    if not stat_module.S_ISDIR(root_info.st_mode) or _path_component_violation(str(path)) is not None:
        return None
    entries: list[dict[str, Any]] = []
    total_path_bytes = 0
    stack: list[tuple[Path, str, int]] = [(path, "", 0)]
    try:
        while stack:
            if budget is not None:
                budget.check_time()
            current, prefix, depth = stack.pop()
            if depth > 16:
                return None
            with os.scandir(current) as iterator:
                children = []
                for entry in iterator:
                    if budget is not None:
                        budget.consume_entry()
                    if len(entries) + len(children) >= MAX_TREE_ENTRIES:
                        return None
                    children.append(entry)
            for entry in children:
                if budget is not None:
                    budget.check_time()
                relative = f"{prefix}/{entry.name}" if prefix else entry.name
                total_path_bytes += len(relative.encode("utf-8"))
                if total_path_bytes > MAX_TREE_PATH_BYTES:
                    return None
                if len(entries) >= MAX_TREE_ENTRIES:
                    return None
                info = os.lstat(entry.path)
                if stat_module.S_ISLNK(info.st_mode):
                    return None
                if stat_module.S_ISDIR(info.st_mode):
                    entries.append({"path": relative, "type": "dir",
                                    "st_dev": int(info.st_dev), "st_ino": int(info.st_ino)})
                    stack.append((Path(entry.path), relative, depth + 1))
                elif stat_module.S_ISREG(info.st_mode):
                    entries.append({"path": relative, "type": "file",
                                    "size": int(info.st_size), "mtime_ns": int(info.st_mtime_ns),
                                    "st_dev": int(info.st_dev), "st_ino": int(info.st_ino)})
                else:
                    return None
    except (OSError, ValueError):
        return None
    entries.sort(key=lambda item: item["path"])
    encoded = json.dumps(entries, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {"identity": hashlib.sha256(encoded).hexdigest(), "entries": entries,
            "dir_identity": {"st_dev": int(root_info.st_dev), "st_ino": int(root_info.st_ino),
                             "realpath": os.path.realpath(path)}}


def _release_age(release: Path, now: float) -> float:
    manifest = _read_json(release / "manifest.json") or {}
    created = manifest.get("created_at")
    if isinstance(created, str):
        try:
            return max(0.0, now - __import__("datetime").datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp())
        except ValueError:
            pass
    try:
        return max(0.0, now - release.stat().st_mtime)
    except OSError:
        return 0.0


GATE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
MAX_GATE_BYTES = 1024 * 1024


def _canonical_digest(value: Any) -> str:
    """The production acceptance protocol digest, not the raw file hash."""
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _reparse(info: os.stat_result) -> bool:
    attributes = int(getattr(info, "st_file_attributes", 0))
    return bool(attributes & getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _gate_path(release_dir: Path, name: Any) -> Path | None:
    """Only a safe single filename directly inside this release is a gate."""
    if (not isinstance(name, str) or not GATE_NAME.fullmatch(name)
            or name == "acceptance-pointer.json" or name in {".", ".."}):
        return None
    path = release_dir / name
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if (not stat_module.S_ISREG(info.st_mode) or stat_module.S_ISLNK(info.st_mode)
            or _reparse(info) or path.parent != release_dir
            or int(info.st_size) > MAX_GATE_BYTES):
        return None
    return path


def _pointer_data(path: Path) -> dict[str, Any] | None:
    """Read the pointer only as a regular, non-linked, bounded release file."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if (not stat_module.S_ISREG(info.st_mode) or stat_module.S_ISLNK(info.st_mode)
            or _reparse(info) or int(info.st_size) > MAX_GATE_BYTES):
        return None
    return _read_json(path)


def _gate_passes(path: Path, canonical: str) -> bool:
    gate = _read_json(path)
    return (isinstance(gate, dict) and gate.get("passed") is True
            and gate.get("manifest_sha256") == canonical)


def _pointer_ok(release_dir: Path, name: str, pointer: Any, canonical: str) -> bool:
    if not isinstance(pointer, dict) or pointer.get("release") != name:
        return False
    if pointer.get("manifest_sha256") != canonical:
        return False
    gate = _gate_path(release_dir, pointer.get("gate_file"))
    return bool(gate) and _gate_passes(gate, canonical)


def _gate_ok(stack: Path, releases: Path, name: str, manifest_path: Path) -> bool:
    """Verify the acceptance protocol for one release.

    Pointer records (release/acceptance-pointer.json or an active.json with a
    gate_file) use the canonical digest and a release-local gate file. A bad
    pointer, digest, gate name or gate content never falls back to legacy
    evidence. Legacy stack-level gates are only read when no pointer exists.
    """
    release_dir = releases / name
    try:
        data = manifest_path.read_bytes()
    except OSError:
        return False
    if len(data) > MAX_GATE_BYTES:
        return False
    try:
        manifest = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return False
    if not isinstance(manifest, dict):
        return False
    canonical = _canonical_digest(manifest)
    raw = hashlib.sha256(data).hexdigest()

    pointer_path = release_dir / "acceptance-pointer.json"
    if os.path.lexists(pointer_path):
        # Any present pointer -- including a broken link or corrupt bytes --
        # is authoritative and must be valid as-is; never fall back to legacy.
        pointer = _pointer_data(pointer_path)
        return pointer is not None and _pointer_ok(release_dir, name, pointer, canonical)

    active = _read_json(stack / "active.json")
    if isinstance(active, dict) and active.get("release") == name and "gate_file" in active:
        # Key presence selects the pointer protocol even for "", null or bad
        # values; those values are rejected instead of falling back.
        if active.get("manifest_sha256") != canonical:
            return False
        gate = _gate_path(release_dir, active.get("gate_file"))
        return bool(gate) and _gate_passes(gate, canonical)

    for candidate in (stack / f"acceptance-{name}.json", stack / f"{name}.gate.json"):
        gate = _read_json(candidate)
        if isinstance(gate, dict) and gate.get("passed") is True and gate.get("manifest_sha256") == raw:
            return True
    return False


def _valid_release_name(name: Any) -> bool:
    if not isinstance(name, str) or not name or name in {".", ".."}:
        return False
    return Path(name).name == name and not os.path.isabs(name) and "/" not in name and "\\" not in name


def _protected_names(stack: Path, releases: Path, minimum: int = 3) -> tuple[set[str], list[str]]:
    reasons: list[str] = []
    active = _read_json(stack / "active.json")
    if active is None:
        return set(), ["active_pointer_unreadable"]
    names: set[str] = set()
    current = active.get("release")
    while isinstance(current, str) and current not in names:
        if not _valid_release_name(current):
            reasons.append("invalid_parent_name")
            break
        names.add(current)
        manifest_path = releases / current / "manifest.json"
        manifest = _read_json(manifest_path)
        if manifest is None:
            reasons.append("parent_manifest_missing")
            break
        try:
            data = manifest_path.read_bytes()
            expected = (_canonical_digest(manifest) if "gate_file" in active
                        else hashlib.sha256(data).hexdigest())
            if active.get("manifest_sha256") != expected and current == active.get("release"):
                reasons.append("active_manifest_digest_mismatch")
        except OSError:
            reasons.append("active_manifest_unreadable")
        if not _gate_ok(stack, releases, current, manifest_path):
            reasons.append("gate_or_manifest_unverified" if current == active.get("release") else "parent_gate_missing")
        current = manifest.get("parent")
    if len(names) < minimum:
        reasons.append("fewer_than_required_versions")
    if (stack / "pending.json").exists():
        reasons.append("pending_release_exists")
    if list(stack.glob("rollback-*.json")) or list(stack.glob("*rollback*.json")):
        reasons.append("rollback_evidence_exists")
    return names, reasons


def _has_reparse(path: Path) -> bool:
    return _path_component_violation(str(path)) is not None


def _paths_intersect(left: str, right: str) -> bool:
    left_n, right_n = os.path.normcase(os.path.realpath(left)), os.path.normcase(os.path.realpath(right))
    try:
        return os.path.commonpath([left_n, right_n]) in {left_n, right_n}
    except ValueError:
        return False


def plan_releases(policy: Policy, spec: ResourceSpec, layout: ProjectLayout, *, live_mounts: Iterable[str] | None = None, live_image_ids: Iterable[str] | None = None, now: float | None = None, deadline: float | None = None, max_rows: int = 5000, budget: RunBudget | None = None, cursor: dict[str, Any] | None = None, spill_dir: str | None = None,
                 hold_completed: bool = False) -> dict[str, Any]:
    now = time.time() if now is None else float(now)
    retention = policy.raw["retention"]["runtime_releases"]
    result: dict[str, Any] = {
        "resource_id": spec.resource_id,
        "kind": spec.kind,
        "root": spec.root,
        "production_stack": layout.production_stack,
        "root_identity": {"st_dev": int(os.stat(Path(layout.releases)).st_dev), "st_ino": int(os.stat(Path(layout.releases)).st_ino), "realpath": os.path.realpath(layout.releases)} if Path(layout.releases).exists() else None,
        "project_ownership": "unverified",
        "status": "blocked",
        "reason": None,
        "protected": {},
        "eligible": [],
        "deleted": [],
        "budget_exhausted": None,
        "deleted_bytes": 0,
        "live_mounts": [],
        "live_image_ids": sorted({str(item) for item in (live_image_ids or [])}),
        "min_versions_count": int(retention["min_versions_count"]),
        "pagination": "pending",
        "cursor_next": None,
    }
    ownership = layout.ownership(spec.resource_id, spec.root)
    result["project_ownership"] = ownership["status"]
    if ownership["status"] != "verified":
        result["reason"] = ownership["reason"]
        return result
    if live_mounts is None:
        live_mounts = collect_live_mounts()
        if live_mounts is None:
            result["reason"] = "live_mount_identity_unverified"
            return result
        result["live_mount_source"] = "proc_mountinfo"
    else:
        result["live_mount_source"] = "injected"
    mounts = _normalize_mounts(live_mounts)
    result["live_mounts"] = sorted({m["mountpoint"] for m in mounts})
    protected, protection = _protected_names(Path(layout.production_stack), Path(layout.releases), int(retention["min_versions_count"]) + 1)
    if protection:
        result["reason"] = ",".join(protection)
        result["protected"]["system"] = protection
        return result
    releases = Path(layout.releases)
    if not releases.exists() or not releases.is_dir():
        result["reason"] = "release_root_missing_or_not_directory"
        return result
    result["protected"]["active_or_parent"] = len(protected)
    run = budget or RunBudget(deadline=deadline or (time.monotonic() + 30), max_entries=max_rows, max_bytes=int(policy.raw["budgets"]["max_bytes_per_round_bytes"]))
    page = page_entries(releases, cursor, page_size=max_rows)
    if page.get("mode") == "no_cookie_blocked":
        result["status"] = "blocked"
        result["reason"] = "no_cookie_pagination_unavailable"
        result["cursor_used"] = cursor
        result["cursor_next"] = None
        return result
    scan_start = cursor.get("scan_start") if isinstance(cursor, dict) else None
    result["cursor_used"] = scan_start
    from budget import SpillError, spill_append, spill_clear, spill_load
    spill_name = f"pending-{spec.resource_id}.ndjson"
    spill_path = Path(spill_dir) / spill_name if spill_dir else None
    if (hold_completed and spill_path is not None and isinstance(cursor, dict)
            and cursor.get("complete_scan") is True and spill_path.is_file()):
        result["eligible"] = spill_load(spill_path)
        result["cursor_used"] = cursor.get("scan_start")
        result["cursor_next"] = cursor
        result["pagination"] = "complete"
        result["scan_complete"] = True
        result["status"] = "planned"
        return result
    buffer: list[dict[str, Any]] = []
    if cursor is None or page["reset"]:
        if spill_path is not None:
            spill_clear(spill_path)
    elif spill_path is not None and isinstance(cursor, dict) and cursor.get("spill") == spill_name:
        buffer = spill_load(spill_path)
    elif spill_path is None and isinstance(cursor, dict) and isinstance(cursor.get("buffer"), list):
        buffer = list(cursor["buffer"])
    new_items: list[dict[str, Any]] = []
    for name in page["names"]:
        try:
            run.consume_entry()
        except BudgetExhausted:
            result["budget_exhausted"] = "max_rows_per_round_count"
            result["status"] = "blocked"
            result["reason"] = "budget_exhausted_before_page_complete"
            result["cursor_next"] = cursor
            return result
        release = releases / name
        if not release.is_dir() or name in protected:
            continue
        try:
            resolved = str(release.resolve())
        except OSError:
            result["protected"]["unresolvable_path"] = result["protected"].get("unresolvable_path", 0) + 1
            continue
        if any(_mount_protects(resolved, mount) for mount in mounts):
            result["protected"]["live_mount"] = result["protected"].get("live_mount", 0) + 1
            continue
        if _has_reparse(release):
            result["protected"]["reparse_path"] = result["protected"].get("reparse_path", 0) + 1
            continue
        manifest_path = release / "manifest.json"
        if not manifest_path.is_file():
            result["protected"]["unknown_or_incomplete_release"] = result["protected"].get("unknown_or_incomplete_release", 0) + 1
            continue
        try:
            manifest_bytes = manifest_path.stat().st_size
            run.consume_hash(int(manifest_bytes))
            if manifest_bytes > 1024 * 1024:
                result["protected"]["manifest_too_large"] = result["protected"].get("manifest_too_large", 0) + 1
                continue
            manifest_digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
        except (BudgetExhausted, OSError):
            result["protected"]["manifest_unreadable"] = result["protected"].get("manifest_unreadable", 0) + 1
            continue
        if not _gate_ok(Path(layout.production_stack), Path(layout.releases), name, manifest_path):
            result["protected"]["candidate_gate_unverified"] = result["protected"].get("candidate_gate_unverified", 0) + 1
            continue
        manifest_data = _read_json(manifest_path) or {}
        image_refs = {str(manifest_data.get(key)) for key in ("image", "image_digest", "image_id")
                      if manifest_data.get(key)}
        if manifest_data.get("pinned") is True or manifest_data.get("manual_pin") is True:
            result["protected"]["manual_pin"] = result["protected"].get("manual_pin", 0) + 1
            continue
        if image_refs:
            if live_image_ids is None:
                result["protected"]["image_reference_unverified"] = result["protected"].get("image_reference_unverified", 0) + 1
                continue
            if image_refs & {str(item) for item in live_image_ids}:
                result["protected"]["image_referenced"] = result["protected"].get("image_referenced", 0) + 1
                continue
        age = _release_age(release, now)
        if age < int(retention["duration_seconds"]):
            result["protected"]["retention_or_minimum_guard"] = result["protected"].get("retention_or_minimum_guard", 0) + 1
            continue
        try:
            identity = _candidate_identity(release, run)
        except BudgetExhausted as exc:
            result.update(status="blocked", reason="budget_exhausted_before_page_complete",
                          budget_exhausted=exc.reason, cursor_next=cursor)
            return result
        if identity is None:
            result["protected"]["candidate_identity_unbounded_or_changed"] = result["protected"].get(
                "candidate_identity_unbounded_or_changed", 0) + 1
            continue
        new_items.append({"release": name, "path": str(release), "age_seconds": age,
                          "manifest_sha256": manifest_digest,
                          "candidate_identity": identity["identity"],
                          "candidate_entries": identity["entries"],
                          "candidate_dir_identity": identity["dir_identity"],
                          "root_dev": int(os.stat(releases).st_dev), "root_ino": int(os.stat(releases).st_ino),
                          "decision": "defer_apply"})
    result["pagination"] = "complete" if page["eof"] else "pending"
    if spill_path is not None:
        try:
            spill_append(spill_path, new_items)
        except SpillError:
            result["status"] = "blocked"
            result["reason"] = "candidate_spill_limit"
            result["cursor_next"] = cursor
            result["eligible"] = []
            return result
        buffer = spill_load(spill_path)
    else:
        buffer.extend(new_items)
    if not page["eof"]:
        cursor_next = {**page["cursor"], "scan_start": scan_start}
        if spill_path is not None:
            cursor_next["spill"] = spill_name
        else:
            cursor_next["buffer"] = buffer
        result["cursor_next"] = cursor_next
        result["eligible"] = []
        result["status"] = "planned"
        return result
    result["eligible"] = buffer
    if hold_completed and spill_path is not None:
        result["cursor_next"] = {"complete_scan": True, "spill": spill_name,
                                 "scan_start": scan_start}
    else:
        if spill_path is not None:
            spill_clear(spill_path)
        result["cursor_next"] = None
    result["status"] = "planned"
    return result


def _remove_tree(path: Path, budget: RunBudget) -> list[str]:
    deleted: list[str] = []
    stack: list[tuple[Path, bool]] = [(path, False)]
    while stack:
        current, visited = stack.pop()
        if visited:
            manifest = current / "manifest.json"
            if manifest.exists():
                try:
                    budget.consume_delete(int(manifest.stat().st_size))
                    manifest.unlink()
                    deleted.append(str(manifest))
                    if os.environ.get("CAPACITY_TEST_CRASH_AFTER_FIRST_DELETE") == "1":
                        os._exit(137)
                except BudgetExhausted as exc:
                    raise BudgetExhausted(exc.reason, deleted=deleted, remaining=[str(manifest)]) from exc
            os.rmdir(current)
            continue
        stack.append((current, True))
        with os.scandir(current) as entries:
            for entry in entries:
                try:
                    budget.consume_entry()
                except BudgetExhausted as exc:
                    raise BudgetExhausted(exc.reason, deleted=deleted, remaining=[str(item) for item, _ in stack]) from exc
                candidate = Path(entry.path)
                if candidate.name == "manifest.json":
                    continue
                if _has_reparse(candidate):
                    raise BudgetExhausted("reparse_path", deleted=deleted, remaining=[str(candidate)])
                if entry.is_dir(follow_symlinks=False):
                    stack.append((candidate, False))
                else:
                    info = entry.stat(follow_symlinks=False)
                    try:
                        budget.consume_delete(int(info.st_size))
                    except BudgetExhausted as exc:
                        raise BudgetExhausted(exc.reason, deleted=deleted, remaining=[str(candidate)]) from exc
                    candidate.unlink()
                    deleted.append(str(candidate))
                    if os.environ.get("CAPACITY_TEST_CRASH_AFTER_FIRST_DELETE") == "1":
                        os._exit(137)
    return deleted


def _candidate_identity_matches(item: dict[str, Any], path: Path,
                                budget: RunBudget | None = None) -> tuple[bool, str]:
    approved_hash = item.get("candidate_identity")
    if not approved_hash:
        return True, "legacy_plan_no_identity"
    current = _candidate_identity(path, budget)
    if current is None:
        return False, "candidate_identity_unavailable"
    approved_dir = item.get("candidate_dir_identity") or {}
    if (current["dir_identity"].get("st_dev") != approved_dir.get("st_dev")
            or current["dir_identity"].get("st_ino") != approved_dir.get("st_ino")
            or current["dir_identity"].get("realpath") != approved_dir.get("realpath")):
        return False, "candidate_directory_replaced"
    if current["identity"] == approved_hash:
        return True, "exact"
    approved_entries = {entry["path"]: entry for entry in item.get("candidate_entries", [])
                        if isinstance(entry, dict)}
    for entry in current["entries"]:
        prior = approved_entries.get(entry.get("path"))
        if prior is None:
            return False, "candidate_tree_added_entry"
        if entry.get("type") != prior.get("type"):
            return False, "candidate_tree_type_changed"
        for key in ("st_dev", "st_ino", "size", "mtime_ns"):
            if entry.get(key) != prior.get(key):
                return False, "candidate_tree_entry_changed"
    return True, "partial_resume"


def apply_releases(plan: dict[str, Any], *, budget: RunBudget | None = None,
                   live_image_ids: Iterable[str] | None = None,
                   current_docker_mounts: Iterable[str] | None = None,
                   require_current_mounts: bool = False) -> dict[str, Any]:
    if plan.get("status") != "planned":
        return {**plan, "status": "blocked", "reason": plan.get("reason") or "plan_not_applicable"}
    if not plan.get("eligible"):
        return {**plan, "status": "blocked", "reason": "no_verified_eligible_release"}
    deleted: list[str] = []
    skipped: list[dict[str, str]] = []
    run = budget or RunBudget(deadline=time.monotonic() + 30, max_entries=1_000_000, max_bytes=1_000_000_000_000)
    stack = Path(plan.get("production_stack", ""))
    active = _read_json(stack / "active.json") if str(stack) else None
    active_name = active.get("release") if isinstance(active, dict) else None
    if (stack / "pending.json").exists() or active_name is None:
        return {**plan, "status": "blocked", "reason": "active_or_pending_changed"}
    releases = Path(plan.get("root", ""))
    root_identity = plan.get("root_identity") or {}
    try:
        root_info = os.stat(releases)
    except OSError:
        return {**plan, "status": "blocked", "reason": "root_identity_changed"}
    if root_identity and (int(root_info.st_dev) != root_identity.get("st_dev") or int(root_info.st_ino) != root_identity.get("st_ino")):
        return {**plan, "status": "blocked", "reason": "root_identity_changed"}
    protected, protection = _protected_names(stack, releases, int(plan.get("min_versions_count", 2)) + 1)
    if protection:
        return {**plan, "status": "blocked", "reason": "protection_changed:" + ",".join(protection)}
    if require_current_mounts:
        if current_docker_mounts is None:
            return {**plan, "status": "blocked", "reason": "docker_mount_recollection_failed"}
        collected = collect_live_mounts()
        if collected is None:
            return {**plan, "status": "blocked", "reason": "live_mount_recollection_failed"}
        live = _normalize_mounts(collected)
    elif plan.get("live_mount_source") == "injected":
        live = _normalize_mounts(plan.get("live_mounts", []))
    else:
        collected = collect_live_mounts()
        if collected is None:
            return {**plan, "status": "blocked", "reason": "live_mount_recollection_failed"}
        live = _normalize_mounts(collected)
    live.extend(_normalize_mounts(list(current_docker_mounts or [])))
    for item in plan.get("eligible", []):
        if item.get("release") in protected:
            skipped.append({"release": item["release"], "reason": "became_active_or_parent"})
            continue
        if any(_mount_protects(item["path"], mount) for mount in live):
            skipped.append({"release": item["release"], "reason": "became_mounted"})
            continue
        path = Path(item["path"])
        try:
            if not _is_within(os.path.realpath(path), os.path.realpath(releases)):
                skipped.append({"release": item["release"], "reason": "path_outside_verified_root"})
                continue
        except OSError:
            skipped.append({"release": item["release"], "reason": "path_identity_changed"})
            continue
        try:
            identity_ok, identity_reason = _candidate_identity_matches(item, path, run)
        except BudgetExhausted as exc:
            skipped.append({"release": item["release"], "reason": "budget_exhausted:" + exc.reason})
            break
        if not identity_ok:
            skipped.append({"release": item["release"], "reason": identity_reason})
            continue
        manifest_path = path / "manifest.json"
        manifest_exists = manifest_path.is_file()
        if manifest_exists:
            if hashlib.sha256(manifest_path.read_bytes()).hexdigest() != item.get("manifest_sha256"):
                skipped.append({"release": item["release"], "reason": "candidate_manifest_changed"})
                continue
            manifest_data = _read_json(manifest_path) or {}
            image_refs = {str(manifest_data.get(key)) for key in ("image", "image_digest", "image_id")
                          if manifest_data.get(key)}
            if image_refs:
                if live_image_ids is None or image_refs & {str(entry) for entry in live_image_ids}:
                    skipped.append({"release": item["release"], "reason": "image_reference_reused_or_unverified"})
                    continue
            if not _gate_ok(stack, releases, item["release"], manifest_path):
                skipped.append({"release": item["release"], "reason": "candidate_gate_unverified"})
                continue
        elif not item.get("candidate_identity"):
            skipped.append({"release": item["release"], "reason": "candidate_manifest_changed"})
            continue
        if item.get("release") == active_name:
            skipped.append({"release": item["release"], "reason": "became_active"})
            continue
        if _has_reparse(path):
            skipped.append({"release": item["release"], "reason": "reparse_path"})
            continue
        try:
            _remove_tree(path, run)
            deleted.append(item["release"])
        except BudgetExhausted as exc:
            skipped.append({"release": item["release"], "reason": "budget_exhausted:" + exc.reason,
                            "deleted_children": list(exc.deleted), "remaining_tree": list(exc.remaining)})
            break
        except OSError:
            skipped.append({"release": item["release"], "reason": "delete_error"})
    return {**plan, "status": "applied" if not skipped else "partial", "deleted": deleted, "skipped_apply": skipped}
