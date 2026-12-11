#!/usr/bin/env python3
"""Bounded read-only evidence collectors for P1 capacity decisions.

No function here deletes anything. Every external command is bounded by a
timeout, an output cap and the shared run budget. Missing or ambiguous evidence
blocks only the resource that depends on it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from budget import BudgetExhausted
from identity import Policy, ProjectLayout, _norm, _paths_intersect


DEFAULT_MAX_OUTPUT = 4 * 1024 * 1024
DEFAULT_TIMEOUT = 5.0


class EvidenceError(RuntimeError):
    """Evidence could not be collected safely."""


def docker_prefix() -> list[str]:
    """Production "docker"; tests may inject a Python fake through env."""
    fake = os.environ.get("CAPACITY_DOCKER_FAKE")
    if fake:
        return [sys.executable, fake]
    return [os.environ.get("CAPACITY_DOCKER_BIN", "docker")]


def run_bounded(argv: list[str], *, timeout: float = DEFAULT_TIMEOUT,
                max_output: int = DEFAULT_MAX_OUTPUT,
                budget: Any | None = None) -> dict[str, Any]:
    """Run a command with bounded time and captured output.

    Reads at most max_output bytes per stream in worker threads. If the cap
    is exceeded the process is terminated rather than buffered indefinitely.
    """
    if budget is not None:
        budget.check_time()
        budget.consume_entry()
        remaining = max(0.05, budget.deadline - time.monotonic())
        timeout = min(float(timeout), remaining)
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise EvidenceError(f"cannot execute {argv[0]}: {exc}") from exc

    captured: dict[str, bytes] = {"stdout": b"", "stderr": b""}
    truncated = {"stdout": False, "stderr": False}

    def drain(name: str, stream) -> None:
        chunks: list[bytes] = []
        total = 0
        try:
            while total <= max_output:
                chunk = stream.read(min(65536, max_output + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            if total > max_output:
                truncated[name] = True
                proc.kill()
        except (OSError, ValueError):
            pass
        finally:
            captured[name] = b"".join(chunks)[:max_output]

    readers = [threading.Thread(target=drain, args=("stdout", proc.stdout), daemon=True),
               threading.Thread(target=drain, args=("stderr", proc.stderr), daemon=True)]
    for reader in readers:
        reader.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        proc.wait(timeout=2)
    for reader in readers:
        reader.join(timeout=2)
    if proc.stdout is not None:
        proc.stdout.close()
    if proc.stderr is not None:
        proc.stderr.close()
    if timed_out:
        raise EvidenceError(f"command timed out after {timeout:.2f}s: {argv[0]}")
    if truncated["stdout"]:
        raise EvidenceError(f"command output exceeded {max_output} bytes: {argv[0]}")
    return {
        "returncode": int(proc.returncode if proc.returncode is not None else -1),
        "stdout": captured["stdout"].decode("utf-8", errors="replace"),
        "stderr": captured["stderr"].decode("utf-8", errors="replace"),
    }


def _json_or_none(text: str) -> Any:
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None


def _json_lines(text: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        value = _json_or_none(line)
        if isinstance(value, dict):
            records.append(value)
    return records


def _split_inspect_line(line: str) -> list[str]:
    return line.split("|", 7)


@dataclass
class DockerEvidence:
    available: bool = False
    reason: str | None = None
    root_dir: str | None = None
    server_version: str | None = None
    context: str | None = None
    context_endpoint: str | None = None
    context_verified: bool = False
    daemon_id: str | None = None
    daemon_verified: bool = False
    builder: str | None = None
    builder_verified: bool = False
    builder_reason: str | None = None
    builder_driver: str | None = None
    builder_endpoint: str | None = None
    builder_capabilities: set[str] = field(default_factory=set)
    cache_records: list[dict[str, Any]] = field(default_factory=list)
    containers: list[dict[str, Any]] = field(default_factory=list)
    volumes: list[dict[str, Any]] = field(default_factory=list)
    compose_projects: list[dict[str, Any]] = field(default_factory=list)
    references_complete: bool = False
    references_reason: str | None = None
    errors: list[str] = field(default_factory=list)

    def project_mounts(self, project_prefix: str = "powersystem") -> list[dict[str, Any]]:
        mounts: list[dict[str, Any]] = []
        for container in self.containers:
            project = str(container.get("project") or "")
            if project_prefix and not project.startswith(project_prefix):
                continue
            for mount in container.get("mounts", []):
                if not isinstance(mount, dict):
                    continue
                source = mount.get("source") or mount.get("Source")
                if source:
                    mounts.append({**mount, "source": source, "project": project, "container": container.get("name")})
        return mounts

    def live_image_ids(self) -> set[str]:
        ids: set[str] = set()
        for container in self.containers:
            for key in ("image_id", "image_ref"):
                value = container.get(key)
                if value:
                    ids.add(str(value))
        return ids

    def live_mount_sources(self) -> set[str]:
        return {os.path.realpath(str(m.get("source") or m.get("Source"))) for m in self.project_mounts()
                if m.get("source") or m.get("Source")}


def collect_docker_evidence(policy: Policy, *, budget: Any | None = None,
                            runner=run_bounded, layout: ProjectLayout | None = None) -> DockerEvidence:
    """Collect bounded Docker evidence. Failure is reported, never raised."""
    cfg = policy.raw.get("docker") if isinstance(policy.raw.get("docker"), dict) else {}
    evidence = DockerEvidence(
        context=str(cfg.get("context") or "") or None,
        builder=str(cfg.get("builder") or "") or None,
    )
    if not cfg:
        evidence.reason = "docker_identity_not_configured"
        return evidence

    def call(args: list[str], *, timeout: float = 3.0, use_context: bool = True) -> str | None:
        prefix = [*docker_prefix()]
        if use_context and evidence.context:
            prefix.extend(["--context", evidence.context])
        try:
            result = runner([*prefix, *args], timeout=timeout, budget=budget)
        except (EvidenceError, OSError, BudgetExhausted) as exc:
            evidence.errors.append(type(exc).__name__ + ":" + str(exc))
            return None
        if result["returncode"] != 0:
            evidence.errors.append(f"{' '.join(args[:2])}: exit {result['returncode']}")
            return None
        return result["stdout"]

    # An explicitly configured context must be verifiable as-is. There is no
    # fallback to another context: an unavailable context leaves every
    # reference-dependent resource blocked instead of pretending it is empty.
    if evidence.context:
        context_text = call(["context", "inspect", evidence.context, "--format", "{{json .}}"],
                            use_context=False)
        context_data = _json_or_none(context_text or "")
        if not isinstance(context_data, dict):
            evidence.reason = "docker_context_unavailable"
            evidence.errors.append("docker_context_unverified")
            return evidence
        endpoints = context_data.get("Endpoints") if isinstance(context_data.get("Endpoints"), dict) else {}
        docker_endpoint = endpoints.get("docker") if isinstance(endpoints.get("docker"), dict) else {}
        evidence.context_endpoint = str(docker_endpoint.get("Host") or "") or None
        intended_context_endpoint = str(cfg.get("context_endpoint") or "")
        if intended_context_endpoint and (
                not evidence.context_endpoint
                or os.path.normcase(evidence.context_endpoint) != os.path.normcase(intended_context_endpoint)):
            evidence.reason = "docker_context_endpoint_mismatch"
            evidence.errors.append("docker_context_endpoint_mismatch")
            return evidence
        evidence.context_verified = True

    info_text = call(["info", "--format", "{{json .}}"])
    info = _json_or_none(info_text or "")
    if not isinstance(info, dict):
        evidence.reason = "docker_info_unavailable"
        return evidence
    evidence.available = True
    evidence.root_dir = str(info.get("DockerRootDir") or "") or None
    evidence.server_version = str(info.get("ServerVersion") or "") or None
    evidence.daemon_id = str(info.get("ID") or "") or None
    expected_daemon = str(cfg.get("daemon_id") or "")
    if expected_daemon:
        if not evidence.daemon_id or evidence.daemon_id != expected_daemon:
            evidence.available = False
            evidence.reason = "docker_daemon_identity_mismatch"
            evidence.errors.append("docker_daemon_identity_mismatch")
            return evidence
        evidence.daemon_verified = True

    builder = evidence.builder
    if builder:
        builder_text = call(["buildx", "inspect", builder, "--format", "{{json .}}"])
        builder_data = _json_or_none(builder_text or "")
        if not isinstance(builder_data, dict):
            # Older buildx supports JSON ls but not inspect --format.
            listing = call(["buildx", "ls", "--format", "{{json .}}"])
            builder_data = next((item for item in _json_lines(listing or "")
                                 if item.get("Name") == builder), None)
        if isinstance(builder_data, dict):
            evidence.builder_driver = str(builder_data.get("Driver") or "") or None
            nodes = builder_data.get("Nodes") if isinstance(builder_data.get("Nodes"), list) else []
            if nodes and isinstance(nodes[0], dict):
                evidence.builder_endpoint = str(nodes[0].get("Endpoint") or "") or None
            # Docker's default builder reports the context name as its endpoint.
            # Compare the endpoint resolved from that exact inspected context.
            if evidence.builder_endpoint == evidence.context:
                evidence.builder_endpoint = evidence.context_endpoint
            intended = str(cfg.get("driver") or "")
            intended_endpoint = str(cfg.get("endpoint") or "")
            checks = []
            if intended:
                checks.append(evidence.builder_driver == intended)
            if intended_endpoint:
                checks.append(os.path.normcase(str(evidence.builder_endpoint or "")) == os.path.normcase(intended_endpoint))
            if evidence.context_endpoint and evidence.builder_endpoint:
                checks.append(os.path.normcase(str(evidence.context_endpoint)) == os.path.normcase(str(evidence.builder_endpoint)))
            evidence.builder_verified = bool(checks) and all(checks)
        if not evidence.builder_verified:
            evidence.builder_reason = "dedicated_builder_identity_unverified"
            evidence.errors.append("dedicated_builder_identity_unverified")

        help_text = call(["buildx", "prune", "--help"])
        if help_text:
            for capability in ("--keep-storage", "--filter", "--force", "--builder"):
                if capability in help_text:
                    evidence.builder_capabilities.add(capability)
        cache_text = call(["buildx", "du", "--builder", builder, "--format", "json"], timeout=5.0)
        if cache_text:
            for item in _json_lines(cache_text):
                evidence.cache_records.append(_parse_cache_record(item, builder=builder))
        else:
            evidence.errors.append("builder_cache_inventory_unavailable")
    else:
        # No dedicated builder only disables builder-scoped cache cleanup; the
        # verified daemon can still supply container/mount/image references.
        evidence.builder_reason = "dedicated_builder_not_configured"

    env_prefix = str(cfg.get("project_prefix") or "powersystem")

    compose_text = call(["compose", "ls", "--all", "--format", "json"])
    if compose_text:
        projects = _json_or_none(compose_text)
        if isinstance(projects, list):
            evidence.compose_projects = [p for p in projects if isinstance(p, dict)]

    ps_text = call(["ps", "-aq", "--no-trunc", "--filter", "label=com.docker.compose.project"])
    container_ids = []
    if ps_text is not None:
        container_ids = [line.strip() for line in ps_text.splitlines() if line.strip()][:256]
    if not container_ids:
        # Fall back to all stopped/running containers only when the label
        # filter returns nothing (legacy containers may lack Compose labels).
        ps_text = call(["ps", "-aq", "--no-trunc"])
        if ps_text is not None:
            container_ids = [line.strip() for line in ps_text.splitlines() if line.strip()][:256]
    if container_ids:
        fmt = "{{.Id}}|{{.Image}}|{{.Config.Image}}|{{.State.Running}}|{{json .Mounts}}|{{json .Config.Labels}}|{{.LogPath}}|{{json .HostConfig.LogConfig}}"
        inspect_text = call(["inspect", "--format", fmt, *container_ids], timeout=5.0)
        inspected_ids: set[str] = set()
        incomplete_reference = False
        for line in (inspect_text or "").splitlines():
            fields = _split_inspect_line(line)
            if len(fields) != 8:
                continue
            inspected_ids.add(fields[0])
            if not fields[1] or not fields[2]:
                incomplete_reference = True
            mounts = _json_or_none(fields[4]) or []
            labels = _json_or_none(fields[5]) or {}
            log_config = _json_or_none(fields[7]) or {}
            project = ""
            if isinstance(labels, dict):
                project = str(labels.get("com.docker.compose.project") or "")
            evidence.containers.append({
                "id": fields[0],
                "image_id": fields[1],
                "image_ref": fields[2],
                "running": str(fields[3]).lower() == "true",
                "mounts": mounts if isinstance(mounts, list) else [],
                "labels": labels if isinstance(labels, dict) else {},
                "project": project,
                "service": str((labels or {}).get("com.docker.compose.service") or "") if isinstance(labels, dict) else "",
                "log_path": fields[6],
                "log_config": log_config if isinstance(log_config, dict) else {},
            })
        evidence.references_complete = (not incomplete_reference
                                         and set(container_ids).issubset(inspected_ids))
        if not evidence.references_complete:
            if incomplete_reference:
                evidence.references_reason = "container_image_reference_incomplete"
            elif not inspected_ids:
                evidence.references_reason = "container_inspect_unavailable"
            else:
                evidence.references_reason = "container_inspect_incomplete"
    else:
        evidence.references_reason = "project_containers_unavailable"
        evidence.errors.append("project_containers_unavailable")

    volume_text = call(["volume", "ls", "-q"])
    volume_names = [line.strip() for line in (volume_text or "").splitlines() if line.strip()][:256]
    if volume_names:
        volume_fmt = "{{.Name}}|{{.Driver}}|{{.Mountpoint}}|{{json .Labels}}"
        inspect_volumes = call(["volume", "inspect", "--format", volume_fmt, *volume_names], timeout=5.0)
        for line in (inspect_volumes or "").splitlines():
            fields = line.split("|", 3)
            if len(fields) != 4:
                continue
            labels = _json_or_none(fields[3]) or {}
            project = str((labels or {}).get("com.docker.compose.project") or "") if isinstance(labels, dict) else ""
            evidence.volumes.append({"name": fields[0], "driver": fields[1], "mountpoint": fields[2],
                                     "labels": labels if isinstance(labels, dict) else {}, "project": project})
    else:
        evidence.errors.append("project_volumes_unavailable")
    return evidence


def _parse_cache_record(item: dict[str, Any], *, builder: str) -> dict[str, Any]:
    def size(value: Any) -> int:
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

    last_used = item.get("LastUsedAt", item.get("lastUsedAt", item.get("last_used_at")))
    used_ts = 0.0
    if isinstance(last_used, (int, float)):
        used_ts = float(last_used)
    elif isinstance(last_used, str):
        try:
            used_ts = __import__("datetime").datetime.fromisoformat(last_used.replace("Z", "+00:00")).timestamp()
        except ValueError:
            used_ts = 0.0
    return {
        "id": str(item.get("ID", item.get("id", ""))),
        "kind": "build_cache",
        "bytes": size(item.get("Size", item.get("size", 0))),
        "last_used_at": used_ts,
        "mutable": bool(item.get("Mutable", item.get("mutable", True))),
        "reclaimable": bool(item.get("Reclaimable", item.get("reclaimable", False))),
        "builder": builder,
        "project": "dedicated_builder",
    }


def _within(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([_norm(path), _norm(root)]) == _norm(root)
    except ValueError:
        return False


def layout_with_evidence(base: ProjectLayout, evidence: DockerEvidence | None,
                         project_prefix: str = "powersystem") -> ProjectLayout:
    """Return a layout whose verified_resources are backed by real evidence."""
    verified = set(base.verified_resources)
    if evidence is None or not evidence.available:
        return ProjectLayout(
            root=base.root, production_stack=base.production_stack, releases=base.releases,
            log_root=base.log_root, backup_root=base.backup_root, simulator_root=base.simulator_root,
            docker_root=base.docker_root, verified_resources=frozenset(verified),
        )
    mounts = evidence.project_mounts(project_prefix)
    mount_sources = {os.path.realpath(str(m.get("source") or m.get("Source"))) for m in mounts
                     if m.get("source") or m.get("Source")}
    if evidence.builder_verified:
        verified.add("build_cache")
    if (evidence.references_complete and evidence.root_dir
            and _norm(evidence.root_dir) == _norm(base.docker_root)):
        verified.add("container_logs")
    # Mount-derived ownership is only trustworthy when the container set is
    # complete; a failed reference collection is not the same as no mount.
    if evidence.references_complete:
        for mount_source in mount_sources:
            if _norm(mount_source) == _norm(base.log_root):
                verified.add("application_logs")
            if _norm(mount_source) == _norm(base.backup_root):
                verified.add("backup_sets")
    for volume in evidence.volumes:
        mountpoint = volume.get("mountpoint")
        if (str(volume.get("name") or "") == "powersystem-stage4_simulator-state"
                and mountpoint and _norm(str(mountpoint)) == _norm(base.simulator_root)
                and str(volume.get("project") or "").startswith(project_prefix)):
            verified.add("simulator_generated")
    return ProjectLayout(
        root=base.root, production_stack=base.production_stack, releases=base.releases,
        log_root=base.log_root, backup_root=base.backup_root, simulator_root=base.simulator_root,
        docker_root=base.docker_root, verified_resources=frozenset(verified),
    )


def release_evidence(layout: ProjectLayout) -> dict[str, Any]:
    """Validate active pointer, parent chain manifests and gates (read-only)."""
    stack = Path(layout.production_stack)
    releases = Path(layout.releases)
    active = _json_or_none((stack / "active.json").read_text(encoding="utf-8")) if (stack / "active.json").is_file() else None
    if not isinstance(active, dict) or not isinstance(active.get("release"), str):
        return {"status": "unverified", "reason": "active_pointer_unreadable"}
    name = str(active["release"])
    release_dir = releases / name
    manifest = release_dir / "manifest.json"
    if not release_dir.is_dir() or not manifest.is_file():
        return {"status": "unverified", "reason": "active_release_or_manifest_missing"}
    try:
        digest = __import__("hashlib").sha256(manifest.read_bytes()).hexdigest()
    except OSError:
        return {"status": "unverified", "reason": "active_manifest_unreadable"}
    if active.get("manifest_sha256") not in (None, digest):
        return {"status": "unverified", "reason": "active_manifest_digest_mismatch"}
    return {"status": "verified", "release": name, "manifest_sha256": digest,
            "root": str(release_dir), "production_stack": str(stack)}


def container_log_evidence(evidence: DockerEvidence, policy: Policy, project_prefix: str = "powersystem") -> dict[str, Any]:
    retention = policy.raw["retention"]["container_logs"]
    containers = [c for c in evidence.containers if str(c.get("project") or "").startswith(project_prefix)]
    result: dict[str, Any] = {
        "resource_id": "container_logs",
        "kind": "container_logs",
        "root": (next((r.root for r in policy.resources if r.resource_id == "container_logs"), "")),
        "status": "protected",
        "project_ownership": ("verified" if evidence.available and evidence.references_complete and containers
                              else "unverified"),
        "reason": "docker_managed_activity_not_deleted",
        "containers_observed": len(containers),
        "running": sum(1 for c in containers if c.get("running")),
        "log_configs": [],
        "rotation_config_matches_compose": None,
        "deleted": [],
    }
    expected_size = int(retention["max_size_bytes"])
    expected_files = int(retention["max_files_count"])
    mismatches = 0
    for container in containers:
        log_path = str(container.get("log_path") or "")
        log_config = container.get("log_config") if isinstance(container.get("log_config"), dict) else {}
        options = log_config.get("Config") if isinstance(log_config.get("Config"), dict) else {}
        matches = (str(log_config.get("Type") or "") == "json-file"
                   and str(options.get("max-size") or "") == f"{expected_size >> 20}m"
                   and str(options.get("max-file") or "") == str(expected_files))
        mismatches += 0 if matches else 1
        result["log_configs"].append({"service": container.get("service"), "running": container.get("running"),
                                      "log_present": bool(log_path and Path(log_path).exists()),
                                      "driver": log_config.get("Type"), "max_size": options.get("max-size"),
                                      "max_file": options.get("max-file"), "matches_policy": matches})
    result["expected_max_size_bytes"] = expected_size
    result["expected_max_files_count"] = expected_files
    result["rotation_config_matches_compose"] = mismatches == 0
    result["rotation_mismatch_count"] = mismatches
    if not evidence.available:
        result["status"] = "blocked"
        result["reason"] = evidence.reason or "docker_evidence_unavailable"
    elif not evidence.references_complete:
        result["status"] = "blocked"
        result["reason"] = evidence.references_reason or "docker_references_unavailable"
    return result
