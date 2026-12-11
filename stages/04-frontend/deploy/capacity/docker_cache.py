#!/usr/bin/env python3
"""P1 project-scoped Docker build-cache planner/executor.

The only supported executor is a bounded prune against an explicitly verified
dedicated buildx builder. There is no system prune, image prune -a, volume
prune or shared-builder cleanup.
"""

from __future__ import annotations

import os
import time
from typing import Any, Callable, Iterable

from identity import Policy, ProjectLayout


class DockerEvidenceUnavailable(RuntimeError):
    pass


def _project_matches(policy: Policy, item_project: str, builder_verified: bool) -> bool:
    configured = str((policy.raw.get("docker") or {}).get("project_prefix") or "powersystem")
    if item_project == "dedicated_builder":
        return builder_verified
    return item_project.startswith(configured)


def _parse_size(value: Any) -> int:
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().upper()
    units = {"B": 1, "KB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3, "TB": 1000 ** 4,
             "KIB": 1024, "MIB": 1024 ** 2, "GIB": 1024 ** 3, "TIB": 1024 ** 4}
    for unit, multiplier in sorted(units.items(), key=lambda pair: len(pair[0]), reverse=True):
        if text.endswith(unit):
            try:
                return int(float(text[:-len(unit)].strip()) * multiplier)
            except ValueError:
                return 0
    try:
        return int(float(text))
    except ValueError:
        return 0


