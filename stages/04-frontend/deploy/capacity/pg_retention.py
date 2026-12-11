"""Bounded bridge to the independently gated Go PG retention command.

Configuration comes only from the current trusted policy, never a plan file.
This bridge does not scan PG volumes, install migrations or write health gates.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from budget import BudgetExhausted
from evidence import EvidenceError, run_bounded
from identity import _path_component_violation

CONFIG_KEYS = frozenset({"enabled", "binary", "binary_sha256", "state_dir",
                         "dsn_env", "success_days", "quarantined_days"})
HEX = re.compile(r"^[0-9a-f]{64}$")
AUDIT = re.compile(r"^[1-9][0-9]{0,18}/[0-9]{4}-[0-9]{2}-[0-9]{2}/[1-9][0-9]{0,18}$")
ENV = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
TOKEN = re.compile(r"^[a-z][a-z0-9_]{0,79}$")
MAX_BINARY_BYTES = 128 * 1024 * 1024
MAX_OUTPUT_BYTES = 64 * 1024
SAFE_REASONS = frozenset("""
database_not_configured invalid_arguments state_directory_required
state_directory_unavailable unsafe_state_path retention_already_running_or_lock_unavailable
confirmed_plan_required confirmed_plan_unavailable confirmed_plan_mismatch
database_configuration_invalid database_connection_failed plan_persistence_failed
result_persistence_failed sealed_policy_mismatch audit_summary_invalid
retention_isolation_unsupported candidate_day_budget_exhausted query_or_lock_budget_exhausted
invalid_retention_policy invalid_or_expired_plan invalid_plan_day database_identity_unavailable
retention_migration_not_prepared database_identity_mismatch business_maintenance_closed
retention_paused_health_or_space retention_indexes_not_prepared retention_write_fence_missing
unknown_inbox_foreign_key day_inside_retention device_day_scan_budget
unfinished_hold_or_recent_neighbor no_day_samples energy_recalculation_pending
energy_quality_unverified availability_quality_unverified no_candidate_day
deleted_identity_fragment_budget plan_identity_changed plan_source_changed
delete_count_mismatch database_operation_failed
""".split())


def _blocked(reason: str, *, config_sha256: str = "", status: str = "blocked") -> dict:
    return {"schema_version": 1, "resource_id": "pg_inbox", "status": status,
            "counts": {}, "budget": {}, "reclaim": {"os_bytes_released": 0},
            "blocked_reasons": [reason], "config_sha256": config_sha256}


def _config(raw: Any) -> dict:
    if not isinstance(raw, dict) or set(raw) - CONFIG_KEYS:
        raise ValueError("invalid_config")
    if type(raw.get("enabled", False)) is not bool:
        raise ValueError("invalid_config")
    result = dict(raw)
    result.setdefault("enabled", False)
    result.setdefault("dsn_env", "CAPACITY_DATABASE_URL")
    result.setdefault("success_days", 30)
    result.setdefault("quarantined_days", 90)
    if not isinstance(result["dsn_env"], str) or not ENV.fullmatch(result["dsn_env"]):
        raise ValueError("invalid_config")
    for key, minimum in (("success_days", 30), ("quarantined_days", 90)):
        if type(result[key]) is not int or not minimum <= result[key] <= 36500:
            raise ValueError("invalid_config")
    if result["enabled"]:
        for key in ("binary", "state_dir"):
            if not isinstance(result.get(key), str) or not Path(result[key]).is_absolute():
                raise ValueError("invalid_config")
        if not isinstance(result.get("binary_sha256"), str) or not HEX.fullmatch(result["binary_sha256"]):
            raise ValueError("invalid_config")
    return result


def config_fingerprint(raw: dict) -> str:
    """Hash validated configuration, including the binary pin, never DSN values."""
    value = _config(raw)
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _verify_paths(config: dict, budget: Any) -> None:
    binary, state = Path(config["binary"]), Path(config["state_dir"])
    if _path_component_violation(binary) or _path_component_violation(state):
        raise ValueError("unsafe_path")
    info = binary.lstat()
    directory = state.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_BINARY_BYTES:
        raise ValueError("unsafe_binary")
    if not stat.S_ISDIR(directory.st_mode) or state.parent == state:
        raise ValueError("unsafe_state")
    if binary.is_relative_to(state):
        raise ValueError("unsafe_state")
    if os.name != "nt" and ((directory.st_mode & 0o077) or (info.st_mode & 0o022)):
        raise ValueError("unsafe_permissions")
    digest = hashlib.sha256()
    with binary.open("rb") as handle:
        opened = os.fstat(handle.fileno())
        if not os.path.samestat(info, opened):
            raise ValueError("binary_changed")
        size = 0
        while chunk := handle.read(65536):
            size += len(chunk)
            if size > MAX_BINARY_BYTES:
                raise ValueError("binary_too_large")
            if budget is not None:
                budget.consume_hash(len(chunk))
            digest.update(chunk)
        after = os.fstat(handle.fileno())
    if (size != info.st_size or after.st_mtime_ns != opened.st_mtime_ns
            or not os.path.samestat(info, binary.lstat())
            or digest.hexdigest() != config["binary_sha256"]):
        raise ValueError("binary_pin_mismatch")


def _protocol(raw: str, returncode: int, mode: str, confirmed: str | None) -> dict:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate_json_key")
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=unique)
    required = {"schema_version", "resource_id", "status", "counts", "budget", "reclaim", "blocked_reasons"}
    if (not isinstance(value, dict) or not required <= set(value)
            or set(value) - required - {"plan_id", "audit_id"}
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or value["resource_id"] != "pg_inbox"):
        raise ValueError("invalid_protocol")
    status = value["status"]
    allowed = {"blocked", "disabled", "budget_exhausted", {"report": "report", "plan": "planned", "apply": "applied"}[mode]}
    if status not in allowed or (returncode != 0 and status not in {"blocked", "disabled"}):
        raise ValueError("invalid_protocol")
    for name in ("counts", "budget"):
        numbers = value[name]
        if (not isinstance(numbers, dict) or len(numbers) > 32
                or any(not isinstance(k, str) or not TOKEN.fullmatch(k)
                       or type(v) is not int or not 0 <= v <= 2**63 - 1 for k, v in numbers.items())):
            raise ValueError("invalid_protocol")
    reasons = value["blocked_reasons"]
    # Go may emit nil slices as null. Only fixed reason codes cross this boundary.
    if reasons is None:
        reasons = []
    if not isinstance(reasons, list) or len(reasons) > 32 or any(r not in SAFE_REASONS for r in reasons):
        raise ValueError("invalid_protocol")
    value["blocked_reasons"] = reasons
    if status in {"blocked", "disabled"} and not reasons:
        raise ValueError("invalid_protocol")
    for key, pattern in (("plan_id", HEX), ("audit_id", AUDIT)):
        if key in value and (not isinstance(value[key], str) or not pattern.fullmatch(value[key])):
            raise ValueError("invalid_protocol")
    if status == "planned" and "plan_id" not in value:
        raise ValueError("invalid_protocol")
    if mode == "apply" and status in {"applied", "budget_exhausted"} and value.get("plan_id") != confirmed:
        raise ValueError("invalid_protocol")
    reclaim = value["reclaim"]
    if not isinstance(reclaim, dict) or set(reclaim) - {"os_bytes_released", "physical_rewrite", "internal_reuse", "relation_bytes"}:
        raise ValueError("invalid_protocol")
    if reclaim.get("os_bytes_released") != 0 or type(reclaim["os_bytes_released"]) is not int:
        raise ValueError("invalid_protocol")
    for key in ("relation_bytes",):
        if key in reclaim and (type(reclaim[key]) is not int or not 0 <= reclaim[key] <= 2**63 - 1):
            raise ValueError("invalid_protocol")
    for key, expected in (("physical_rewrite", "not_performed"), ("internal_reuse", "eligible_after_mvcc_cleanup")):
        if key in reclaim and reclaim[key] != expected:
            raise ValueError("invalid_protocol")
    return value


def invoke_pg(config: dict, *, mode: str, budget: Any = None, confirm_plan: str | None = None) -> dict:
    """Invoke one pinned command; all failures return fixed, credential-free codes.

    A pre-created private state directory is required. Its independence from all
    resource roots and the lifetime of its parent path are the policy owner's
    responsibility. A killed command can leave a PG lease; never remove it here.
    """
    fingerprint = ""
    try:
        if mode not in {"report", "plan", "apply"}:
            return _blocked("pg_invalid_mode")
        validated = _config(config)
        fingerprint = config_fingerprint(validated)
        if not validated["enabled"]:
            return _blocked("pg_not_configured", config_sha256=fingerprint, status="disabled")
        if mode == "apply" and (not isinstance(confirm_plan, str) or not HEX.fullmatch(confirm_plan)):
            return _blocked("pg_confirmed_plan_required", config_sha256=fingerprint)
        if not os.environ.get(validated["dsn_env"]):
            return _blocked("database_not_configured", config_sha256=fingerprint, status="disabled")
        _verify_paths(validated, budget)
        argv = [validated["binary"], "--mode", mode, "--dsn-env", validated["dsn_env"],
                "--state-dir", validated["state_dir"], "--success-days", str(validated["success_days"]),
                "--quarantined-days", str(validated["quarantined_days"])]
        if mode == "apply":
            argv += ["--confirm-plan", confirm_plan]
        result = run_bounded(argv, timeout=30, max_output=MAX_OUTPUT_BYTES, budget=budget)
        output = _protocol(result["stdout"], result["returncode"], mode, confirm_plan)
        output["config_sha256"] = fingerprint
        return output
    except BudgetExhausted:
        return _blocked("pg_round_budget_exhausted", config_sha256=fingerprint)
    except EvidenceError:
        return _blocked("pg_command_failed_or_timed_out", config_sha256=fingerprint)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return _blocked("pg_configuration_or_protocol_invalid", config_sha256=fingerprint)
