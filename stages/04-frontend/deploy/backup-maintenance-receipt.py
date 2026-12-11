#!/usr/bin/env python3
"""Bind a backup pause/resume to its real maintenance ancestry.

The existing telemetry-maintenance.py CLI remains the owner of maintenance
state. This helper only adds the r4 rule: when the live container baseline has
drifted because a previous backup restarted a writer, prove the restart chain
from retained maintenance receipts instead of moving or weakening the active
acceptance baseline.
"""

from __future__ import annotations

import argparse
import datetime
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True


def load_controller(project_dir: Path):
    path = project_dir / "stages/04-frontend/deploy/production-stack.py"
    spec = importlib.util.spec_from_file_location("backup_controller", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("production_stack_controller_unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def snapshot(module, path, *, after=False, archive=None, previous_receipt=None):
    if after or archive is not None:
        return module.backup_maintenance_snapshot(path, after=after, archive=archive)
    try:
        return module.backup_maintenance_snapshot(path)
    except module.Blocked as error:
        if str(error) != "running_baseline_drift":
            raise

    backups = Path(module.BACKUP_DIR).resolve()
    pointer = module.read(module.STATE_DIR / "active.json")
    release_path, _ = module.active()
    baseline = module.read(release_path / pointer["gate_file"])["states"]
    rows = module.inspect()
    module.healthy(rows)
    current = module.states(rows)

    chosen = previous_receipt or os.environ.get("POWERSYSTEM_CAP_PREVIOUS_MAINTENANCE_RECEIPT")
    if not chosen:
        raise module.Blocked("backup_previous_maintenance_receipt_required")
    raw_receipt = Path(chosen)
    if raw_receipt.is_symlink():
        raise module.Blocked("backup_maintenance_receipt_redirected")
    receipt_path = raw_receipt.resolve()
    first_path = receipt_path
    expected = current
    seen = set()
    for _ in range(8):
        if (receipt_path.parent != backups or receipt_path.is_symlink()
                or not re.fullmatch(
                    r"powersystem-\d{8}T\d{6}Z\.tar\.gz\.gpg\.v4-maintenance\.json",
                    receipt_path.name)):
            raise module.Blocked("backup_maintenance_receipt_path_invalid")
        if receipt_path in seen:
            raise module.Blocked("backup_maintenance_receipt_repeated")
        seen.add(receipt_path)
        value = module.read(receipt_path)
        if value.get("version") != 1 or value.get("active") != pointer:
            raise module.Blocked("backup_maintenance_receipt_mismatch")
        if value.get("after") != expected:
            raise module.Blocked("backup_maintenance_receipt_chain_mismatch")
        module.maintenance_states_match(value.get("before"), value.get("after"),
                                        value.get("telemetry"))
        resumed = datetime.datetime.fromisoformat(value["resumed_at"])
        if resumed.tzinfo is None:
            raise module.Blocked("backup_maintenance_receipt_timezone_missing")
        age = datetime.datetime.now(datetime.timezone.utc).timestamp() - resumed.timestamp()
        if not 0 <= age <= 86400:
            raise module.Blocked("backup_maintenance_receipt_expired")
        archived = Path(str(receipt_path).removesuffix(".v4-maintenance.json"))
        timing_path = Path(str(archived).removesuffix(".tar.gz.gpg") + ".timing.json")
        if timing_path.is_symlink():
            raise module.Blocked("backup_maintenance_timing_redirected")
        timing = module.read(timing_path)
        if not any(span.get("name") == "v4_pause" for span in timing.get("spans", [])):
            raise module.Blocked("backup_maintenance_pause_unproven")
        if archived.is_symlink():
            raise module.Blocked("backup_maintenance_archive_redirected")
        if value.get("archive") is None:
            if (timing.get("status") != "failed" or timing.get("archive_bytes") != 0
                    or timing.get("uploads") or archived.exists()):
                raise module.Blocked("backup_maintenance_failed_receipt_invalid")
        else:
            if (timing.get("status") != "ok" or timing.get("uploads")
                    or value.get("archive") != archived.name
                    or module.sha(archived) != value.get("sha256")):
                raise module.Blocked("backup_maintenance_archive_receipt_invalid")
        if value.get("before") == baseline:
            break
        previous = value.get("previous_receipt") or {}
        previous_raw = Path(str(previous.get("path") or ""))
        if previous_raw.is_symlink():
            raise module.Blocked("backup_maintenance_previous_receipt_redirected")
        previous_path = previous_raw.resolve()
        if (not previous_path.is_file()
                or module.sha(previous_path) != previous.get("sha256")):
            raise module.Blocked("backup_maintenance_previous_receipt_changed")
        expected = value.get("before")
        receipt_path = previous_path
    else:
        raise module.Blocked("backup_maintenance_restart_chain_too_long")

    module.write(Path(path), {
        "version": 1,
        "active": pointer,
        "before": current,
        "started_at": module.now(),
        "previous_receipt": {"path": str(first_path), "sha256": module.sha(first_path)},
        "restart_ancestry_depth": len(seen),
        "acceptance_issued": False,
        "scope": "owned backup pause/resume ancestry only; active gate unchanged",
    })
    return {"status": "ancestry_bound", "restart_ancestry_depth": len(seen),
            "active": pointer["release"], "acceptance_issued": False}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--after", action="store_true")
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--previous-receipt", type=Path)
    args = parser.parse_args(argv)
    try:
        module = load_controller(args.project_dir)
        result = snapshot(module, args.state, after=args.after, archive=args.archive,
                          previous_receipt=args.previous_receipt)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
        print(json.dumps({"status": "blocked", "error": str(error)}, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
