#!/usr/bin/env python3
"""Thin, fail-closed bridge to the main-owner PG retention adapter.

The adapter module is owned by the PG/main-control task. Capacity never imports
it at module import time, never accepts executable/DSN/config from a plan file,
and never scans or deletes database volume files.
"""

from __future__ import annotations

import importlib
import os
from typing import Any

from identity import Policy, ResourceSpec

PG_RESULT_KEYS = ("schema_version", "resource_id", "status", "plan_id", "counts", "budget",
                  "reclaim", "blocked_reasons", "audit_id")


def _adapter():
    try:
        module = importlib.import_module(os.environ.get("CAPACITY_PG_MODULE", "pg_retention"))
    except ImportError:
        return None
    return module if hasattr(module, "invoke_pg") else None


def invoke(policy: Policy, *, mode: str, budget: Any | None = None,
           confirm_plan: str | None = None) -> dict[str, Any]:
    config = policy.raw.get("pg")
    if not isinstance(config, dict):
        return {"schema_version": 1, "resource_id": "pg_inbox", "status": "blocked",
                "reason": "pg_retention_not_configured", "blocked_reasons": ["pg_retention_not_configured"]}
    if not config.get("enabled"):
        return {"schema_version": 1, "resource_id": "pg_inbox", "status": "disabled",
                "reason": "pg_retention_disabled", "blocked_reasons": ["pg_retention_disabled"]}
    adapter = _adapter()
    if adapter is None:
        return {"schema_version": 1, "resource_id": "pg_inbox", "status": "blocked",
                "reason": "pg_adapter_missing", "blocked_reasons": ["pg_adapter_missing"]}
    if budget is not None:
        budget.check_time()
        budget.consume_entry()
    try:
        fingerprint = adapter.config_fingerprint(config) if hasattr(adapter, "config_fingerprint") else None
        result = adapter.invoke_pg(config, mode=mode, budget=budget, confirm_plan=confirm_plan)
    except Exception as exc:  # adapter failures are mapped, never printed raw
        return {"schema_version": 1, "resource_id": "pg_inbox", "status": "blocked",
                "reason": "pg_adapter_error", "error_type": type(exc).__name__,
                "blocked_reasons": ["pg_adapter_error"]}
    if not isinstance(result, dict):
        return {"schema_version": 1, "resource_id": "pg_inbox", "status": "blocked",
                "reason": "pg_adapter_protocol_error", "blocked_reasons": ["pg_adapter_protocol_error"]}
    if result.get("resource_id") not in (None, "pg_inbox"):
        return {"schema_version": 1, "resource_id": "pg_inbox", "status": "blocked",
                "reason": "pg_adapter_resource_mismatch", "blocked_reasons": ["pg_adapter_resource_mismatch"]}
    if result.get("status") not in {"planned", "applied", "no_op", "blocked", "disabled", "report",
                                  "budget_exhausted", "partial"}:
        return {"schema_version": 1, "resource_id": "pg_inbox", "status": "blocked",
                "reason": "pg_adapter_status_invalid", "blocked_reasons": ["pg_adapter_status_invalid"]}
    if fingerprint is not None and result.get("config_sha256") != fingerprint:
        return {"schema_version": 1, "resource_id": "pg_inbox", "status": "blocked",
                "reason": "pg_config_fingerprint_mismatch",
                "blocked_reasons": ["pg_config_fingerprint_mismatch"]}
    if fingerprint is not None:
        result["config_sha256"] = fingerprint
    return result


