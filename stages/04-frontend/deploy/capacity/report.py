#!/usr/bin/env python3
"""PowerSystem P1 capacity report/plan builder.

This module itself never deletes or writes a resource. The CLI refuses apply
unless a separately confirmed plan and independent state directory are used;
resource executors still revalidate identity and protection at apply time.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

from identity import HostProbe, IdentityCheck, Policy, ProjectLayout, ResourceSpec, _is_reparse_point, _is_within, verify_identity
import plan_guard

P0_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class DiskSnapshot:
    root: str
    total_bytes: int | None
    used_bytes: int | None
    free_bytes: int | None
    inode_total: int | None
    inode_used: int | None
    inode_free: int | None


@dataclass(frozen=True)
class Budget:
    deadline: float
    page_size_count: int
    max_rows_per_round_count: int
    max_bytes_per_round_bytes: int


def _now() -> float:
    return time.time()


def snapshot_filesystem(root: str) -> DiskSnapshot:
    total = used = free = None
    try:
        usage = shutil.disk_usage(root)
        total, used, free = int(usage.total), int(usage.used), int(usage.free)
    except OSError:
        pass
    inode_total = inode_used = inode_free = None
    if hasattr(os, "statvfs"):
        try:
            vfs = os.statvfs(root)
            inode_total = int(vfs.f_files)
            inode_free = int(vfs.f_ffree)
            inode_used = max(0, inode_total - inode_free)
        except OSError:
            pass
    return DiskSnapshot(
        root=root,
        total_bytes=total,
        used_bytes=used,
        free_bytes=free,
        inode_total=inode_total,
        inode_used=inode_used,
        inode_free=inode_free,
    )


def classify_disk(snapshot: DiskSnapshot, thresholds: dict[str, Any]) -> tuple[str, list[str]]:
    reasons: list[str] = []
    if snapshot.used_bytes is None or snapshot.total_bytes in (None, 0) or snapshot.free_bytes is None:
        return "blocked", ["filesystem_usage_unavailable"]
    used_ratio = snapshot.used_bytes / snapshot.total_bytes
    if used_ratio >= thresholds["emergency_used_ratio"] or snapshot.free_bytes <= thresholds["emergency_free_bytes"]:
        reasons.append("emergency_used_or_free_bytes")
    elif used_ratio >= thresholds["critical_used_ratio"] or snapshot.free_bytes <= thresholds["critical_free_bytes"]:
        reasons.append("critical_used_or_free_bytes")
    elif used_ratio >= thresholds["warning_used_ratio"] or snapshot.free_bytes <= thresholds["warning_free_bytes"]:
        reasons.append("warning_used_or_free_bytes")
    if snapshot.inode_used is not None and snapshot.inode_total not in (None, 0):
        inode_ratio = snapshot.inode_used / snapshot.inode_total
        if inode_ratio >= thresholds["emergency_inode_ratio"]:
            reasons.append("emergency_inode_ratio")
        elif inode_ratio >= thresholds["critical_inode_ratio"]:
            reasons.append("critical_inode_ratio")
        elif inode_ratio >= thresholds["warning_inode_ratio"]:
            reasons.append("warning_inode_ratio")
    else:
        reasons.append("inode_usage_unavailable")
    if any(reason.startswith("emergency") for reason in reasons):
        return "emergency", reasons
    if any(reason.startswith("critical") for reason in reasons):
        return "critical", reasons
    if any(reason.startswith("warning") for reason in reasons):
        return "warning", reasons
    return "normal", reasons


def _file_decision(entry: os.DirEntry, root_real: str, *, now: float, retention: dict[str, Any]) -> dict[str, Any] | None:
    try:
        if entry.is_symlink():
            return {"decision": "skip", "reason": "symlink"}
        if not entry.is_file(follow_symlinks=False):
            return {"decision": "skip", "reason": "not_regular_file"}
        if not any(entry.name.lower().endswith(ext.lower()) for ext in retention["extensions"]):
            return {"decision": "skip", "reason": "extension_not_allowed"}
        stat_result = entry.stat(follow_symlinks=False)
        real = str(Path(entry.path).resolve(strict=True))
        if not _is_within(real, root_real):
            return {"decision": "skip", "reason": "path_escape"}
        age = max(0.0, now - stat_result.st_mtime)
        if age < retention["min_guard_seconds"]:
            return {"decision": "protect", "reason": "minimum_guard_seconds", "size_bytes": stat_result.st_size}
        if age < retention["duration_seconds"]:
            return {"decision": "protect", "reason": "retention_not_reached", "size_bytes": stat_result.st_size}
        return {"decision": "preview", "reason": "executor_not_enabled_p0", "size_bytes": stat_result.st_size}
    except OSError:
        return {"decision": "skip", "reason": "stat_or_path_error"}


def scan_file_logs(policy: Policy, spec: ResourceSpec, budget: Budget, observed_at: float | None = None) -> dict[str, Any]:
    retention = policy.raw["retention"]["file_logs"]
    observed_at = _now() if observed_at is None else observed_at
    root = Path(spec.root)
    result: dict[str, Any] = {
        "resource_id": spec.resource_id,
        "kind": spec.kind,
        "root": spec.root,
        "status": "scanned",
        "project_ownership": "unverified",
        "rows_seen": 0,
        "pages_reported": 0,
        "pagination": "single_pass_no_cursor",
        "bytes_seen": 0,
        "allowed_observed_bytes_lower_bound": 0,
        "protected": {},
        "skipped": {},
        "candidates_preview": [],
        "candidate_bytes": 0,
        "limit_bytes": int(retention["limit_bytes"]),
        "limit_status": "unknown",
        "over_limit": False,
        "scan_complete": False,
        "total_status": "lower_bound",
        "budget_exhausted": None,
    }
    if _is_reparse_point(root) or root.is_symlink():
        result["status"] = "blocked"
        result["reason"] = "root_is_symlink_or_reparse"
        return result
    if not root.exists():
        result["status"] = "blocked"
        result["reason"] = "root_missing"
        return result
    if not root.is_dir():
        result["status"] = "blocked"
        result["reason"] = "root_not_directory"
        return result
    root_real = str(root.resolve())
    ext_config = {"extensions": spec.extensions, **retention}
    candidates = result["candidates_preview"]
    complete = True
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if time.monotonic() >= budget.deadline:
                    result["budget_exhausted"] = "round_budget_seconds"
                    complete = False
                    break
                decision = _file_decision(entry, root_real, now=observed_at, retention=ext_config)
                if decision is None:
                    continue
                size = int(decision.get("size_bytes", 0))
                allowed = decision["decision"] in {"protect", "preview"}
                if result["rows_seen"] + 1 > budget.max_rows_per_round_count:
                    result["budget_exhausted"] = "max_rows_per_round_count"
                    complete = False
                    break
                if allowed and result["bytes_seen"] + size > budget.max_bytes_per_round_bytes:
                    result["budget_exhausted"] = "max_bytes_per_round_bytes"
                    complete = False
                    break
                result["rows_seen"] += 1
                if allowed:
                    result["bytes_seen"] += size
                    result["allowed_observed_bytes_lower_bound"] += size
                if decision["decision"] == "preview":
                    result["candidate_bytes"] += size
                    if len(candidates) >= 100:
                        result["budget_exhausted"] = "candidate_preview_limit_count"
                        complete = False
                        break
                    candidates.append({
                        "path": entry.path,
                        "size_bytes": size,
                        "decision": "defer_p1",
                        "reason": decision["reason"],
                        "open_state": "unverified_p0",
                        "project_ownership": "unverified",
                    })
                elif decision["decision"] == "protect":
                    result["protected"][decision["reason"]] = result["protected"].get(decision["reason"], 0) + 1
                else:
                    result["skipped"][decision["reason"]] = result["skipped"].get(decision["reason"], 0) + 1
    except OSError:
        result["status"] = "blocked"
        result["reason"] = "directory_scan_error"
        result["scan_complete"] = False
        return result
    result["scan_complete"] = complete
    result["pages_reported"] = ((result["rows_seen"] + budget.page_size_count - 1) // budget.page_size_count) if result["rows_seen"] else 0
    result["total_status"] = "complete" if complete else "lower_bound"
    if not complete:
        result["limit_status"] = "unknown_truncated"
    elif result["allowed_observed_bytes_lower_bound"] > result["limit_bytes"]:
        result["limit_status"] = "over_limit"
        result["over_limit"] = True
    else:
        result["limit_status"] = "within_limit"
    return result


def _identity_json(check: IdentityCheck) -> dict[str, Any]:
    return {
        "status": check.status,
        "blocked": check.blocked,
        "host_path_verified": check.host_path_verified,
        "project_resources_verified": check.project_resources_verified,
        "reasons": list(check.reasons),
        "observed": check.observed,
        "resources": check.resources,
    }


def _resource_placeholder(spec: ResourceSpec) -> dict[str, Any]:
    if spec.kind == "file_logs":
        return {
            "resource_id": spec.resource_id,
            "kind": spec.kind,
            "root": spec.root,
            "status": "scanned",
            "project_ownership": "unverified",
        }
    if spec.kind == "container_logs":
        return {
            "resource_id": spec.resource_id,
            "kind": spec.kind,
            "root": spec.root,
            "status": "protected",
            "project_ownership": "unverified",
            "reason": "docker_managed_activity_not_deleted_p0",
        }
    if spec.kind == "pg_inbox":
        return {
            "resource_id": spec.resource_id,
            "kind": spec.kind,
            "root": spec.root,
            "status": "deferred",
            "project_ownership": "unverified",
            "reason": "p2_retention_not_implemented_p0",
        }
    return {
        "resource_id": spec.resource_id,
        "kind": spec.kind,
        "root": spec.root,
        "status": "deferred",
        "project_ownership": "unverified",
        "reason": "p1_executor_not_implemented_p0",
    }


def _stable_binding(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _stable_binding(item) for key, item in value.items() if key not in {"age_seconds", "age", "generated_at", "elapsed_seconds", "idle_seconds",
                           "last_used_at", "cursor_next", "budget"}}
    if isinstance(value, list):
        return [_stable_binding(item) for item in value]
    return value

def _plan_id(policy: Policy, check: IdentityCheck, resource_reports: list[dict[str, Any]], mode: str) -> str:
    material = {
        "policy_sha256": policy.sha256,
        "mode": mode,
        "identity_status": check.status,
        "observed": check.observed,
        "resources": _stable_binding(sorted(resource_reports, key=lambda item: str(item.get("resource_id")))),
    }
    encoded = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_report(policy: Policy, *, probe: HostProbe | None = None, mode: str = "report", layout: ProjectLayout | None = None, run_budget=None, state=None, rotation_index: int | None = None, resource_cursors: dict | None = None, docker_evidence=None,
                 auto_apply_kinds: set[str] | None = None, pg_allowed: bool = True,
                 pg_plan_pins: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Build a read-only report or plan. Never writes a resource or state file."""
    if mode not in {"report", "plan"}:
        raise ValueError("mode must be report or plan")
    from budget import RunBudget
    from evidence import layout_with_evidence
    layout_supplied = layout is not None
    started = time.monotonic()
    run_budget = run_budget or RunBudget.from_policy(policy, now=time.monotonic())
    if layout is None:
        from identity import discovered_layout
        layout = discovered_layout(docker_evidence)
    elif docker_evidence is not None:
        layout = layout_with_evidence(layout, docker_evidence)
    budget = Budget(
        deadline=run_budget.deadline,
        page_size_count=int(policy.raw["budgets"]["page_size_count"]),
        max_rows_per_round_count=int(policy.raw["budgets"]["max_rows_per_round_count"]),
        max_bytes_per_round_bytes=int(policy.raw["budgets"]["max_bytes_per_round_bytes"]),
    )
    check = verify_identity(policy, probe=probe)
    identity_elapsed = time.monotonic() - started
    remaining = budget.deadline - time.monotonic()
    now = _now()
    resources: list[dict[str, Any]] = []
    scan_complete = False
    scan_rounds = 1
    report_rotation = int(rotation_index or 0) % max(1, len(policy.resources))
    disk = DiskSnapshot(policy.capacity_root, None, None, None, None, None, None)
    disk_status, disk_reasons = "blocked", ["identity_or_budget_unverified"]
    if check.blocked:
        for spec in policy.resources:
            item = _resource_placeholder(spec)
            item["status"] = "blocked"
            item["reason"] = "identity_unverified_no_scan"
            resources.append(item)
        status = "blocked"
    elif remaining <= 0:
        for spec in policy.resources:
            item = _resource_placeholder(spec)
            item["status"] = "blocked"
            item["reason"] = "round_budget_seconds"
            resources.append(item)
        disk_status, disk_reasons = "blocked", ["round_budget_seconds"]
        status = "budget_exhausted"
    else:
        disk = snapshot_filesystem(policy.capacity_root)
        disk_status, disk_reasons = classify_disk(disk, policy.raw["thresholds"])
        shared_run = run_budget
        ordered = list(policy.resources)
        if rotation_index is not None and ordered:
            position = int(rotation_index) % len(ordered)
            ordered = ordered[position:] + ordered[:position]
        cursors = resource_cursors if isinstance(resource_cursors, dict) else {}
        for spec in ordered:
            skip_reason = policy.raw.get("skip_resources", {}).get(spec.resource_id)
            if skip_reason:
                resources.append({**_resource_placeholder(spec), "status": "disabled",
                                  "reason": skip_reason, "eligible": []})
                continue
            identity_state = check.resources.get(spec.resource_id, {})
            if identity_state.get("status") != "path_verified":
                item = _resource_placeholder(spec)
                item["status"] = "blocked"
                item["reason"] = identity_state.get("reason") or identity_state.get(
                    "status", "resource_path_unverified")
                item["root_status"] = identity_state.get("status")
                resources.append(item)
                continue
            if (not layout_supplied and spec.kind == "file_logs"
                    and layout.ownership(spec.resource_id, spec.root)["status"] != "verified"):
                resources.append(scan_file_logs(policy, spec, budget, observed_at=now))
                continue
            if layout is not None:
                if spec.kind == "file_logs":
                    from logs import plan_logs
                    item = plan_logs(policy, spec, layout, now=now, deadline=budget.deadline,
                                     max_rows=budget.page_size_count, budget=shared_run,
                                     cursor=cursors.get(spec.resource_id),
                                     spill_dir=(str(state.dir) if state is not None else None),
                                     hold_completed=(state is not None and mode == "plan"))
                    item.setdefault("cursor_used", cursors.get(spec.resource_id))
                    resources.append(item)
                elif spec.kind == "release_assets":
                    from releases import plan_releases
                    live_images = (sorted(docker_evidence.live_image_ids())
                                   if docker_evidence is not None and docker_evidence.references_complete else None)
                    item = plan_releases(policy, spec, layout, live_mounts=None, live_image_ids=live_images,
                                         now=now, deadline=budget.deadline, max_rows=budget.page_size_count,
                                         budget=shared_run, cursor=cursors.get(spec.resource_id),
                                         spill_dir=(str(state.dir) if state is not None else None),
                                         hold_completed=(state is not None and mode == "plan"))
                    item.setdefault("cursor_used", cursors.get(spec.resource_id))
                    resources.append(item)
                elif spec.kind == "backup_sets":
                    from backups import plan_backups
                    item = plan_backups(policy, spec, layout, now=now, deadline=budget.deadline,
                                        max_rows=budget.page_size_count, budget=shared_run,
                                        cursor=cursors.get(spec.resource_id),
                                        spill_dir=(str(state.dir) if state is not None else None),
                                        hold_completed=(state is not None and mode == "plan"))
                    item.setdefault("cursor_used", cursors.get(spec.resource_id))
                    resources.append(item)
                elif spec.kind == "simulator_ledger":
                    from simulator_ledger import plan_simulator_ledger
                    item = plan_simulator_ledger(policy, spec, layout, budget=shared_run, now=now)
                    item.setdefault("cursor_used", cursors.get(spec.resource_id))
                    resources.append(item)
                elif spec.kind == "container_logs":
                    from evidence import container_log_evidence
                    if docker_evidence is None:
                        resources.append({**_resource_placeholder(spec), "status": "blocked",
                                          "reason": "docker_evidence_unavailable"})
                    else:
                        resources.append(container_log_evidence(docker_evidence, policy))
                elif spec.kind == "pg_inbox":
                    from pg_bridge import plan_resource as plan_pg_resource
                    from pg_bridge import verify_pinned_plan
                    pin = (pg_plan_pins or {}).get(spec.resource_id)
                    if pin is not None:
                        item = verify_pinned_plan(policy, pin)
                    else:
                        item = plan_pg_resource(policy, spec, mode=mode, budget=shared_run,
                                                pg_allowed=pg_allowed)
                    item.setdefault("cursor_used", cursors.get(spec.resource_id))
                    resources.append(item)
                elif spec.kind == "build_cache":
                    from docker_cache import plan_docker_cache
                    if docker_evidence is None or not docker_evidence.available:
                        resources.append({**_resource_placeholder(spec), "status": "blocked",
                                          "reason": "docker_evidence_unavailable"})
                    else:
                        inventory = docker_evidence.cache_records
                        live_refs = sorted(docker_evidence.live_image_ids())
                        item = plan_docker_cache(policy, layout, inventory=inventory, live_refs=live_refs,
                                                 now=now, builder_verified=docker_evidence.builder_verified,
                                                 total_cache_bytes=sum(int(row.get("bytes", 0)) for row in inventory),
                                                 live_refs_complete=docker_evidence.references_complete,
                                                 builder_context=docker_evidence.context,
                                                 builder_driver=docker_evidence.builder_driver,
                                                 builder_endpoint=docker_evidence.builder_endpoint)
                        item["root"] = spec.root
                        item["kind"] = spec.kind
                        item["builder"] = docker_evidence.builder
                        item["builder_context"] = docker_evidence.context
                        item["builder_driver"] = docker_evidence.builder_driver
                        item["builder_endpoint"] = docker_evidence.builder_endpoint
                        item["builder_capabilities"] = sorted(docker_evidence.builder_capabilities)
                        resources.append(item)
                else:
                    resources.append(_resource_placeholder(spec))
            elif spec.kind == "file_logs":
                resources.append(scan_file_logs(policy, spec, budget, observed_at=now))
            else:
                resources.append(_resource_placeholder(spec))
        status = disk_status
        if any(r.get("budget_exhausted") for r in resources) and status == "normal":
            status = "budget_exhausted"
        if auto_apply_kinds is not None:
            for resource in resources:
                if resource.get("kind") not in auto_apply_kinds and resource.get("status") == "planned":
                    resource["status"] = "protected"
                    resource["eligible"] = []
                    resource["reason"] = "auto_apply_not_allowed_for_this_resource"
        if resources and all(r.get("status") in {"blocked", "deferred", "protected", "disabled"} for r in resources) and status == "normal":
            status = "blocked"
        paginated_kinds = {"file_logs", "release_assets", "backup_sets"}
        scan_complete = not any(r.get("kind") in paginated_kinds
                                and r.get("pagination") == "pending"
                                and r.get("status") in {"planned", "no_op"}
                                for r in resources)
        if state is not None:
            state.advance_rotation(len(policy.resources))
            report_rotation = state.rotation_index()
            if mode == "plan":
                from budget import spill_clear
                for resource in resources:
                    if resource.get("kind") not in paginated_kinds:
                        continue
                    if resource.get("pagination") == "pending":
                        state.set_resource_cursor(resource["resource_id"], resource.get("cursor_next"))
                    elif resource.get("pagination") == "complete":
                        if scan_complete:
                            state.set_resource_cursor(resource["resource_id"], None)
                            spill_clear(Path(state.dir) / f"pending-{resource['resource_id']}.ndjson")
                        elif isinstance(resource.get("cursor_next"), dict):
                            state.set_resource_cursor(resource["resource_id"], resource.get("cursor_next"))
                current_round = state.scan_round() + 1
                state.set_scan_round(0 if scan_complete else current_round)
        if state is not None and mode == "plan":
            scan_rounds = current_round
    # Coverage is independent from pagination completion: a plan may finish
    # every page it was allowed to read while one resource was never scannable.
    for resource in resources:
        resource["scanned"] = resource.get("status") not in {"blocked", "disabled", "deferred"}
    scanned_ids = [resource["resource_id"] for resource in resources if resource["scanned"]]
    unscanned = [{"resource_id": resource["resource_id"],
                  "status": resource.get("status"),
                  "reason": resource.get("reason")}
                 for resource in resources if not resource["scanned"]]
    coverage = {
        "resources_total": len(policy.resources),
        "resources_scanned": len(scanned_ids),
        "resources_unscanned": len(unscanned),
        "all_resources_scanned": len(scanned_ids) == len(policy.resources),
        "scanned": scanned_ids,
        "unscanned": unscanned,
    }
    report: dict[str, Any] = {
        "schema_version": P0_SCHEMA_VERSION,
        "mode": mode,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "status": status,
        "scan_complete": scan_complete,
        "scan_rounds": scan_rounds,
        "coverage": coverage,
        "blocked_reasons": list(check.reasons) + ([] if not check.blocked else ["identity_unverified"]),
        "policy_sha256": policy.sha256,
        "project_id": policy.raw["project_id"],
        "identity": _identity_json(check),
        "evidence": {
            "docker": ({"status": "collected" if docker_evidence.available else "blocked",
                        "reason": docker_evidence.reason,
                        "context": docker_evidence.context,
                        "context_verified": docker_evidence.context_verified,
                        "daemon_id": docker_evidence.daemon_id,
                        "daemon_verified": docker_evidence.daemon_verified,
                        "builder": docker_evidence.builder,
                        "builder_verified": docker_evidence.builder_verified,
                        "builder_reason": docker_evidence.builder_reason,
                        "references_complete": docker_evidence.references_complete,
                        "references_reason": docker_evidence.references_reason,
                        "containers": len(docker_evidence.containers),
                        "volumes": len(docker_evidence.volumes),
                        "errors": docker_evidence.errors[:20]} if docker_evidence is not None
                       else {"status": "not_collected"}),
        },
        "disk": {
            "root": disk.root,
            "total_bytes": disk.total_bytes,
            "used_bytes": disk.used_bytes,
            "free_bytes": disk.free_bytes,
            "used_ratio": (disk.used_bytes / disk.total_bytes) if disk.total_bytes else None,
            "inode_total": disk.inode_total,
            "inode_used": disk.inode_used,
            "inode_free": disk.inode_free,
            "inode_used_ratio": (disk.inode_used / disk.inode_total) if disk.inode_total else None,
            "status": disk_status,
            "reasons": disk_reasons,
        },
        "growth": {"status": "not_implemented_p0", "samples": "unimplemented", "p1_required": True},
        "hysteresis": {"status": "not_implemented_p0", "p1_required": True},
        "budget": {
            "round_budget_seconds": policy.raw["budgets"]["round_budget_seconds"],
            "page_size_count": budget.page_size_count,
            "max_rows_per_round_count": budget.max_rows_per_round_count,
            "max_bytes_per_round_bytes": budget.max_bytes_per_round_bytes,
            "started_before_identity": True,
            "identity_elapsed_seconds": round(identity_elapsed, 3),
            "remaining_seconds": round(max(0.0, remaining), 3),
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "pagination": "page_incremental",
            "page_size_source": "policy.budgets.page_size_count",
        },
        "resources": resources,
        "rotation_index": report_rotation,
        "actions": [],
        "apply": {
            "status": "requires_confirm",
            "reason": "apply_requires_explicit_plan_confirmation",
            "deleter": "gated_p1",
        },
        "state": {
            "state_dir": policy.state_dir,
            "writes": "disabled_p0",
            "lock": "disabled_p0",
            "audit": "disabled_p0",
        },
    }
    if mode == "plan":
        manifest = plan_guard.build_manifest(
            policy, _identity_json(check), resources,
            budget={key: policy.raw["budgets"][key] for key in
                    ("round_budget_seconds", "page_size_count", "max_rows_per_round_count",
                     "max_bytes_per_round_bytes")},
            now=time.time())
        manifest["scan_complete"] = scan_complete
        manifest["scan_rounds"] = scan_rounds
        report["manifest"] = manifest
        report["content_digest"] = plan_guard.content_digest(manifest)
        report["plan_id"] = plan_guard.plan_id(manifest)
        report["manifest_sha256"] = plan_guard.manifest_sha256(manifest)
        report["expires_at"] = manifest["expires_at"]
    return report


def report_text(report: dict[str, Any]) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
