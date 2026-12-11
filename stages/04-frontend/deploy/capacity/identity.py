#!/usr/bin/env python3
"""P0 capacity policy and identity checks.

This module is read-only. It validates the versioned JSON policy, rejects
unknown keys/units, and verifies observed host/filesystem/resource identity
against the policy. A declared policy value is never treated as a verified
runtime fact.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import re
import stat as stat_module
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
PROJECT_ID = "powersystem"

RESOURCE_KINDS = {
    "application_logs": "file_logs",
    "runtime_releases": "release_assets",
    "backup_sets": "backup_sets",
    "simulator_generated": "simulator_ledger",
    "pg_inbox": "pg_inbox",
    "container_logs": "container_logs",
    "build_cache": "build_cache",
}

TOP_KEYS = {
    "schema_version",
    "project_id",
    "identity",
    "schedule",
    "state",
    "budgets",
    "thresholds",
    "retention",
    "resources",
    "docker",
    "simulator",
    "pg",
    "skip_resources",
}
DOCKER_KEYS = {"context", "builder", "driver", "endpoint", "project_prefix",
               "daemon_id", "context_endpoint"}
IDENTITY_KEYS = {"hostname", "machine_id_sha256", "capacity_root", "filesystem_id"}
STATE_KEYS = {"state_dir", "audit_retention_seconds", "audit_limit_bytes"}
BUDGET_KEYS = {
    "round_budget_seconds",
    "page_size_count",
    "max_rows_per_round_count",
    "max_bytes_per_round_bytes",
}
THRESHOLD_KEYS = {
    "warning_used_ratio",
    "warning_free_bytes",
    "critical_used_ratio",
    "critical_free_bytes",
    "emergency_used_ratio",
    "emergency_free_bytes",
    "warning_inode_ratio",
    "critical_inode_ratio",
    "emergency_inode_ratio",
    "hysteresis_ratio",
}
SCHEDULE_KEYS = {"auto_apply_enabled", "auto_apply_pg_enabled", "sample_interval_seconds", "normal_maintenance_interval_seconds", "high_water_dwell_seconds", "high_water_maintenance_interval_seconds"}
PG_KEYS = {"enabled", "binary", "binary_sha256", "state_dir", "dsn_env", "success_days", "quarantined_days"}
RETENTION_KEYS = {
    "file_logs": {"duration_seconds", "limit_bytes", "min_guard_seconds"},
    "runtime_releases": {"min_versions_count", "duration_seconds"},
    "backup_sets": {"min_sets_count", "duration_seconds"},
    "generated": {"duration_seconds"},
    "pg_success": {"duration_seconds"},
    "pg_quarantined": {"duration_seconds"},
    "build_cache": {"idle_seconds", "limit_bytes"},
    "container_logs": {"max_size_bytes", "max_files_count"},
}


class PolicyError(ValueError):
    """The policy is structurally invalid or requests an unapproved capability."""


class IdentityError(ValueError):
    """Observed host/filesystem/resource identity does not match the policy."""


@dataclass(frozen=True)
class ResourceSpec:
    resource_id: str
    kind: str
    root: str
    extensions: tuple[str, ...]


@dataclass(frozen=True)
class Policy:
    raw: dict[str, Any]
    sha256: str
    resources: tuple[ResourceSpec, ...]
    state_dir: str
    capacity_root: str


@dataclass(frozen=True)
class HostProbe:
    hostname: str
    machine_id_sha256: str | None
    filesystem_id: str | None
    platform_name: str


@dataclass(frozen=True)
class IdentityCheck:
    status: str
    blocked: bool
    host_path_verified: bool
    project_resources_verified: bool
    reasons: tuple[str, ...]
    observed: dict[str, Any]
    resources: dict[str, dict[str, Any]]


PROJECT_ROOT = "/opt/powersystem"
PRODUCTION_STACK_REL = "runtime/production-stack"
APPLICATION_LOG_ROOT = "/var/log/powersystem"
BACKUP_ROOT = "/var/backups/powersystem"
SIMULATOR_VOLUME_ROOT = "/var/lib/docker/volumes/powersystem-stage4_simulator-state/_data"
CONTAINER_LOG_ROOT = "/var/lib/docker/containers"
DOCKER_ROOT = "/var/lib/docker"


@dataclass(frozen=True)
class ProjectLayout:
    """Code-fixed project layout; policy may change budgets, not these roots."""

    root: str
    production_stack: str
    releases: str
    log_root: str
    backup_root: str
    simulator_root: str
    docker_root: str = DOCKER_ROOT
    verified_resources: frozenset[str] = frozenset()

    def expected_root(self, resource_id: str) -> str | None:
        return {
            "application_logs": self.log_root,
            "runtime_releases": self.releases,
            "backup_sets": self.backup_root,
            "simulator_generated": self.simulator_root,
            "container_logs": os.path.join(self.docker_root, "containers"),
            "build_cache": self.docker_root,
            "pg_inbox": None,
        }.get(resource_id)

    def ownership(self, resource_id: str, root: str) -> dict[str, str]:
        expected = self.expected_root(resource_id)
        if expected is None:
            return {"status": "unverified", "reason": "database_identity_required_p2"}
        if _norm(root) != _norm(expected):
            return {"status": "unverified", "reason": "root_not_code_fixed_layout"}
        if resource_id not in self.verified_resources:
            return {"status": "unverified", "reason": "project_ownership_evidence_missing"}
        return {"status": "verified", "reason": "fixed_layout_and_evidence"}


def layout_from_root(root: str) -> ProjectLayout:
    return ProjectLayout(
        root=root,
        production_stack=os.path.join(root, "runtime", "production-stack"),
        releases=os.path.join(root, "runtime", "production-stack", "releases"),
        log_root=os.path.join(root, "var", "log", "powersystem"),
        backup_root=os.path.join(root, "var", "backups", "powersystem"),
        simulator_root=os.path.join(root, "var", "lib", "docker", "volumes",
                                    "powersystem-stage4_simulator-state", "_data"),
        docker_root=os.path.join(root, "var", "lib", "docker"),
    )


def default_layout() -> ProjectLayout:
    override = os.environ.get("CAPACITY_LAYOUT_ROOT")
    if override:
        return layout_from_root(override)
    return ProjectLayout(
        root=PROJECT_ROOT,
        production_stack=os.path.join(PROJECT_ROOT, PRODUCTION_STACK_REL),
        releases=os.path.join(PROJECT_ROOT, PRODUCTION_STACK_REL, "releases"),
        log_root=APPLICATION_LOG_ROOT,
        backup_root=BACKUP_ROOT,
        simulator_root=SIMULATOR_VOLUME_ROOT,
    )


def discovered_layout(docker: Any | None = None) -> ProjectLayout:
    """Default layout plus evidence-backed project ownership.

    Release ownership is proven by the active pointer, release directory and its
    manifest. Other resources require Docker/mount/volume evidence supplied by
    the caller; mkdir or a JSON declaration is never enough.
    """
    layout = default_layout()
    verified: set[str] = set()
    active_path = Path(layout.production_stack, "active.json")
    if active_path.is_file() and Path(layout.releases).is_dir():
        try:
            active = json.loads(active_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            active = None
        release = active.get("release") if isinstance(active, dict) else None
        if isinstance(release, str) and (Path(layout.releases) / release / "manifest.json").is_file():
            verified.add("runtime_releases")
    base = ProjectLayout(
        root=layout.root, production_stack=layout.production_stack,
        releases=layout.releases, log_root=layout.log_root,
        backup_root=layout.backup_root, simulator_root=layout.simulator_root,
        docker_root=layout.docker_root, verified_resources=frozenset(verified),
    )
    if docker is not None:
        from evidence import layout_with_evidence
        return layout_with_evidence(base, docker)
    return base


def _no_duplicate_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise PolicyError(f"duplicate policy key: {key}")
        result[key] = value
    return result


def _require_dict(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PolicyError(f"{where} must be an object")
    return value


def _reject_unknown(value: dict[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise PolicyError(f"{where} has unknown key(s): {', '.join(unknown)}")


def _require_string(value: Any, where: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise PolicyError(f"{where} must be a non-empty string")
    return value


def _require_number(
    value: Any,
    where: str,
    *,
    integer: bool = False,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PolicyError(f"{where} must be a number")
    if not math.isfinite(float(value)):
        raise PolicyError(f"{where} must be finite")
    if integer and type(value) is not int:
        raise PolicyError(f"{where} must be an integer")
    if minimum is not None and value < minimum:
        raise PolicyError(f"{where} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise PolicyError(f"{where} must be <= {maximum}")
    return int(value) if integer else value


def _require_absolute_path(value: Any, where: str) -> str:
    text = _require_string(value, where)
    # Policy paths target the Linux production host. Accept POSIX-absolute
    # spelling even when the policy is parsed on Windows for local tests.
    if not (os.path.isabs(text) or text.startswith("/")):
        raise PolicyError(f"{where} must be an absolute path")
    parts = Path(text).parts
    if any(part == ".." for part in parts):
        raise PolicyError(f"{where} must not contain ..")
    return os.path.abspath(text)


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def validate_ledger_filename(value: Any) -> str:
    """Only an explicitly selected file inside the verified simulator root."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
        raise PolicyError("simulator.ledger_filename must be a safe single filename")
    return value


