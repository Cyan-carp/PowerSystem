#!/usr/bin/env python3
"""Validate that every project Compose service has bounded json-file logging.

This is a read-only source check. It does not recreate containers; existing
logs shrink only after a container is recreated with the new config.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

EXPECTED_MAX_SIZE = "20m"
EXPECTED_MAX_FILE = "5"


def repo_root_from_here() -> Path:
    return Path(__file__).resolve().parents[4]


def _compose_files(root: Path) -> list[Path]:
    files: list[Path] = []
    stages = root / "stages"
    if not stages.is_dir():
        return files
    for dirpath, dirnames, filenames in os.walk(stages):
        dirnames[:] = sorted(name for name in dirnames
                             if name not in {"node_modules", "artifacts", ".git", "__pycache__"})
        for name in sorted(filenames):
            lowered = name.lower()
            if "compose" in lowered and (lowered.endswith(".yaml") or lowered.endswith(".yml")):
                files.append(Path(dirpath) / name)
    return files


def _logging_ok(service: dict[str, Any]) -> bool:
    logging = service.get("logging")
    if not isinstance(logging, dict):
        return False
    if logging.get("driver") != "json-file":
        return False
    options = logging.get("options")
    if not isinstance(options, dict):
        return False
    return str(options.get("max-size")) == EXPECTED_MAX_SIZE and str(options.get("max-file")) == EXPECTED_MAX_FILE


def audit_compose_logging(root: Path | None = None) -> dict[str, Any]:
    root = Path(root) if root is not None else repo_root_from_here()
    files = _compose_files(root)
    result: dict[str, Any] = {
        "schema_version": 1,
        "status": "ok",
        "repo_root": str(root),
        "files_scanned": len(files),
        "services_scanned": 0,
        "missing": [],
        "parse_errors": [],
        "expected": {"driver": "json-file", "max-size": EXPECTED_MAX_SIZE, "max-file": EXPECTED_MAX_FILE},
    }
    try:
        import yaml
    except ImportError:
        result["status"] = "blocked"
        result["reason"] = "pyyaml_unavailable"
        return result
    for path in files:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            result["parse_errors"].append({"file": str(path), "error": type(exc).__name__})
            continue
        services = data.get("services") if isinstance(data, dict) else None
        if not isinstance(services, dict):
            continue
        for name, service in services.items():
            result["services_scanned"] += 1
            if not isinstance(service, dict) or not _logging_ok(service):
                result["missing"].append({"file": str(path), "service": str(name)})
    if result["parse_errors"]:
        result["status"] = "blocked"
        result["reason"] = "compose_parse_error"
    elif result["missing"]:
        result["status"] = "mismatch"
        result["reason"] = "service_logging_missing_or_unbounded"
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="check project Compose json-file rotation")
    parser.add_argument("--repo-root", default=str(repo_root_from_here()))
    args = parser.parse_args(argv)
    result = audit_compose_logging(Path(args.repo_root))
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return 0 if result["status"] == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
