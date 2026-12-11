#!/usr/bin/env python3
"""PowerSystem P1 capacity maintenance CLI.

Default report/plan is read-only. Explicit apply requires a plan file, exact
plan id, independent state directory and lock; all resource checks still apply.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True

from identity import IdentityError, PolicyError, _is_root_path, _paths_intersect, _reject_unsafe_path, discovered_layout, load_policy
from state import LockBusy, StateError
from report import build_report


def _default_policy() -> Path:
    return Path(__file__).with_name("policy.json")


def _validate_state_override(path: str, policy) -> str:
    candidate = os.path.abspath(path)
    if not os.path.isabs(path):
        raise PolicyError("--state-dir must be absolute")
    if any(part == ".." for part in Path(path).parts):
        raise PolicyError("--state-dir must not contain ..")
    _reject_unsafe_path(candidate, "--state-dir")
    if _is_root_path(candidate):
        raise PolicyError("--state-dir must not be a filesystem/drive root")
    roots = [policy.capacity_root] + [r.root for r in policy.resources]
    if any(_paths_intersect(candidate, root) for root in roots):
        raise PolicyError("--state-dir must not intersect observed/resource roots")
    if Path(candidate).exists() and not Path(candidate).is_dir():
        raise PolicyError("--state-dir must be a directory")
    return candidate


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def _execute_plan(store, fresh: dict, *, executors=None, budget=None, policy=None,
                  current_identity=None, allowed_kinds: set[str] | None = None) -> dict:
    """Persist remaining work before executing; resource executors revalidate it.

    A crash with ambiguous side effects stays blocked by the executor rather
    than inferring that a missing item was successfully removed.
    """
    import copy
    from logs import apply_logs
    from releases import apply_releases
    from backups import apply_backups
    from simulator_ledger import apply_simulator_ledger
    from docker_cache import apply_docker_cache
    if fresh.get("identity", {}).get("blocked", True) or not fresh.get("plan_id"):
        return {"status": "blocked", "reason": "identity_or_plan_unverified"}
    if fresh.get("scan_complete") is False:
        return {"status": "blocked", "reason": "plan_scan_incomplete"}
    executors = executors or {"file_logs": apply_logs, "release_assets": apply_releases, "backup_sets": apply_backups,
                              "simulator_ledger": apply_simulator_ledger, "build_cache": apply_docker_cache}
    from budget import RunBudget
    import inspect
    plan_budget = fresh.get("budget", {}) if isinstance(fresh.get("budget"), dict) else {}
    run_budget = budget or RunBudget(deadline=time.monotonic() + float(plan_budget.get("round_budget_seconds", 30)), max_entries=int(plan_budget.get("max_rows_per_round_count", 5000)), max_bytes=int(plan_budget.get("max_bytes_per_round_bytes", 8 * 1024**3)))
    journal = store.incomplete_apply()
    if journal:
        saved = journal.get("plan")
        manifest = journal.get("manifest")
        if (not isinstance(saved, dict)
                or saved.get("plan_id") != journal.get("plan_id")
                or saved.get("policy_sha256") != fresh.get("policy_sha256")
                or saved.get("identity") != fresh.get("identity")):
            return {"status": "blocked", "reason": "journal_identity_or_schema_changed"}
        if manifest is None and policy is not None:
            return {"status": "blocked", "reason": "journal_manifest_missing"}
        if isinstance(manifest, dict) and manifest.get("scan_complete") is not True:
            return {"status": "blocked", "reason": "journal_scan_incomplete"}
        try:
            from plan_guard import PlanError, validate_plan, validate_progress
            if allowed_kinds is not None:
                executable = [item for item in saved.get("resources", [])
                              if isinstance(item, dict) and item.get("status") == "planned"
                              and (item.get("eligible") or item.get("requires_execution"))]
                if any(item.get("kind") not in allowed_kinds for item in executable):
                    return {"status": "blocked", "reason": "journal_contains_disallowed_resource_kind"}
            if policy is not None:
                journal_plan = {"mode": "plan", "plan_id": journal.get("plan_id"),
                                "manifest": manifest,
                                "manifest_sha256": journal.get("manifest_sha256")}
                validate_plan(journal_plan, policy, current_identity or fresh.get("identity"),
                              now=time.time(), budget=policy.raw["budgets"],
                              require_content_digest=False)
            if isinstance(manifest, dict):
                validate_progress(saved, manifest)
        except (PlanError, TypeError, ValueError) as exc:
            return {"status": "blocked", "reason": "journal_validation_failed",
                    "error_type": type(exc).__name__}
        plan = copy.deepcopy(saved)
    else:
        plan = copy.deepcopy(fresh)
    resources = plan.get("resources", [])
    blocked = [r for r in resources if r.get("status") in {"blocked", "deferred", "disabled"}]
    work = [r for r in resources if r.get("status") == "planned"
            and (r.get("eligible") or r.get("requires_execution"))]
    if any(r.get("kind") not in executors for r in work):
        return {"status": "blocked", "reason": "executor_unavailable"}
    if not work:
        if journal:
            return {"status": "blocked", "reason": "journal_has_no_resumable_work"}
        for resource in resources:
            if resource.get("status") in {"planned", "no_op"}:
                store.set_resource_cursor(resource["resource_id"], resource.get("cursor_next"))
        return {"status": "blocked" if blocked else "no_op", "reason": "resource_evidence_incomplete" if blocked else "no_eligible_resource", "resources": resources}
    if not journal:
        store.begin_apply(plan["plan_id"], "p1", plan=plan,
                          manifest=fresh.get("manifest"),
                          manifest_sha256=fresh.get("manifest_sha256"))
    results = []
    for resource in list(work):
        executor = executors[resource["kind"]]
        if "budget" in inspect.signature(executor).parameters:
            result = executor(resource, budget=run_budget)
        else:
            result = executor(resource)
        results.append(result)
        if result.get("status") not in {"applied", "no_op"}:
            deleted = set(result.get("deleted", []))
            resource["eligible"] = [item for item in resource["eligible"]
                                    if item.get("release", item.get("archive", item.get("path"))) not in deleted]
            for key in ("counts", "reclaim", "audit_id", "pg_budget"):
                if key in result:
                    resource[key] = result[key]
            resource["last_apply_status"] = result.get("status")
            store.save_apply_plan(plan)
            progressed = deleted or any(
                r.get("status") == "applied"
                or (r.get("kind") == "pg_inbox" and r.get("status") == "partial")
                for r in results)
            return {"status": "partial" if progressed else "blocked",
                    "plan_id": plan["plan_id"], "reason": "remaining_work_requires_revalidation", "resources": results}
        store.set_resource_cursor(resource["resource_id"], resource.get("cursor_next"))
        resources.remove(resource)
        store.save_apply_plan(plan)
    store.finish_apply()
    return {"status": "partial" if blocked else "applied", "plan_id": plan["plan_id"], "resources": results,
            "blocked_resources": blocked}


def run_schedule(policy, state_dir: str, layout, *, now: float | None = None, snapshot=None, auto_apply: bool | None = None) -> dict:
    """Run one local scheduling tick under one non-blocking state lock."""
    import types
    from state import StateStore, StateError
    from report import snapshot_filesystem, classify_disk
    from identity import observe_host
    from logs import apply_logs
    from releases import apply_releases
    from backups import apply_backups
    now = time.time() if now is None else float(now)
    store = StateStore(state_dir, audit_retention_seconds=policy.raw["state"]["audit_retention_seconds"], audit_limit_bytes=policy.raw["state"]["audit_limit_bytes"])
    schedule = policy.raw["schedule"]
    with store.lock():
        host = observe_host(policy.capacity_root)
        store.bind_identity(hostname=host.hostname, filesystem_id=host.filesystem_id, capacity_root=policy.capacity_root, policy_sha256=policy.sha256)
        state = store.load()
        state["thresholds"] = policy.raw["thresholds"]
        store.save(state)
        snap = snapshot if snapshot is not None else snapshot_filesystem(policy.capacity_root)
        disk_status, _ = classify_disk(snap, policy.raw["thresholds"])
        state = store.observe(snap, now=now)
        growth = store.growth(now=now)
        effective = store.ttf_effective_status(disk_status, growth)
        hysteresis = store.hysteresis(effective, snap)
        prior = state.get("last_status")
        rank = {"normal": 0, "warning": 1, "critical": 2, "emergency": 3}
        if (prior in {"warning", "critical", "emergency"} and (effective not in rank or rank[effective] < rank[prior])
                and hysteresis.get("status") != "recovered"):
            effective = prior
        high = effective in {"warning", "critical", "emergency"}
        high_since = state.get("high_water_since")
        if high and high_since is None:
            high_since = now
        if not high:
            high_since = None
        last_maintenance = state.get("last_maintenance_at")
        if high:
            due = high_since is not None and now - high_since >= int(schedule["high_water_dwell_seconds"]) and (not isinstance(last_maintenance, (int, float)) or now - last_maintenance >= int(schedule["high_water_maintenance_interval_seconds"]))
        else:
            due = not isinstance(last_maintenance, (int, float)) or now - last_maintenance >= int(schedule["normal_maintenance_interval_seconds"])
        state["last_status"] = effective
        state["high_water_since"] = high_since
        state["last_sample_at"] = now
        store.save(state)
        store.audit({"event": "sample", "level": effective, "high_water": high, "due": due})
        auto = bool(schedule["auto_apply_enabled"] if auto_apply is None else auto_apply)
        common = {"mode": "schedule", "schema_version": 1, "sampled_at": now, "level": effective, "high_water": high, "maintenance_due": due, "auto_apply_enabled": auto, "growth": growth}
        if not auto:
            return {**common, "status": "disabled_sampled", "reason": "auto_apply_disabled"}
        if not due and store.incomplete_apply() is None:
            return {**common, "status": "no_op", "reason": "maintenance_not_due"}
        from budget import RunBudget
        from evidence import collect_docker_evidence
        run_budget = RunBudget.from_policy(policy)
        docker_evidence = collect_docker_evidence(policy, budget=run_budget)
        schedule_layout = discovered_layout(docker_evidence)
        cursors = {spec.resource_id: store.resource_cursor(spec.resource_id) for spec in policy.resources}
        auto_pg = bool(policy.raw["schedule"].get("auto_apply_pg_enabled", False))
        allowed_kinds = {"file_logs", "release_assets", "backup_sets", "build_cache"}
        if auto_pg:
            allowed_kinds.add("pg_inbox")
        pending = store.incomplete_apply()
        pending_manifest = pending.get("manifest") if isinstance(pending, dict) else None
        pending_resources = pending_manifest.get("resources") if isinstance(pending_manifest, dict) else None
        pg_pins = {item.get("resource_id"): item
                   for item in (pending_resources if isinstance(pending_resources, list) else [])
                   if isinstance(item, dict) and item.get("kind") == "pg_inbox"}
        plan = build_report(policy, mode="plan", layout=schedule_layout, run_budget=run_budget, state=store,
                            rotation_index=store.rotation_index(), resource_cursors=cursors,
                            docker_evidence=docker_evidence, auto_apply_kinds=allowed_kinds,
                            pg_allowed=auto_pg, pg_plan_pins=pg_pins)
        if plan.get("identity", {}).get("blocked", True):
            return {**common, "status": "blocked", "reason": "plan_blocked", "plan": plan}
        live_refs = (sorted(docker_evidence.live_image_ids())
                     if docker_evidence.references_complete else None)
        result = _execute_plan(store, plan, budget=run_budget, policy=policy,
                               current_identity=plan.get("identity"),
                               allowed_kinds=allowed_kinds, executors={
            "file_logs": __import__("logs").apply_logs,
            "release_assets": lambda resource, budget: __import__("releases").apply_releases(
                resource, budget=budget, live_image_ids=live_refs,
                current_docker_mounts=([mount["source"] for mount in docker_evidence.project_mounts("")]
                                       if docker_evidence.references_complete else None),
                require_current_mounts=True),
            "backup_sets": __import__("backups").apply_backups,
            "build_cache": lambda resource, budget: __import__("docker_cache").apply_docker_cache(
                resource, budget=budget, allow=True,
                evidence=docker_evidence, live_refs=live_refs),
            "pg_inbox": lambda resource, budget: __import__("pg_bridge").apply_resource(
                policy, resource, budget=budget)})
        state = store.load()
        state["last_maintenance_at"] = now
        store.save(state)
        store.audit({"event": "maintenance", "status": result["status"], "plan_id": result.get("plan_id")})
        return {**common, **result}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PowerSystem P1 capacity maintenance")
    parser.add_argument("command", choices=("report", "plan", "apply", "schedule"), help="report/plan are read-only; apply requires confirmation; schedule is the local tick entry")
    parser.add_argument("--policy", default=str(_default_policy()), help="strict schema_version=1 policy JSON")
    parser.add_argument("--state-dir", help="independent state directory (P1 writes only when explicitly selected)")
    parser.add_argument("--plan-file", help="plan JSON captured from a prior plan")
    parser.add_argument("--confirm-plan", help="exact plan_id confirmation")
    parser.add_argument("--schedule", action="store_true", help="local scheduling entry: daily normally, 10-minute high-water")
    parser.add_argument("--allow-simulator-apply", action="store_true", help="explicitly allow offline simulator ledger cleanup (lease still enforced)")
    parser.add_argument("--allow-builder-prune", action="store_true", help="explicitly allow dedicated-builder-scoped build cache prune")
    args = parser.parse_args(argv)

    if args.schedule and args.command != "schedule":
        _emit({"schema_version": 1, "status": "rejected", "reason": "use_schedule_command_for_minute_sampling"})
        return 3

    if args.command == "schedule":
        if not args.state_dir:
            _emit({"schema_version": 1, "mode": "schedule", "status": "rejected", "reason": "schedule_requires_state_dir"})
            return 3
        try:
            policy = load_policy(args.policy)
            state_dir = _validate_state_override(args.state_dir, policy)
            result = run_schedule(policy, state_dir, discovered_layout())
            _emit(result)
            if result["status"] in {"disabled_sampled", "no_op", "applied"}:
                return 0
            return 4 if result["status"] == "partial" else 2
        except (PolicyError, IdentityError, ValueError, OSError, StateError, LockBusy) as exc:
            _emit({"schema_version": 1, "mode": "schedule", "status": "error", "error_type": type(exc).__name__, "error": str(exc)})
            return 2

    if args.command == "apply":
        if not (args.plan_file and args.confirm_plan and args.state_dir):
            _emit({
                "schema_version": 1, "mode": "apply", "status": "rejected",
                "reason": "explicit_plan_file_confirm_and_state_dir_required",
                "deleter": "absent",
            })
            return 3
        try:
            policy = load_policy(args.policy)
            state_dir = _validate_state_override(args.state_dir, policy)
            from budget import RunBudget
            from evidence import collect_docker_evidence
            from plan_guard import PlanError, load_plan_file, validate_plan, validate_progress
            from state import StateStore
            from logs import apply_logs
            from releases import apply_releases
            from backups import apply_backups
            from simulator_ledger import apply_simulator_ledger
            from docker_cache import apply_docker_cache
            from pg_bridge import apply_resource as apply_pg_resource
            from identity import observe_host, verify_identity
            run_budget = RunBudget.from_policy(policy)
            supplied = load_plan_file(args.plan_file)
            if supplied.get("mode") != "plan" or supplied.get("plan_id") != args.confirm_plan:
                _emit({"schema_version": 1, "mode": "apply", "status": "rejected", "reason": "plan_binding_mismatch"})
                return 4
            docker_evidence = collect_docker_evidence(policy, budget=run_budget)
            layout = discovered_layout(docker_evidence)
            store = StateStore(state_dir, audit_retention_seconds=policy.raw["state"]["audit_retention_seconds"], audit_limit_bytes=policy.raw["state"]["audit_limit_bytes"])
            host = observe_host(policy.capacity_root)
            with store.lock():
                store.bind_identity(hostname=host.hostname, filesystem_id=host.filesystem_id, capacity_root=policy.capacity_root, policy_sha256=policy.sha256)
                check = verify_identity(policy)
                current_identity = {
                    "status": check.status, "blocked": check.blocked,
                    "host_path_verified": check.host_path_verified,
                    "project_resources_verified": check.project_resources_verified,
                    "reasons": list(check.reasons), "observed": check.observed,
                }
                try:
                    validate_plan(supplied, policy, current_identity, now=time.time(), budget=policy.raw["budgets"])
                except PlanError as exc:
                    _emit({"schema_version": 1, "mode": "apply", "status": "rejected",
                           "reason": str(exc), "plan_id": args.confirm_plan})
                    return 4
                if supplied.get("scan_complete") is not True:
                    _emit({"schema_version": 1, "mode": "apply", "status": "rejected",
                           "reason": "plan_scan_incomplete", "plan_id": args.confirm_plan})
                    return 4
                incomplete = store.incomplete_apply()
                if incomplete is not None:
                    if incomplete.get("plan_id") != args.confirm_plan:
                        _emit({"schema_version": 1, "mode": "apply", "status": "rejected",
                               "reason": "journal_plan_binding_mismatch"})
                        return 4
                    journal_plan = {
                        "mode": "plan", "plan_id": incomplete.get("plan_id"),
                        "manifest": incomplete.get("manifest"),
                        "manifest_sha256": incomplete.get("manifest_sha256"),
                    }
                    try:
                        validate_plan(journal_plan, policy, current_identity, now=time.time(),
                                      budget=policy.raw["budgets"], require_content_digest=False)
                        validate_progress(incomplete.get("plan") or {}, journal_plan["manifest"])
                    except PlanError as exc:
                        _emit({"schema_version": 1, "mode": "apply", "status": "rejected",
                               "reason": "journal_" + str(exc)})
                        return 4
                    execution_input = {"identity": current_identity, "plan_id": args.confirm_plan,
                                       "policy_sha256": policy.sha256,
                                       "manifest": incomplete.get("manifest"),
                                       "manifest_sha256": incomplete.get("manifest_sha256")}
                else:
                    if int(supplied.get("scan_rounds", 1)) > 1:
                        # Multi-round scan has already materialized the approved
                        # candidates; per-resource executors revalidate current
                        # evidence without creating a new approval manifest.
                        import copy as _copy
                        execution_input = dict(supplied)
                        execution_input["resources"] = _copy.deepcopy(
                            supplied.get("manifest", {}).get("resources", []))
                        execution_input["identity"] = current_identity
                    else:
                        supplied_cursors = {item.get("resource_id"): item.get("cursor_used")
                                            for item in supplied.get("manifest", {}).get("resources", [])
                                            if isinstance(item, dict)}
                        pg_pins = {item.get("resource_id"): item
                                   for item in supplied.get("manifest", {}).get("resources", [])
                                   if isinstance(item, dict) and item.get("kind") == "pg_inbox"}
                        fresh = build_report(policy, mode="plan", layout=layout, run_budget=run_budget,
                                             state=store, rotation_index=store.rotation_index(),
                                             resource_cursors=supplied_cursors,
                                             docker_evidence=docker_evidence, pg_allowed=True,
                                             pg_plan_pins=pg_pins)
                        if (fresh.get("content_digest") != supplied.get("content_digest")
                                or not supplied.get("content_digest")):
                            _emit({"schema_version": 1, "mode": "apply", "status": "rejected",
                                   "reason": "plan_content_changed_or_stale", "plan_id": args.confirm_plan})
                            return 4
                        fresh["plan_id"] = supplied["plan_id"]
                        fresh["manifest"] = supplied["manifest"]
                        fresh["manifest_sha256"] = supplied["manifest_sha256"]
                        fresh["content_digest"] = supplied["content_digest"]
                        execution_input = fresh
                live_refs = (sorted(docker_evidence.live_image_ids())
                             if docker_evidence.references_complete else None)
                executors = {
                    "file_logs": apply_logs,
                    "pg_inbox": lambda resource, budget: apply_pg_resource(policy, resource, budget=budget),
                    "release_assets": lambda resource, budget: apply_releases(
                        resource, budget=budget, live_image_ids=live_refs,
                        current_docker_mounts=([mount["source"] for mount in docker_evidence.project_mounts("")]
                                               if docker_evidence.references_complete else None),
                        require_current_mounts=True),
                    "backup_sets": apply_backups,
                    "simulator_ledger": lambda resource, budget: apply_simulator_ledger(
                        resource, allow=bool(args.allow_simulator_apply), budget=budget),
                    "build_cache": lambda resource, budget: apply_docker_cache(
                        resource, live_refs=live_refs, evidence=docker_evidence,
                        allow=bool(args.allow_builder_prune), budget=budget),
                }
                result = _execute_plan(store, execution_input, budget=run_budget, executors=executors,
                                       policy=policy, current_identity=current_identity)
                store.audit({"event": "apply", "plan_id": args.confirm_plan, "status": result["status"]})
            _emit({"schema_version": 1, "mode": "apply", **result})
            return 0 if result["status"] in {"applied", "no_op"} else 4
        except (PolicyError, IdentityError, ValueError, OSError, StateError, LockBusy) as exc:
            _emit({"schema_version": 1, "mode": "apply", "status": "error", "error_type": type(exc).__name__, "error": str(exc)})
            return 2

    try:
        policy = load_policy(args.policy)
        state_dir = _validate_state_override(args.state_dir, policy) if args.state_dir else policy.state_dir
        from budget import RunBudget
        from evidence import collect_docker_evidence
        run_budget = RunBudget.from_policy(policy)
        docker_evidence = collect_docker_evidence(policy, budget=run_budget)
        layout = discovered_layout(docker_evidence)
        if args.state_dir:
            from state import StateStore
            from identity import observe_host as _observe
            pre_store = StateStore(state_dir, audit_retention_seconds=policy.raw["state"]["audit_retention_seconds"], audit_limit_bytes=policy.raw["state"]["audit_limit_bytes"])
            with pre_store.lock():
                host_pre = _observe(policy.capacity_root)
                pre_store.bind_identity(hostname=host_pre.hostname, filesystem_id=host_pre.filesystem_id, capacity_root=policy.capacity_root, policy_sha256=policy.sha256)
                cursors = {spec.resource_id: pre_store.resource_cursor(spec.resource_id) for spec in policy.resources}
                report = build_report(policy, mode=args.command, layout=layout, state=pre_store, run_budget=run_budget,
                                      rotation_index=pre_store.rotation_index(), resource_cursors=cursors,
                                      docker_evidence=docker_evidence)
        else:
            report = build_report(policy, mode=args.command, layout=layout, run_budget=run_budget,
                                  docker_evidence=docker_evidence)
        if args.command == "plan" and os.environ.get("CAPACITY_TEST_CRASH_AFTER_SCAN") == "1":
            os._exit(137)
        report["state"]["state_dir"] = state_dir
        if args.state_dir:
            from state import StateStore
            from types import SimpleNamespace
            from identity import observe_host
            store = StateStore(state_dir, audit_retention_seconds=policy.raw["state"]["audit_retention_seconds"], audit_limit_bytes=policy.raw["state"]["audit_limit_bytes"])
            host = observe_host(policy.capacity_root)
            with store.lock():
                store.bind_identity(hostname=host.hostname, filesystem_id=host.filesystem_id, capacity_root=policy.capacity_root, policy_sha256=policy.sha256)
                disk = report["disk"]
                snapshot = SimpleNamespace(**{key: disk.get(key) for key in ("total_bytes", "used_bytes", "free_bytes", "inode_used", "inode_total")})
                state = store.load()
                state["thresholds"] = policy.raw["thresholds"]
                store.save(state)
                store.observe(snapshot)
                growth = store.growth()
                report["growth"] = growth
                effective = store.ttf_effective_status(report["status"], growth)
                hysteresis = store.hysteresis(effective, snapshot)
                rank = {"normal": 0, "warning": 1, "critical": 2, "emergency": 3}
                previous = hysteresis.get("previous")
                if (effective in rank and previous in rank and rank[effective] < rank[previous]
                        and hysteresis.get("status") != "recovered"):
                    effective = hysteresis["previous"]
                report["effective_status"] = effective
                report["hysteresis"] = hysteresis
                report["status"] = effective
                store.set_last_status(effective)
                store.audit({"event": "report", "mode": args.command, "status": report["status"], "policy_sha256": policy.sha256})
                report["state"]["writes"] = "explicit_state_dir"
                report["state"]["lock"] = "held"
        _emit(report)
        if report.get("status") == "blocked":
            return 2
        return 0
    except (PolicyError, IdentityError, OSError, ValueError, StateError, LockBusy) as exc:
        _emit({
            "schema_version": 1,
            "mode": args.command,
            "status": "error",
            "error": str(exc),
        })
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