def _parse_last_used(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return __import__("datetime").datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return 0.0


def parse_build_cache_record(item: dict, now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    last = _parse_last_used(item.get("LastUsedAt", item.get("lastUsedAt", item.get("last_used_at", 0))))
    return {
        "id": str(item.get("ID", item.get("id", ""))),
        "kind": "build_cache",
        "bytes": _parse_size(item.get("Size", item.get("size", 0))),
        "idle_seconds": max(0.0, now - last) if last else 0.0,
        "mutable": bool(item.get("Mutable", item.get("mutable", True))),
        "reclaimable": bool(item.get("Reclaimable", item.get("reclaimable", True))),
        "project": str(item.get("Project", item.get("project", "unverified"))),
        "builder": str(item.get("Builder", item.get("builder", ""))),
    }


def collect_build_cache(context: str | None = None, *, builder: str | None = None,
                        budget: Any | None = None) -> list[dict[str, Any]]:
    """Collect official buildx du NDJSON only; never use image ls as cache."""
    import json
    from evidence import docker_prefix, run_bounded
    args = [*docker_prefix()]
    if context:
        args.extend(["--context", context])
    args.extend(["buildx", "du"])
    if builder:
        args.extend(["--builder", builder])
    args.extend(["--format", "json"])
    result = run_bounded(args, timeout=5.0, budget=budget)
    if result["returncode"] != 0:
        raise DockerEvidenceUnavailable(result["stderr"].strip() or "docker buildx du failed")
    records = []
    for line in result["stdout"].splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            record = parse_build_cache_record(item)
            record["project"] = "dedicated_builder"
            record["builder"] = builder or ""
            records.append(record)
    return records


def collect_live_refs(context: str | None = None, *, budget: Any | None = None, evidence: Any | None = None) -> list[str]:
    if evidence is not None:
        refs = evidence.live_image_ids()
        return sorted(refs)
    from evidence import docker_prefix, run_bounded
    prefix = [*docker_prefix()]
    if context:
        prefix.extend(["--context", context])
    result = run_bounded([*prefix, "ps", "-aq", "--no-trunc"], timeout=3.0, budget=budget)
    if result["returncode"] != 0:
        raise DockerEvidenceUnavailable(result["stderr"].strip() or "docker ps failed")
    ids = [line.strip() for line in result["stdout"].splitlines() if line.strip()][:256]
    if not ids:
        return []
    inspect = run_bounded([*prefix, "inspect", "--format", "{{.Image}}|{{.Config.Image}}", *ids],
                          timeout=5.0, budget=budget)
    if inspect["returncode"] != 0:
        raise DockerEvidenceUnavailable(inspect["stderr"].strip() or "docker inspect failed")
    refs: set[str] = set()
    for line in inspect["stdout"].splitlines():
        for value in line.split("|", 1):
            if value.strip():
                refs.add(value.strip())
    return sorted(refs)


def plan_docker_cache(
    policy: Policy,
    layout: ProjectLayout,
    *,
    inventory: Iterable[dict[str, Any]] | None = None,
    live_refs: Iterable[str] | None = None,
    now: float | None = None,
    builder_verified: bool | None = None,
    total_cache_bytes: int | None = None,
    live_refs_complete: bool | None = None,
    builder_context: str | None = None,
    builder_driver: str | None = None,
    builder_endpoint: str | None = None,
) -> dict[str, Any]:
    now = time.time() if now is None else float(now)
    retention = policy.raw["retention"]["build_cache"]
    ownership = layout.ownership("build_cache", layout.expected_root("build_cache") or "")
    configured_builder = str((policy.raw.get("docker") or {}).get("builder") or "")
    result: dict[str, Any] = {
        "resource_id": "build_cache",
        "kind": "build_cache",
        "root": layout.expected_root("build_cache") or "",
        "project_ownership": ownership["status"],
        "builder": configured_builder or None,
        "builder_context": builder_context,
        "builder_driver": builder_driver,
        "builder_endpoint": builder_endpoint,
        "builder_verified": bool(builder_verified) if builder_verified is not None else None,
        "status": "blocked",
        "reason": None,
        "candidates": [],
        "eligible": [],
        "protected": {},
        "deleted": [],
        "reclaim_bytes": 0,
        "total_cache_bytes": 0,
        "limit_bytes": int(retention["limit_bytes"]),
        "idle_seconds": int(retention["idle_seconds"]),
        "required_idle_seconds": int(retention["idle_seconds"]),
        "executor": "builder_scoped_prune",
        "exact_id_delete_supported": False,
    }
    if ownership["status"] != "verified":
        result["reason"] = "project_builder_or_layout_unverified"
        return result
    if inventory is None or live_refs is None:
        result["reason"] = "docker_inventory_or_live_refs_unverified_no_daemon_access"
        return result
    if live_refs_complete is False:
        result["reason"] = "unknown_container_image_reference"
        return result
    verified = builder_verified
    if verified is None:
        # Injected inventories are accepted only when every item names the
        # configured dedicated builder; this keeps unit tests explicit.
        verified = bool(configured_builder) and all(
            str(item.get("builder") or "") in {configured_builder, "powersystem-exclusive"}
            for item in inventory if isinstance(item, dict)
        )
    result["builder_verified"] = bool(verified)
    referenced = {str(item) for item in live_refs}
    project_items: list[dict[str, Any]] = []
    for item in inventory:
        if not isinstance(item, dict):
            continue
        label = str(item.get("id", ""))
        project = str(item.get("project", ""))
        builder = str(item.get("builder") or "")
        if item.get("kind") != "build_cache" or not _project_matches(policy, project, bool(verified)):
            result["protected"]["not_project_build_cache"] = result["protected"].get("not_project_build_cache", 0) + 1
            continue
        if not builder or (configured_builder and builder not in {configured_builder, "powersystem-exclusive"}):
            result["protected"]["builder_identity_unverified"] = result["protected"].get("builder_identity_unverified", 0) + 1
            continue
        item = {**item, "bytes": _parse_size(item.get("bytes", 0))}
        project_items.append(item)
        if label in referenced or item.get("referenced") is True or item.get("pinned") is True:
            result["protected"]["referenced_or_pinned"] = result["protected"].get("referenced_or_pinned", 0) + 1
            continue
        if bool(item.get("mutable", False)):
            result["protected"]["mutable_cache"] = result["protected"].get("mutable_cache", 0) + 1
            continue
        if item.get("reclaimable") is False:
            result["protected"]["not_reclaimable"] = result["protected"].get("not_reclaimable", 0) + 1
            continue
        idle = float(item.get("idle_seconds", 0))
        if idle < int(retention["idle_seconds"]):
            result["protected"]["not_idle_long_enough"] = result["protected"].get("not_idle_long_enough", 0) + 1
            continue
        result["candidates"].append({"id": label, "kind": "build_cache", "bytes": int(item.get("bytes", 0)),
                                      "idle_seconds": idle, "decision": "defer_apply"})
    total = int(total_cache_bytes) if total_cache_bytes is not None else sum(int(item.get("bytes", 0)) for item in project_items)
    result["total_cache_bytes"] = total
    result["candidates"].sort(key=lambda row: row["idle_seconds"], reverse=True)
    limit = int(retention["limit_bytes"])
    selected: list[dict[str, Any]] = []
    remaining = total
    if remaining > limit:
        for candidate in result["candidates"]:
            selected.append(candidate)
            remaining -= candidate["bytes"]
            if remaining <= limit:
                break
    else:
        selected = list(result["candidates"])
    result["eligible"] = selected
    result["reclaim_bytes"] = sum(item["bytes"] for item in selected)
    result["keep_storage_bytes"] = max(0, remaining)
    result["filter_hours"] = max(1, int(retention["idle_seconds"]) // 3600)
    result["status"] = "planned"
    if not selected:
        result["status"] = "no_op"
        result["reason"] = "within_limit_or_no_idle_candidate"
    return result


def apply_docker_cache(plan: dict[str, Any], *, remove: Callable[[str], bool] | None = None,
                       live_refs: Iterable[str] | None = None, evidence: Any | None = None,
                       allow: bool = False, budget: Any | None = None) -> dict[str, Any]:
    if plan.get("status") not in {"planned", "no_op"}:
        return {**plan, "status": "blocked", "reason": plan.get("reason") or "plan_not_applicable"}
    if plan.get("status") == "no_op":
        return {**plan, "status": "no_op"}
    if live_refs is None:
        return {**plan, "status": "blocked", "reason": "apply_requires_verified_live_refs"}
    live = {str(item) for item in live_refs}
    if remove is not None:
        deleted: list[str] = []
        skipped: list[dict[str, str]] = []
        for item in plan.get("candidates", []):
            if item["id"] in live:
                skipped.append({"id": item["id"], "reason": "became_referenced"})
                continue
            try:
                if remove(item["id"]):
                    deleted.append(item["id"])
                else:
                    skipped.append({"id": item["id"], "reason": "remove_refused"})
            except OSError:
                skipped.append({"id": item["id"], "reason": "remove_error"})
        return {**plan, "status": "applied" if not skipped else "partial", "deleted": deleted, "skipped_apply": skipped}
    if not allow:
        return {**plan, "status": "blocked", "reason": "builder_scoped_prune_requires_explicit_allow"}
    builder = str(plan.get("builder") or "")
    if not builder or not plan.get("builder_verified"):
        return {**plan, "status": "blocked", "reason": "dedicated_builder_unverified"}
    if evidence is not None and str(getattr(evidence, "builder", "") or "") != builder:
        return {**plan, "status": "blocked", "reason": "builder_identity_changed"}
    if evidence is not None and not getattr(evidence, "builder_verified", False):
        return {**plan, "status": "blocked", "reason": "dedicated_builder_unverified"}
    context = str(plan.get("builder_context") or "")
    if not context or (evidence is not None and str(getattr(evidence, "context", "") or "") != context):
        return {**plan, "status": "blocked", "reason": "builder_context_changed"}
    if evidence is not None and (str(getattr(evidence, "builder_driver", "") or "") != str(plan.get("builder_driver") or "")
                                or str(getattr(evidence, "builder_endpoint", "") or "") != str(plan.get("builder_endpoint") or "")):
        return {**plan, "status": "blocked", "reason": "builder_endpoint_changed"}
    capabilities = set((evidence.builder_capabilities if evidence is not None else set()) or set())
    if not {"--keep-storage", "--filter", "--force", "--builder"}.issubset(capabilities):
        return {**plan, "status": "blocked", "reason": "buildx_prune_capability_unverified"}
    if any(item["id"] in live for item in plan.get("eligible", [])):
        return {**plan, "status": "blocked", "reason": "candidate_became_referenced"}
    current_records = {str(row.get("id")): row for row in (getattr(evidence, "cache_records", None) or [])
                       if isinstance(row, dict)}
    if evidence is not None and hasattr(evidence, "cache_records") and not current_records:
        return {**plan, "status": "blocked", "reason": "cache_candidate_changed"}
    if current_records:
        for item in plan.get("eligible", []):
            current = current_records.get(str(item.get("id")))
            if (current is None or bool(current.get("mutable", False))
                    or current.get("reclaimable") is False
                    or float(current.get("idle_seconds", 0)) < int(plan.get("required_idle_seconds", plan.get("idle_seconds", 0)))
                    or int(current.get("bytes", 0)) != int(item.get("bytes", 0))):
                return {**plan, "status": "blocked", "reason": "cache_candidate_changed"}
    from evidence import docker_prefix, run_bounded
    command = [*docker_prefix(), "--context", context, "buildx", "prune", "--builder", builder, "--force",
               "--filter", f"until={int(plan.get('filter_hours', 168))}h",
               "--keep-storage", str(int(plan.get("keep_storage_bytes", 0)))]
    try:
        result = run_bounded(command, timeout=10.0, budget=budget)
    except Exception as exc:  # bounded runner raises on timeout/exec failure
        return {**plan, "status": "blocked", "reason": "builder_prune_failed", "error_type": type(exc).__name__}
    if result["returncode"] != 0:
        return {**plan, "status": "blocked", "reason": "builder_prune_failed", "exit_code": result["returncode"]}
    return {**plan, "status": "applied", "deleted": [], "deleted_count_unverified": len(plan.get("eligible", [])),
            "mode": "builder_scoped_prune", "command": command}
