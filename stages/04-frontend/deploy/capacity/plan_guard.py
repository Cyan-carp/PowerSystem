#!/usr/bin/env python3
"""Immutable plan manifest, digest and validation helpers.

The plan file contains a manifest generated before any execution progress is
recorded. The mutable journal only advances progress; it never rewrites the
manifest or its plan identity.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

PLAN_SCHEMA_VERSION = 2
PLAN_TTL_SECONDS = 900
MAX_PLAN_TTL_SECONDS = 3600
MAX_PLAN_BYTES = 16 * 1024 * 1024
VOLATILE_KEYS = {"age_seconds", "age", "idle_seconds", "last_used_at", "generated_at",
                 "elapsed_seconds", "cursor_next", "budget"}


class PlanError(ValueError):
    pass


def _stable(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _stable(item) for key, item in value.items() if key not in VOLATILE_KEYS}
    if isinstance(value, list):
        return [_stable(item) for item in value]
    return value


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _manifest_resource(resource: dict[str, Any]) -> dict[str, Any]:
    keep = {"resource_id", "kind", "root", "status", "reason", "project_ownership",
            "cursor_used", "eligible", "retention_seconds", "limit_bytes", "min_sets_count",
            "min_versions_count", "newest_verified", "verified_sets", "root_identity",
            "live_mounts", "live_image_ids", "builder", "builder_context", "builder_driver",
            "builder_endpoint", "builder_capabilities", "total_cache_bytes", "idle_seconds",
            "days", "batch", "strategy_source", "online_process_policy", "auto_apply_allowed", "ledger_filename",
            "pg_plan_id", "config_sha256", "counts", "pg_budget", "reclaim", "audit_id", "blocked_reasons",
            "requires_execution", "apply", "resource_kind", "executor",
            "filter_hours", "keep_storage_bytes", "reclaim_bytes", "exact_id_delete_supported",
            "production_stack", "live_mount_source", "required_idle_seconds",
            "candidate_identity", "candidate_entries", "candidate_dir_identity"}
    material = {key: resource.get(key) for key in keep}
    if "eligible" in material:
        material["eligible"] = _stable(resource.get("eligible") or [])
    if "newest_verified" in material:
        material["newest_verified"] = _stable(resource.get("newest_verified") or [])
    return _stable(material)


def build_manifest(policy: Any, identity: dict[str, Any], resources: list[dict[str, Any]], *,
                   budget: dict[str, Any], now: float | None = None,
                   ttl_seconds: int = PLAN_TTL_SECONDS) -> dict[str, Any]:
    current = int(time.time()) if now is None else int(now)
    specs = [{"resource_id": spec.resource_id, "kind": spec.kind, "root": spec.root}
             for spec in sorted(policy.resources, key=lambda row: row.resource_id)]
    return {
        "schema_version": PLAN_SCHEMA_VERSION,
        "project_id": policy.raw["project_id"],
        "policy_sha256": policy.sha256,
        "created_at": current,
        "expires_at": current + int(ttl_seconds),
        "identity": {
            "status": identity.get("status"),
            "blocked": identity.get("blocked"),
            "host_path_verified": identity.get("host_path_verified"),
            "observed": identity.get("observed"),
        },
        "budget": {key: budget.get(key) for key in
                   ("round_budget_seconds", "page_size_count", "max_rows_per_round_count",
                    "max_bytes_per_round_bytes")},
        "retention": _stable(policy.raw.get("retention") or {}),
        "docker": _stable(policy.raw.get("docker") or {}),
        "resource_specs": specs,
        "scan_complete": True,
        "scan_rounds": 1,
        "resources": [_manifest_resource(item) for item in
                      sorted(resources, key=lambda row: str(row.get("resource_id")))],
    }


def manifest_sha256(manifest: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(manifest)).hexdigest()


def content_digest(manifest: dict[str, Any]) -> str:
    material = {key: value for key, value in manifest.items() if key not in {"created_at", "expires_at"}}
    return hashlib.sha256(_canonical(material)).hexdigest()


def plan_id(manifest: dict[str, Any]) -> str:
    """Approval identity: full manifest including validity timestamps."""
    return manifest_sha256(manifest)


def load_plan_file(path: str | os.PathLike[str], *, max_bytes: int = MAX_PLAN_BYTES) -> dict[str, Any]:
    target = Path(path)
    try:
        info = os.lstat(target)
    except OSError as exc:
        raise PlanError("plan_file_missing_or_unreadable") from exc
    if os.path.islink(target) or (getattr(info, "st_file_attributes", 0)
                                  & getattr(__import__("stat"), "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
        raise PlanError("plan_file_is_symlink_or_reparse")
    if not os.path.isfile(target):
        raise PlanError("plan_file_not_regular")
    if int(info.st_size) > max_bytes:
        raise PlanError("plan_file_too_large")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(target, flags)
    except OSError as exc:
        raise PlanError("plan_file_open_failed") from exc
    try:
        opened = os.fstat(descriptor)
        if not __import__("stat").S_ISREG(opened.st_mode):
            raise PlanError("plan_file_not_regular")
        if hasattr(os.path, "samestat") and not os.path.samestat(info, opened):
            raise PlanError("plan_file_replaced_during_open")
        if int(opened.st_size) > max_bytes:
            raise PlanError("plan_file_too_large")
        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(descriptor, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise PlanError("plan_file_too_large")
        after = os.fstat(descriptor)
        if int(after.st_size) != int(opened.st_size) or int(after.st_mtime_ns) != int(opened.st_mtime_ns):
            raise PlanError("plan_file_changed_during_read")
        data = b"".join(chunks)
    finally:
        os.close(descriptor)
    try:
        text = data.decode("utf-8")
        value = json.loads(text)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise PlanError("plan_file_invalid_json") from exc
    if not isinstance(value, dict):
        raise PlanError("plan_file_not_object")
    return value


def _norm(path: Any) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def validate_plan(plan: dict[str, Any], policy: Any, current_identity: dict[str, Any], *,
                  now: float | None = None, budget: dict[str, Any] | None = None,
                  require_content_digest: bool = True) -> None:
    """Validate structure, digest, TTL, identity, budget and immutable roots."""
    current = time.time() if now is None else float(now)
    if not isinstance(plan, dict) or plan.get("mode") != "plan":
        raise PlanError("plan_mode_invalid")
    manifest = plan.get("manifest")
    if not isinstance(manifest, dict):
        raise PlanError("plan_manifest_missing")
    if manifest.get("schema_version") != PLAN_SCHEMA_VERSION:
        raise PlanError("plan_schema_mismatch")
    if not isinstance(plan.get("plan_id"), str) or plan["plan_id"] != plan_id(manifest):
        raise PlanError("plan_id_digest_mismatch")
    if not isinstance(plan.get("manifest_sha256"), str) or plan["manifest_sha256"] != manifest_sha256(manifest):
        raise PlanError("plan_manifest_digest_mismatch")
    if plan.get("content_digest") is not None:
        if not isinstance(plan.get("content_digest"), str) or plan["content_digest"] != content_digest(manifest):
            raise PlanError("plan_content_digest_mismatch")
    elif require_content_digest:
        raise PlanError("plan_content_digest_missing")
    expires = manifest.get("expires_at")
    created = manifest.get("created_at")
    if not isinstance(expires, int) or not isinstance(created, int):
        raise PlanError("plan_validity_missing")
    if current > expires:
        raise PlanError("plan_expired")
    if created > current + 300:
        raise PlanError("plan_created_in_future")
    if expires <= created or expires - created > MAX_PLAN_TTL_SECONDS:
        raise PlanError("plan_ttl_invalid")
    if manifest.get("policy_sha256") != policy.sha256:
        raise PlanError("plan_policy_changed")
    expected_budget = budget if budget is not None else {
        key: policy.raw["budgets"][key] for key in
        ("round_budget_seconds", "page_size_count", "max_rows_per_round_count", "max_bytes_per_round_bytes")}
    if manifest.get("budget") != {key: expected_budget.get(key) for key in
                                  ("round_budget_seconds", "page_size_count", "max_rows_per_round_count",
                                   "max_bytes_per_round_bytes")}:
        raise PlanError("plan_budget_changed")
    if plan.get("scan_complete") is not None and plan.get("scan_complete") != manifest.get("scan_complete"):
        raise PlanError("plan_scan_state_changed")
    if plan.get("scan_rounds") is not None and plan.get("scan_rounds") != manifest.get("scan_rounds"):
        raise PlanError("plan_scan_rounds_changed")
    if manifest.get("retention") != _stable(policy.raw.get("retention") or {}):
        raise PlanError("plan_retention_changed")
    if manifest.get("docker") != _stable(policy.raw.get("docker") or {}):
        raise PlanError("plan_docker_identity_changed")
    identity = manifest.get("identity")
    if not isinstance(identity, dict) or identity.get("host_path_verified") is not True or identity.get("blocked") is not False:
        raise PlanError("plan_identity_unverified")
    if identity.get("observed") != current_identity.get("observed"):
        raise PlanError("plan_identity_changed")
    specs = manifest.get("resource_specs")
    expected_specs = [{"resource_id": spec.resource_id, "kind": spec.kind, "root": spec.root}
                      for spec in sorted(policy.resources, key=lambda row: row.resource_id)]
    if not isinstance(specs, list) or len(specs) != len(expected_specs):
        raise PlanError("plan_resource_specs_changed")
    for actual, expected in zip(specs, expected_specs):
        if (actual.get("resource_id") != expected["resource_id"]
                or actual.get("kind") != expected["kind"]
                or _norm(actual.get("root")) != _norm(expected["root"])):
            raise PlanError("plan_resource_root_changed")
    resources = manifest.get("resources")
    if not isinstance(resources, list) or len(resources) != len(expected_specs):
        raise PlanError("plan_resources_changed")
    seen = set()
    for item in resources:
        if not isinstance(item, dict) or item.get("resource_id") not in {s["resource_id"] for s in expected_specs}:
            raise PlanError("plan_resource_unknown")
        if item["resource_id"] in seen:
            raise PlanError("plan_resource_duplicate")
        seen.add(item["resource_id"])
        spec = next(s for s in expected_specs if s["resource_id"] == item["resource_id"])
        if _norm(item.get("root")) != _norm(spec["root"]) or item.get("kind") != spec["kind"]:
            raise PlanError("plan_resource_root_or_kind_changed")
        if not isinstance(item.get("eligible", []), list):
            raise PlanError("plan_candidates_invalid")
    if seen != {s["resource_id"] for s in expected_specs}:
        raise PlanError("plan_resources_incomplete")

def validate_progress(progress: dict[str, Any], manifest: dict[str, Any]) -> None:
    """Ensure mutable journal progress only removes manifest candidates."""
    if not isinstance(progress, dict) or not isinstance(progress.get("resources"), list):
        raise PlanError("journal_progress_invalid")
    manifest_resources = {item.get("resource_id"): item for item in manifest.get("resources", [])
                          if isinstance(item, dict)}
    seen = set()
    for resource in progress["resources"]:
        if not isinstance(resource, dict) or resource.get("resource_id") not in manifest_resources:
            raise PlanError("journal_resource_not_in_manifest")
        base = manifest_resources[resource["resource_id"]]
        if resource["resource_id"] in seen:
            raise PlanError("journal_resource_duplicate")
        seen.add(resource["resource_id"])
        if resource.get("kind") != base.get("kind") or _norm(resource.get("root")) != _norm(base.get("root")):
            raise PlanError("journal_resource_root_or_kind_changed")
        projected = _manifest_resource(resource)
        approved = _manifest_resource(base)
        mutable = {"eligible", "counts", "pg_budget", "reclaim", "audit_id", "root"}
        for key in sorted(set(approved) - mutable):
            if projected.get(key) != approved.get(key):
                raise PlanError("journal_executor_binding_changed:" + key)
        allowed = {_canonical(_stable(item)) for item in base.get("eligible", []) if isinstance(item, dict)}
        for candidate in resource.get("eligible", []):
            if not isinstance(candidate, dict) or _canonical(_stable(candidate)) not in allowed:
                raise PlanError("journal_candidate_not_in_manifest")

