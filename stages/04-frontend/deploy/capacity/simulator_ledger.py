#!/usr/bin/env python3
"""Capacity CLI bridge to the simulator generated-ledger tool.

Read-only report uses the same SQLite tool as the simulator. Apply is offline
only: it requires an explicit CLI allow flag and the managed simulator lease, so
a running simulator or legacy writer can never be bypassed.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from identity import Policy, ProjectLayout, ResourceSpec, validate_ledger_filename, _path_component_violation


def _ledger_module():
    here = Path(__file__).resolve()
    packaged = here.parents[1] / "simulator" / "ledger_maintenance.py"
    source = here.parents[3] / "01-data-chain" / "simulator" / "ledger_maintenance.py"
    module_path = packaged if packaged.parent.exists() or packaged.parent.is_symlink() else source
    if not module_path.is_file() or _path_component_violation(module_path):
        raise RuntimeError("simulator ledger tool missing or redirected")
    spec = importlib.util.spec_from_file_location("capacity_ledger_maintenance", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("simulator ledger tool cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _db_path(layout: ProjectLayout, filename: str = "outbox.sqlite") -> Path:
    return Path(layout.simulator_root) / validate_ledger_filename(filename)


def plan_simulator_ledger(policy: Policy, spec: ResourceSpec, layout: ProjectLayout, *,
                          budget: Any | None = None, now: float | None = None) -> dict[str, Any]:
    from budget import BudgetExhausted
    ownership = layout.ownership(spec.resource_id, spec.root)
    result: dict[str, Any] = {
        "resource_id": spec.resource_id,
        "kind": spec.kind,
        "root": spec.root,
        "project_ownership": ownership["status"],
        "status": "blocked",
        "reason": ownership["reason"],
        "eligible": [],
        "report": None,
        "apply": "offline_lease_and_explicit_allow",
        "strategy_source": "capacity.policy.retention.generated.duration_seconds",
        "online_process_policy": "simulator --generated-retention-days (separate; lease prevents concurrent apply)",
        "auto_apply_allowed": False,
        "cursor_next": None,
    }
    if ownership["status"] != "verified":
        return result
    filename = validate_ledger_filename(policy.raw.get("simulator", {}).get("ledger_filename", "outbox.sqlite"))
    result["ledger_filename"] = filename
    db_path = _db_path(layout, filename)
    if not db_path.is_file():
        result["reason"] = "simulator_ledger_db_missing"
        return result
    days = (int(policy.raw["retention"]["generated"]["duration_seconds"]) + 86399) // 86400
    page = int(policy.raw["budgets"]["page_size_count"])
    batch = min(500, page)
    try:
        module = _ledger_module()
        if budget is not None:
            budget.consume_entry(max(1, batch // 100))
            budget.check_time()
        ledger = module.report(str(db_path), days=days, batch=batch, now=now)
    except BudgetExhausted as exc:
        result["status"] = "blocked"
        result["reason"] = "simulator_ledger_budget_exhausted"
        result["error_type"] = type(exc).__name__
        result["budget_exhausted"] = True
        result["detail"] = str(exc)[:300]
        return result
    except (RuntimeError, sqlite3.Error, OSError) as exc:
        result["status"] = "blocked"
        result["reason"] = "simulator_ledger_report_failed"
        result["error_type"] = type(exc).__name__
        result["budget_exhausted"] = False
        result["detail"] = str(exc)[:300]
        return result
    candidates = ledger.get("candidates") if isinstance(ledger.get("candidates"), list) else []
    result["report"] = {key: ledger.get(key) for key in
                        ("status", "days", "batch", "candidate_count", "auto_vacuum",
                         "incremental_vacuum_available", "needs_offline_rebuild", "query_plan")}
    result["report"]["audit_preview"] = ledger.get("audit_preview", [])
    result["eligible"] = candidates
    result["batch"] = batch
    result["days"] = days
    result["status"] = "planned" if candidates else "no_op"
    if not candidates:
        result["reason"] = "no_eligible_generated_rows"
    return result


def apply_simulator_ledger(resource: dict[str, Any], *, allow: bool = False,
                           budget: Any | None = None) -> dict[str, Any]:
    if not allow:
        return {**resource, "status": "blocked", "reason": "simulator_apply_requires_explicit_allow"}
    if resource.get("status") == "no_op":
        return {**resource, "status": "no_op"}
    if resource.get("status") != "planned":
        return {**resource, "status": "blocked", "reason": resource.get("reason") or "plan_not_applicable"}
    try:
        filename = validate_ledger_filename(resource.get("ledger_filename", "outbox.sqlite"))
        db_path = str(Path(resource["root"]) / filename)
        module = _ledger_module()
        if budget is not None:
            budget.consume_entry()
            budget.check_time()
        expected = [{"device_id": str(item.get("device_id")), "seq": int(item.get("seq")),
                     "ts_ms": int(item.get("ts_ms"))}
                    for item in resource.get("eligible", []) if isinstance(item, dict)]
        outcome = module.apply(db_path, days=int(resource["days"]), batch=int(resource["batch"]),
                               stopped=True, now=None, expected_candidates=expected)
    except (RuntimeError, ValueError, sqlite3.Error, OSError) as exc:
        return {**resource, "status": "blocked", "reason": "simulator_apply_blocked",
                "error_type": type(exc).__name__, "detail": str(exc)[:300]}
    if outcome.get("status") == "no_candidates":
        return {**resource, "status": "no_op", "deleted": 0}
    if outcome.get("status") != "applied":
        return {**resource, "status": "blocked", "reason": "simulator_apply_not_applied",
                "outcome": outcome}
    return {**resource, "status": "applied", "deleted_count": int(outcome.get("deleted", 0)),
            "deleted": [], "outcome": outcome}