def _is_within(child: str, parent: str) -> bool:
    child_n, parent_n = _norm(child), _norm(parent)
    try:
        return os.path.commonpath([child_n, parent_n]) == parent_n
    except ValueError:
        return False


def _is_reparse_point(path: str | os.PathLike[str]) -> bool:
    """Detect symlinks, Windows junctions and other reparse points."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat_module.S_ISLNK(info.st_mode):
        return True
    attrs = getattr(info, "st_file_attributes", 0)
    flag = getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(attrs & flag)


def _path_component_violation(path: str | os.PathLike[str]) -> str | None:
    """Return the first existing symlink/junction/reparse component, if any."""
    current = Path(path)
    for candidate in [current, *current.parents]:
        if candidate.exists() and _is_reparse_point(candidate):
            return str(candidate)
    return None


def _reject_unsafe_path(path: str, where: str) -> None:
    violation = _path_component_violation(path)
    if violation is not None:
        raise PolicyError(f"{where} contains symlink/junction/reparse path: {violation}")


def _is_root_path(path: str) -> bool:
    candidate = Path(path)
    return candidate.parent == candidate


def _paths_intersect(left: str, right: str) -> bool:
    return _is_within(left, right) or _is_within(right, left)


def _validate_retention(value: Any) -> None:
    retention = _require_dict(value, "retention")
    _reject_unknown(retention, set(RETENTION_KEYS), "retention")
    for name, allowed in RETENTION_KEYS.items():
        if name not in retention:
            raise PolicyError(f"retention.{name} is required")
        section = _require_dict(retention[name], f"retention.{name}")
        _reject_unknown(section, allowed, f"retention.{name}")
        for key in allowed:
            if key not in section:
                raise PolicyError(f"retention.{name}.{key} is required")
            _require_number(section[key], f"retention.{name}.{key}", integer=True, minimum=1)
    if retention["file_logs"]["min_guard_seconds"] < 86400:
        raise PolicyError("retention.file_logs.min_guard_seconds must be >= 86400")
    if retention["backup_sets"]["min_sets_count"] < 3:
        raise PolicyError("retention.backup_sets.min_sets_count must be >= 3")
    if retention["runtime_releases"]["min_versions_count"] < 2:
        raise PolicyError("retention.runtime_releases.min_versions_count must be >= 2")


def _validate_resources(value: Any) -> tuple[ResourceSpec, ...]:
    if not isinstance(value, list) or not value:
        raise PolicyError("resources must be a non-empty array")
    specs: list[ResourceSpec] = []
    seen: set[str] = set()
    for index, raw in enumerate(value):
        where = f"resources[{index}]"
        item = _require_dict(raw, where)
        _reject_unknown(item, {"resource_id", "kind", "root", "extensions"}, where)
        resource_id = _require_string(item.get("resource_id"), f"{where}.resource_id")
        kind = _require_string(item.get("kind"), f"{where}.kind")
        if resource_id in seen:
            raise PolicyError(f"duplicate resource_id: {resource_id}")
        if resource_id not in RESOURCE_KINDS:
            raise PolicyError(f"resource_id is not in the code-fixed whitelist: {resource_id}")
        if RESOURCE_KINDS[resource_id] != kind:
            raise PolicyError(f"{where}.kind does not match resource_id {resource_id}")
        root = _require_absolute_path(item.get("root"), f"{where}.root")
        _reject_unsafe_path(root, f"{where}.root")
        extensions: tuple[str, ...] = ()
        if "extensions" in item:
            if kind != "file_logs":
                raise PolicyError(f"{where}.extensions is only valid for file_logs")
            raw_ext = item["extensions"]
            if not isinstance(raw_ext, list) or not raw_ext:
                raise PolicyError(f"{where}.extensions must be a non-empty array")
            for pos, ext in enumerate(raw_ext):
                token = _require_string(ext, f"{where}.extensions[{pos}]")
                if not token.startswith(".") or len(token) < 2:
                    raise PolicyError(f"{where}.extensions[{pos}] must start with a dot")
            extensions = tuple(raw_ext)
        seen.add(resource_id)
        specs.append(ResourceSpec(resource_id=resource_id, kind=kind, root=root, extensions=extensions))
    if seen != set(RESOURCE_KINDS):
        missing = sorted(set(RESOURCE_KINDS) - seen)
        raise PolicyError(f"resources missing fixed ids: {', '.join(missing)}")
    return tuple(specs)


def _validate_identity(value: Any) -> dict[str, Any]:
    identity = _require_dict(value, "identity")
    _reject_unknown(identity, IDENTITY_KEYS, "identity")
    for key in ("hostname", "capacity_root"):
        if key not in identity:
            raise PolicyError(f"identity.{key} is required")
    _require_string(identity["hostname"], "identity.hostname")
    capacity_root = _require_absolute_path(identity["capacity_root"], "identity.capacity_root")
    _reject_unsafe_path(capacity_root, "identity.capacity_root")
    if "machine_id_sha256" in identity and identity["machine_id_sha256"] is not None:
        digest = _require_string(identity["machine_id_sha256"], "identity.machine_id_sha256")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise PolicyError("identity.machine_id_sha256 must be 64 lowercase hex characters")
    if "filesystem_id" in identity and identity["filesystem_id"] is not None:
        _require_string(identity["filesystem_id"], "identity.filesystem_id")
    identity["capacity_root"] = capacity_root
    return identity


def _validate_state(value: Any, capacity_root: str, resources: tuple[ResourceSpec, ...]) -> dict[str, Any]:
    state = _require_dict(value, "state")
    _reject_unknown(state, STATE_KEYS, "state")
    for key in STATE_KEYS:
        if key not in state:
            raise PolicyError(f"state.{key} is required")
    state_dir = _require_absolute_path(state["state_dir"], "state.state_dir")
    _require_number(state["audit_retention_seconds"], "state.audit_retention_seconds", integer=True, minimum=1)
    _require_number(state["audit_limit_bytes"], "state.audit_limit_bytes", integer=True, minimum=1)
    _reject_unsafe_path(state_dir, "state.state_dir")
    if _is_root_path(state_dir):
        raise PolicyError("state.state_dir must not be a filesystem/drive root")
    roots = [capacity_root] + [r.root for r in resources]
    if any(_paths_intersect(state_dir, root) for root in roots):
        raise PolicyError("state.state_dir must not intersect observed/resource roots")
    if Path(state_dir).exists() and not Path(state_dir).is_dir():
        raise PolicyError("state.state_dir must be a directory")
    state["state_dir"] = state_dir
    return state


def _validate_pg(value: Any, retention: dict[str, Any], capacity_root: str,
                 resources: tuple[ResourceSpec, ...]) -> dict[str, Any] | None:
    if value is None:
        return None
    pg = _require_dict(value, "pg")
    _reject_unknown(pg, PG_KEYS, "pg")
    for key in PG_KEYS - {"dsn_env"}:
        if key not in pg:
            raise PolicyError(f"pg.{key} is required")
    if not isinstance(pg["enabled"], bool):
        raise PolicyError("pg.enabled must be a boolean")
    binary = _require_absolute_path(pg["binary"], "pg.binary")
    _reject_unsafe_path(binary, "pg.binary")
    if pg["enabled"] and (not Path(binary).is_file() or Path(binary).is_symlink()):
        raise PolicyError("pg.binary must be an existing regular non-symlink file when enabled")
    if not re.fullmatch(r"[0-9a-f]{64}", str(pg["binary_sha256"])):
        raise PolicyError("pg.binary_sha256 must be 64 lowercase hex characters")
    state_dir = _require_absolute_path(pg["state_dir"], "pg.state_dir")
    _reject_unsafe_path(state_dir, "pg.state_dir")
    if pg["enabled"] and (not Path(state_dir).is_dir() or Path(state_dir).is_symlink()):
        raise PolicyError("pg.state_dir must be prepared and be a directory when enabled")
    if pg["enabled"] and os.name != "nt":
        try:
            if stat_module.S_IMODE(os.stat(state_dir).st_mode) & 0o077:
                raise PolicyError("pg.state_dir permissions must be private (0700)")
        except OSError as exc:
            raise PolicyError("pg.state_dir is not readable") from exc
    if _is_root_path(state_dir):
        raise PolicyError("pg.state_dir must not be a filesystem/drive root")
    roots = [capacity_root, PROJECT_ROOT] + [r.root for r in resources]
    if any(_paths_intersect(state_dir, root) for root in roots):
        raise PolicyError("pg.state_dir must not intersect observed/resource/source roots")
    if Path(state_dir).exists() and not Path(state_dir).is_dir():
        raise PolicyError("pg.state_dir must be a directory")
    dsn_env = str(pg.get("dsn_env", "CAPACITY_DATABASE_URL"))
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", dsn_env):
        raise PolicyError("pg.dsn_env must be a valid environment variable name")
    success_days = _require_number(pg["success_days"], "pg.success_days", integer=True, minimum=30)
    quarantined_days = _require_number(pg["quarantined_days"], "pg.quarantined_days", integer=True, minimum=90)
    if int(success_days) * 86400 != int(retention["pg_success"]["duration_seconds"]):
        raise PolicyError("pg.success_days must match retention.pg_success.duration_seconds")
    if int(quarantined_days) * 86400 != int(retention["pg_quarantined"]["duration_seconds"]):
        raise PolicyError("pg.quarantined_days must match retention.pg_quarantined.duration_seconds")
    pg["binary"] = binary
    pg["state_dir"] = state_dir
    pg["dsn_env"] = dsn_env
    return pg


def load_policy(path: str | os.PathLike[str]) -> Policy:
    """Read and strictly validate a policy file. Read-only."""
    policy_path = Path(path)
    try:
        text = policy_path.read_text(encoding="utf-8")
        raw = json.loads(text, object_pairs_hook=_no_duplicate_object)
    except PolicyError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PolicyError(f"cannot load policy {policy_path}: {exc}") from exc
    raw = _require_dict(raw, "policy")
    _reject_unknown(raw, TOP_KEYS, "policy")
    for key in TOP_KEYS - {"docker", "pg", "simulator", "skip_resources"}:
        if key not in raw:
            raise PolicyError(f"policy.{key} is required")
    if type(raw["schema_version"]) is not int or raw["schema_version"] != SCHEMA_VERSION:
        raise PolicyError(f"policy.schema_version must be integer {SCHEMA_VERSION}")
    if raw["project_id"] != PROJECT_ID:
        raise PolicyError(f"policy.project_id must be {PROJECT_ID}")

    skips = _require_dict(raw.get("skip_resources", {}), "skip_resources")
    for resource_id, reason in skips.items():
        if resource_id not in RESOURCE_KINDS:
            raise PolicyError("skip_resources contains unknown resource_id")
        _require_string(reason, f"skip_resources.{resource_id}")

    identity = _validate_identity(raw["identity"])
    budgets = _require_dict(raw["budgets"], "budgets")
    _reject_unknown(budgets, BUDGET_KEYS, "budgets")
    for key in BUDGET_KEYS:
        if key not in budgets:
            raise PolicyError(f"budgets.{key} is required")
        _require_number(budgets[key], f"budgets.{key}", integer=True, minimum=1)
    if budgets["round_budget_seconds"] > 30:
        raise PolicyError("budgets.round_budget_seconds must be <= 30")

    thresholds = _require_dict(raw["thresholds"], "thresholds")
    _reject_unknown(thresholds, THRESHOLD_KEYS, "thresholds")
    for key in THRESHOLD_KEYS:
        if key not in thresholds:
            raise PolicyError(f"thresholds.{key} is required")
        maximum = 1 if key.endswith("_ratio") else None
        integer = key.endswith("_bytes")
        _require_number(thresholds[key], f"thresholds.{key}", integer=integer, minimum=0, maximum=maximum)
    if not (thresholds["warning_used_ratio"] < thresholds["critical_used_ratio"] < thresholds["emergency_used_ratio"]):
        raise PolicyError("used-ratio thresholds must increase warning < critical < emergency")
    if not (thresholds["warning_free_bytes"] > thresholds["critical_free_bytes"] > thresholds["emergency_free_bytes"]):
        raise PolicyError("free-byte thresholds must decrease warning > critical > emergency")
    if not (thresholds["warning_inode_ratio"] < thresholds["critical_inode_ratio"] < thresholds["emergency_inode_ratio"]):
        raise PolicyError("inode-ratio thresholds must increase warning < critical < emergency")
    if thresholds["warning_used_ratio"] - thresholds["hysteresis_ratio"] < 0:
        raise PolicyError("warning_used_ratio minus hysteresis_ratio must be >= 0")
    if thresholds["warning_inode_ratio"] - thresholds["hysteresis_ratio"] < 0:
        raise PolicyError("warning_inode_ratio minus hysteresis_ratio must be >= 0")

    schedule = _require_dict(raw["schedule"], "schedule")
    _reject_unknown(schedule, SCHEDULE_KEYS, "schedule")
    for key in SCHEDULE_KEYS - {"auto_apply_pg_enabled"}:
        if key not in schedule:
            raise PolicyError(f"schedule.{key} is required")
    if not isinstance(schedule["auto_apply_enabled"], bool):
        raise PolicyError("schedule.auto_apply_enabled must be a boolean")
    if "auto_apply_pg_enabled" in schedule:
        if not isinstance(schedule["auto_apply_pg_enabled"], bool):
            raise PolicyError("schedule.auto_apply_pg_enabled must be a boolean")
    else:
        schedule["auto_apply_pg_enabled"] = False
    for key in SCHEDULE_KEYS - {"auto_apply_enabled", "auto_apply_pg_enabled"}:
        _require_number(schedule[key], f"schedule.{key}", integer=True, minimum=1)
    if schedule["high_water_dwell_seconds"] < 60:
        raise PolicyError("schedule.high_water_dwell_seconds must be >= 60")

    if "docker" in raw:
        docker = _require_dict(raw["docker"], "docker")
        _reject_unknown(docker, DOCKER_KEYS, "docker")
        for key in DOCKER_KEYS - {"project_prefix"}:
            if key in docker:
                _require_string(docker[key], f"docker.{key}")
        if "project_prefix" in docker:
            _require_string(docker["project_prefix"], "docker.project_prefix")
        if "builder" in docker and ("context" not in docker or "driver" not in docker):
            raise PolicyError("docker.builder requires docker.context and docker.driver")
        if "context_endpoint" in docker and "context" not in docker:
            raise PolicyError("docker.context_endpoint requires docker.context")

    if "simulator" in raw:
        simulator = _require_dict(raw["simulator"], "simulator")
        _reject_unknown(simulator, {"ledger_filename"}, "simulator")
        validate_ledger_filename(simulator.get("ledger_filename"))

    _validate_retention(raw["retention"])
    resources = _validate_resources(raw["resources"])
    if "pg" in raw:
        raw["pg"] = _validate_pg(raw["pg"], raw["retention"], identity["capacity_root"], resources)
    state = _validate_state(raw["state"], identity["capacity_root"], resources)
    if raw.get("pg") and _paths_intersect(raw["pg"]["state_dir"], state["state_dir"]):
        raise PolicyError("pg.state_dir must be independent from unified capacity state")
    canonical = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return Policy(
        raw=raw,
        sha256=hashlib.sha256(canonical).hexdigest(),
        resources=resources,
        state_dir=state["state_dir"],
        capacity_root=identity["capacity_root"],
    )


def _read_machine_id() -> str | None:
    candidates = ("/etc/machine-id", "/var/lib/dbus/machine-id")
    for candidate in candidates:
        try:
            value = Path(candidate).read_text(encoding="utf-8").strip()
            if value:
                return value
        except OSError:
            continue
    if platform.system() == "Windows":
        try:
            import winreg  # type: ignore

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
                value, _ = winreg.QueryValueEx(key, "MachineGuid")
                if value:
                    return str(value)
        except (OSError, ImportError, TypeError):
            return None
    return None


def machine_id_sha256() -> str | None:
    value = _read_machine_id()
    if value is None:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def filesystem_id(path: str) -> str | None:
    try:
        return str(os.stat(path).st_dev)
    except OSError:
        return None


def observe_host(capacity_root: str) -> HostProbe:
    return HostProbe(
        hostname=platform.node(),
        machine_id_sha256=machine_id_sha256(),
        filesystem_id=filesystem_id(capacity_root),
        platform_name=platform.system(),
    )


def verify_identity(policy: Policy, probe: HostProbe | None = None) -> IdentityCheck:
    """Compare observed facts with policy. Mismatches are hard failures."""
    expected = policy.raw["identity"]
    probe = probe or observe_host(policy.capacity_root)
    reasons: list[str] = []
    errors: list[str] = []
    observed: dict[str, Any] = {
        "hostname": probe.hostname,
        "machine_id_sha256": probe.machine_id_sha256,
        "filesystem_id": probe.filesystem_id,
        "platform": probe.platform_name,
        "capacity_root": policy.capacity_root,
    }
    if probe.hostname != expected["hostname"]:
        errors.append(f"hostname_mismatch: expected {expected['hostname']}, observed {probe.hostname}")
    expected_machine = expected.get("machine_id_sha256")
    if not expected_machine:
        reasons.append("machine_id_not_pinned")
    elif probe.machine_id_sha256 is None:
        reasons.append("machine_id_unavailable")
    elif probe.machine_id_sha256 != expected_machine:
        errors.append("machine_id_mismatch")
    expected_fs = expected.get("filesystem_id")
    if not expected_fs:
        reasons.append("filesystem_id_not_pinned")
    elif probe.filesystem_id is None:
        reasons.append("filesystem_id_unavailable")
    elif probe.filesystem_id != expected_fs:
        errors.append(f"filesystem_id_mismatch: expected {expected_fs}, observed {probe.filesystem_id}")

    capacity = Path(policy.capacity_root)
    capacity_violation = _path_component_violation(policy.capacity_root)
    if capacity_violation is not None:
        errors.append(f"capacity_root_reparse: {capacity_violation}")
    if not capacity.exists():
        reasons.append("capacity_root_missing")
    elif not capacity.is_dir():
        errors.append("capacity_root_not_directory")
    else:
        try:
            if _norm(str(capacity.resolve())) != _norm(policy.capacity_root):
                errors.append("capacity_root_not_canonical")
        except OSError:
            reasons.append("capacity_root_unreadable")

    resource_state: dict[str, dict[str, Any]] = {}
    for spec in policy.resources:
        root = Path(spec.root)
        item: dict[str, Any] = {
            "resource_id": spec.resource_id,
            "kind": spec.kind,
            "root": spec.root,
            "status": "path_verified",
            "project_ownership": "unverified",
            "reason": "path_verified_project_ownership_not_proven",
        }
        # A single resource root fault blocks only that resource. Global host,
        # capacity-mount and state-path failures remain the only hard stops.
        violation = _path_component_violation(spec.root)
        if violation is not None:
            item["status"] = "rejected"
            item["reason"] = "root_reparse"
            item["detail"] = violation
        elif not root.exists():
            item["status"] = "missing"
            item["reason"] = "root_missing"
        elif not root.is_dir():
            item["status"] = "rejected"
            item["reason"] = "root_not_directory"
        else:
            try:
                if _norm(str(root.resolve())) != _norm(spec.root):
                    item["status"] = "rejected"
                    item["reason"] = "root_not_canonical"
            except OSError:
                item["status"] = "unreadable"
                item["reason"] = "root_unreadable"
        resource_state[spec.resource_id] = item

    state_path = Path(policy.state_dir)
    state_violation = _path_component_violation(policy.state_dir)
    if state_violation is not None:
        errors.append(f"state_dir_reparse: {state_violation}")
    if _is_root_path(policy.state_dir):
        errors.append("state_dir_is_filesystem_root")
    if state_path.exists() and not state_path.is_dir():
        errors.append("state_dir_not_directory")
    roots = [policy.capacity_root] + [spec.root for spec in policy.resources]
    if any(_paths_intersect(policy.state_dir, root) for root in roots):
        errors.append("state_dir_intersects_observed_or_resource_root")

    if errors:
        status = "mismatch"
        reasons.extend(errors)
    elif reasons:
        status = "host_path_unverified"
    else:
        status = "host_path_verified"
    verified = status == "host_path_verified"
    return IdentityCheck(
        status=status,
        blocked=not verified,
        host_path_verified=verified,
        project_resources_verified=False,
        reasons=tuple(reasons),
        observed=observed,
        resources=resource_state,
    )