def plan_resource(policy: Policy, spec: ResourceSpec, *, mode: str, budget: Any | None = None,
                  pg_allowed: bool = True) -> dict[str, Any]:
    base: dict[str, Any] = {
        "resource_id": spec.resource_id,
        "kind": spec.kind,
        "root": spec.root,
        "project_ownership": "verified_by_policy",
        "status": "blocked",
        "reason": None,
        "eligible": [],
        "requires_execution": False,
        "apply": "pg_external_cli_current_policy_config_only",
        "pg_plan_id": None,
        "config_sha256": None,
        "counts": None,
        "pg_budget": None,
        "reclaim": None,
        "audit_id": None,
    }
    if not pg_allowed:
        base["reason"] = "pg_auto_schedule_not_allowed"
        base["blocked_reasons"] = ["pg_auto_schedule_not_allowed"]
        return base
    result = invoke(policy, mode=mode, budget=budget)
    status = result.get("status")
    base.update({
        "status": "planned" if status in {"planned", "report"} else status,
        "requires_execution": status in {"planned", "report"},
        "reason": (result.get("reason") or (result.get("blocked_reasons") or [None])[0]),
        "pg_plan_id": result.get("plan_id"),
        "config_sha256": result.get("config_sha256"),
        "counts": result.get("counts"),
        "pg_budget": result.get("budget"),
        "reclaim": result.get("reclaim"),
        "audit_id": result.get("audit_id"),
        "budget": result.get("budget"),
        "blocked_reasons": list(result.get("blocked_reasons") or []),
        "schema_version": result.get("schema_version", 1),
    })
    return base


def apply_resource(policy: Policy, resource: dict[str, Any], *, budget: Any | None = None) -> dict[str, Any]:
    plan_id = resource.get("pg_plan_id")
    if not isinstance(plan_id, str) or not plan_id:
        return {**resource, "status": "blocked", "reason": "pg_plan_id_missing"}
    result = invoke(policy, mode="apply", budget=budget, confirm_plan=plan_id)
    status = result.get("status")
    if status in {"applied", "no_op"}:
        return {**resource, "status": status, "counts": result.get("counts"),
                "reclaim": result.get("reclaim"), "audit_id": result.get("audit_id"),
                "config_sha256": result.get("config_sha256"), "deleted": []}
    if status in {"budget_exhausted", "partial"}:
        return {**resource, "status": "partial",
                "reason": "pg_budget_exhausted" if status == "budget_exhausted" else "pg_partial",
                "counts": result.get("counts"), "reclaim": result.get("reclaim"),
                "audit_id": result.get("audit_id"), "pg_budget": result.get("budget"),
                "blocked_reasons": list(result.get("blocked_reasons") or []),
                "deleted": []}
    return {**resource, "status": "blocked", "reason": result.get("reason") or "pg_apply_blocked",
            "blocked_reasons": list(result.get("blocked_reasons") or []),
            "counts": result.get("counts"), "reclaim": result.get("reclaim"),
            "audit_id": result.get("audit_id")}

def verify_pinned_plan(policy: Policy, pin: dict[str, Any]) -> dict[str, Any]:
    """Reuse the approved PG child plan without creating or overwriting one."""
    config = policy.raw.get("pg")
    if not isinstance(config, dict):
        return {**pin, "status": "blocked", "reason": "pg_retention_not_configured",
                "requires_execution": False}
    if not config.get("enabled"):
        return {**pin, "status": "disabled", "reason": "pg_retention_disabled", "eligible": [],
                "requires_execution": False}
    adapter = _adapter()
    if adapter is None:
        return {**pin, "status": "blocked", "reason": "pg_adapter_missing", "eligible": [],
                "requires_execution": False}
    try:
        fingerprint = adapter.config_fingerprint(config) if hasattr(adapter, "config_fingerprint") else None
    except Exception as exc:
        return {**pin, "status": "blocked", "reason": "pg_config_fingerprint_failed", "eligible": [],
                "requires_execution": False}
    if fingerprint is not None and pin.get("config_sha256") != fingerprint:
        return {**pin, "status": "blocked", "reason": "pg_config_fingerprint_mismatch", "eligible": [],
                "requires_execution": False}
    if not isinstance(pin.get("pg_plan_id"), str) or not pin.get("pg_plan_id"):
        return {**pin, "status": "blocked", "reason": "pg_plan_id_missing", "eligible": [],
                "requires_execution": False}
    result = dict(pin)
    result.update({"status": "planned", "reason": None, "eligible": [],
                   "requires_execution": True,
                   "apply": "pg_external_cli_current_policy_config_only"})
    return result

