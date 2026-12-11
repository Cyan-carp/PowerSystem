#!/usr/bin/env python3
"""Restore-side collection binding checks and the final verified receipt.

The generic restore script proves what it actually ran through a phase log. This
helper refuses to bind unless the archive, the collection manifest, the inner
SHA256SUMS and the stop/cleanup evidence all match, and it publishes the receipt
atomically and exclusively after cleanup, never before.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
MAX_PHASES = 256
MAX_STOP_LOG_BYTES = 64 * 1024
MAX_RECEIPT_BYTES = 1024 * 1024
RECEIPT_FORMAT = "powersystem-restore-verification/v1"
STATE_FORMAT = "powersystem-restore-collection-state/v1"
PROJECT_RE = re.compile(r"^powersystem-restore-[0-9]+$")
PHASE_NAMES = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
CONTAINER_RE = re.compile(r"^[0-9a-f]{12,64}$")
REQUIRED_PASSED = (
    "archive_binding",
    "inner_sha256sums",
    "sha256sums_content",
    "config_required",
    "fresh_project",
    "pinned_images",
    "internal_network",
    "no_host_ports",
    "postgres_restore",
    "tdengine_restore",
    "queue_integrity",
)
ALLOWED_STATUS = {"passed", "not_applicable", "failed"}
STATE_KEYS = {"format", "run_id", "validated_at", "archive", "collection_manifest",
              "sha256sums", "release_assets_manifest"}
RECEIPT_KEYS = {"format", "status", "isolated_restore", "archive_sha256",
                "collection_manifest_sha256", "collection_content_hash", "run_id",
                "project", "completed_at", "archive", "collection", "phases",
                "stop_and_cleanup", "evidence_source"}


def load_backup_module():
    spec = importlib.util.spec_from_file_location(
        "backup_collection_manifest", HERE / "backup-collection-manifest.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backup = load_backup_module()
ManifestError = backup.ManifestError


class RestoreError(ValueError):
    pass


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_limited(path: Path, label: str, limit: int) -> bytes:
    info = backup.regular_file(path, label)
    if info.st_size > limit:
        raise RestoreError(label + "_too_large")
    try:
        return path.read_bytes()
    except OSError:
        raise RestoreError(label + "_unreadable")


def strict_keys(value, expected: set, label: str) -> None:
    if not isinstance(value, dict) or set(value) != expected:
        raise RestoreError(label + "_schema_changed")


def require_int(value, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RestoreError(label + "_invalid")
    return value


def validate_manifest(document) -> None:
    strict_keys(document, backup.TOP_KEYS, "manifest_top")
    if document["format"] != backup.FORMAT:
        raise RestoreError("manifest_format_changed")
    if not isinstance(document["run_id"], str) or not backup.RUN_ID_RE.match(document["run_id"]):
        raise RestoreError("manifest_run_id_invalid")
    if not isinstance(document["collected_at"], str) or not document["collected_at"].endswith("Z"):
        raise RestoreError("manifest_collected_at_invalid")
    strict_keys(document["archive"], backup.ARCHIVE_KEYS, "manifest_archive")
    if not isinstance(document["archive"]["name"], str) or not backup.ARCHIVE_RE.match(document["archive"]["name"]):
        raise RestoreError("manifest_archive_name_invalid")
    require_int(document["archive"]["bytes"], "manifest_archive_bytes")
    if not isinstance(document["archive"]["sha256"], str) or not backup.HEX_RE.match(document["archive"]["sha256"]):
        raise RestoreError("manifest_archive_sha_invalid")
    collection = document["collection"]
    if not isinstance(collection, dict) or not set(collection) <= backup.COLLECTION_KEYS:
        raise RestoreError("manifest_collection_schema_changed")
    if "sha256sums" not in collection:
        raise RestoreError("manifest_sha256sums_missing")
    strict_keys(collection["sha256sums"], backup.SUMS_KEYS, "manifest_sha256sums")
    if collection["sha256sums"]["path"] != backup.SHA256SUMS_NAME:
        raise RestoreError("manifest_sha256sums_path_not_fixed")
    require_int(collection["sha256sums"]["bytes"], "manifest_sha256sums_bytes")
    require_int(collection["sha256sums"]["entries"], "manifest_sha256sums_entries")
    if not isinstance(collection["sha256sums"]["sha256"], str) or not backup.HEX_RE.match(collection["sha256sums"]["sha256"]):
        raise RestoreError("manifest_sha256sums_sha_invalid")
    if "release_assets_manifest" in collection:
        release = collection["release_assets_manifest"]
        strict_keys(release, backup.RELEASE_KEYS, "manifest_release_assets")
        if release["path"] != "release-assets/manifest.json":
            raise RestoreError("manifest_release_path_changed")
        require_int(release["bytes"], "manifest_release_bytes")
        if not isinstance(release["sha256"], str) or not backup.HEX_RE.match(release["sha256"]):
            raise RestoreError("manifest_release_sha_invalid")
        if release["format"] != "release-backup-assets/v1":
            raise RestoreError("manifest_release_format_changed")
        if not isinstance(release["release"], str) or not release["release"]:
            raise RestoreError("manifest_release_identity_missing")
        if not isinstance(release["manifest_sha256"], str) or not backup.HEX_RE.match(release["manifest_sha256"]):
            raise RestoreError("manifest_release_binding_invalid")


def validate_archive(archive: Path, expected_name: str, expected_bytes: int,
                     expected_sha: str) -> None:
    info = backup.regular_file(archive, "archive")
    if archive.name != expected_name:
        raise RestoreError("archive_name_changed")
    if info.st_size != expected_bytes:
        raise RestoreError("archive_bytes_changed")
    if backup.sha256_file(archive) != expected_sha:
        raise RestoreError("archive_sha256_changed")


def check_manifest(args) -> int:
    manifest_path = Path(args.manifest)
    archive = Path(args.archive)
    data = read_limited(manifest_path, "manifest", backup.MAX_MANIFEST_BYTES)
    try:
        document = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RestoreError("manifest_invalid_json")
    validate_manifest(document)
    if document["run_id"] != args.run_id:
        raise RestoreError("manifest_run_id_changed")
    if archive.name != document["archive"]["name"]:
        raise RestoreError("manifest_archive_name_changed")
    if archive.name != args.run_id + ".tar.gz.gpg":
        raise RestoreError("archive_run_id_mismatch")
    validate_archive(archive, document["archive"]["name"],
                     document["archive"]["bytes"], document["archive"]["sha256"])
    sums = document["collection"]["sha256sums"]
    state = {
        "format": STATE_FORMAT,
        "run_id": document["run_id"],
        "validated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "archive": {"name": archive.name, "bytes": document["archive"]["bytes"],
                    "sha256": document["archive"]["sha256"]},
        "collection_manifest": {"path": str(manifest_path),
                                "bytes": len(data), "sha256": sha256_bytes(data)},
        "sha256sums": {"path": sums["path"], "bytes": sums["bytes"],
                       "sha256": sums["sha256"], "entries": sums["entries"]},
    }
    if "release_assets_manifest" in document["collection"]:
        release = document["collection"]["release_assets_manifest"]
        state["release_assets_manifest"] = {
            "path": release["path"], "bytes": release["bytes"],
            "sha256": release["sha256"], "release": release["release"],
            "manifest_sha256": release["manifest_sha256"]}
    backup.write_exclusive(Path(args.state_out), json.dumps(state, ensure_ascii=False,
                                                             indent=2).encode("utf-8") + b"\n")
    print("collection_manifest_ok=true")
    print("collection_manifest_sha256=" + state["collection_manifest"]["sha256"])
    print("archive_sha256=" + state["archive"]["sha256"])
    print("archive_bytes=" + str(state["archive"]["bytes"]))
    return 0


def load_state(path: Path) -> dict:
    data = read_limited(path, "state", backup.MAX_MANIFEST_BYTES)
    try:
        state = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RestoreError("state_invalid_json")
    required = {"format", "run_id", "validated_at", "archive",
                "collection_manifest", "sha256sums"}
    allowed = required | {"release_assets_manifest"}
    if not isinstance(state, dict) or not required <= set(state) or not set(state) <= allowed:
        raise RestoreError("state_top_schema_changed")
    if state["format"] != STATE_FORMAT:
        raise RestoreError("state_format_changed")
    return state


def verify_inner(args) -> int:
    state = load_state(Path(args.state))
    root = Path(args.root)
    if not root.is_dir():
        raise RestoreError("restore_root_missing")
    sums = state["sha256sums"]
    inner = root / sums["path"]
    data = read_limited(inner, "inner_sha256sums", backup.MAX_SHA256SUMS_BYTES)
    if len(data) != sums["bytes"]:
        raise RestoreError("inner_sha256sums_bytes_changed")
    if sha256_bytes(data) != sums["sha256"]:
        raise RestoreError("inner_sha256sums_sha256_changed")
    parsed = backup.parse_sha256sums(inner)
    if parsed["entries"] != sums["entries"]:
        raise RestoreError("inner_sha256sums_entries_changed")
    print("inner_sha256sums_ok=true")
    print("inner_sha256sums_entries=" + str(parsed["entries"]))
    return 0


def phase(args) -> int:
    if args.status not in ALLOWED_STATUS:
        raise RestoreError("phase_status_invalid")
    if not PHASE_NAMES.match(args.name):
        raise RestoreError("phase_name_invalid")
    detail = args.detail or ""
    if len(detail) > 500 or "\n" in detail or "\r" in detail:
        raise RestoreError("phase_detail_invalid")
    if args.status == "not_applicable" and not detail:
        raise RestoreError("phase_not_applicable_without_reason")
    line = json.dumps({"name": args.name, "status": args.status, "detail": detail},
                      ensure_ascii=False, separators=(",", ":")) + "\n"
    path = Path(args.log)
    handle = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(handle, line.encode("utf-8"))
        os.fsync(handle)
    finally:
        os.close(handle)
    return 0


def read_phases(path: Path) -> list:
    data = read_limited(path, "phase_log", backup.MAX_MANIFEST_BYTES)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise RestoreError("phase_log_unreadable")
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        raise RestoreError("phase_log_empty")
    if len(lines) > MAX_PHASES:
        raise RestoreError("phase_log_too_long")
    phases = []
    seen = set()
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            raise RestoreError("phase_entry_invalid")
        if not isinstance(item, dict) or set(item) != {"name", "status", "detail"}:
            raise RestoreError("phase_entry_schema_changed")
        if item["status"] not in ALLOWED_STATUS:
            raise RestoreError("phase_status_invalid")
        if not isinstance(item["name"], str) or not PHASE_NAMES.match(item["name"]):
            raise RestoreError("phase_name_invalid")
        if item["name"] in seen:
            raise RestoreError("phase_duplicated")
        if item["status"] == "failed":
            raise RestoreError("phase_failed:" + item["name"])
        if item["status"] == "not_applicable" and not item["detail"]:
            raise RestoreError("phase_not_applicable_without_reason")
        seen.add(item["name"])
        phases.append(item)
    by_name = {item["name"]: item["status"] for item in phases}
    for name in REQUIRED_PASSED:
        if by_name.get(name) != "passed":
            raise RestoreError("phase_required_not_passed:" + name)
    return phases


def read_stop_log(path: Path) -> tuple[list, str]:
    data = read_limited(path, "stop_log", MAX_STOP_LOG_BYTES)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise RestoreError("stop_log_unreadable")
    stopped = []
    ok_lines = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("restore_stopped_container="):
            ident = line.split("=", 1)[1]
            if not CONTAINER_RE.match(ident):
                raise RestoreError("stop_log_id_invalid")
            stopped.append(ident)
        elif line == "restore_containers_stopped=true":
            ok_lines += 1
        elif line == "restore_containers_stopped=false":
            raise RestoreError("stop_log_reports_failure")
        elif line.startswith(("restore_stop_failed=", "restore_stop_query_failed=",
                              "restore_dsn_cleanup_failed=")):
            raise RestoreError("stop_log_reports_failure")
    if ok_lines != 1:
        raise RestoreError("stop_log_success_marker_changed")
    if not stopped:
        raise RestoreError("stop_log_no_container_stopped")
    return stopped, sha256_bytes(data)


def build_receipt(args):
    state = load_state(Path(args.state))
    if state["run_id"] != args.run_id:
        raise RestoreError("state_run_id_changed")
    if not PROJECT_RE.match(args.project):
        raise RestoreError("project_name_invalid")
    archive = Path(args.archive)
    manifest = Path(args.manifest)
    receipt = Path(args.receipt)
    expected_receipt = args.run_id + ".tar.gz.gpg.restore-verified.json"
    if receipt.name != expected_receipt:
        raise RestoreError("receipt_name_not_bound_to_archive")
    validate_archive(archive, state["archive"]["name"], state["archive"]["bytes"],
                     state["archive"]["sha256"])
    manifest_info = backup.regular_file(manifest, "manifest")
    if manifest_info.st_size > backup.MAX_MANIFEST_BYTES:
        raise RestoreError("manifest_too_large")
    manifest_data = manifest.read_bytes()
    manifest_sha = sha256_bytes(manifest_data)
    if manifest_sha != state["collection_manifest"]["sha256"]:
        raise RestoreError("collection_manifest_changed")
    phases = read_phases(Path(args.phases))
    stopped, stop_sha = read_stop_log(Path(args.stop_log))
    if args.dsn and os.path.lexists(args.dsn):
        raise RestoreError("dsn_not_cleaned")
    completed = args.completed_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        datetime.strptime(completed, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise RestoreError("completed_at_invalid")
    sums = state["sha256sums"]
    document = {
        "format": RECEIPT_FORMAT,
        "status": "ok",
        "isolated_restore": True,
        "archive_sha256": state["archive"]["sha256"],
        "collection_manifest_sha256": manifest_sha,
        "collection_content_hash": manifest_sha,
        "run_id": state["run_id"],
        "project": args.project,
        "completed_at": completed,
        "archive": {"name": state["archive"]["name"], "bytes": state["archive"]["bytes"]},
        "collection": {"sha256sums_sha256": sums["sha256"], "sha256sums_bytes": sums["bytes"],
                       "sha256sums_entries": sums["entries"]},
        "phases": phases,
        "stop_and_cleanup": {"containers_stopped": True, "stopped_containers": stopped,
                             "dsn_cleaned": True, "evidence_sha256": stop_sha},
        "evidence_source": "restore-verify.sh phases",
    }
    data = json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
    if len(data) > MAX_RECEIPT_BYTES:
        raise RestoreError("receipt_too_large")
    return receipt, document, data


def finalize(args) -> int:
    receipt, document, data = build_receipt(args)
    backup.write_exclusive(receipt, data)
    print("restore_receipt=" + receipt.name)
    print("restore_receipt_sha256=" + sha256_bytes(data))
    print("restore_receipt_bytes=" + str(len(data)))
    return 0


def write_temp_exclusive(path: Path, data: bytes) -> None:
    if len(data) > MAX_RECEIPT_BYTES:
        raise RestoreError("receipt_too_large")
    if not path.parent.is_dir():
        raise RestoreError("receipt_temp_directory_missing")
    if os.path.lexists(str(path)):
        raise RestoreError("receipt_temp_exists")
    handle = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(str(path), 0o600)
        except OSError:
            pass
    except OSError:
        raise RestoreError("receipt_temp_write_failed")


def validate_prepared_receipt(data: bytes, args) -> dict:
    try:
        document = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RestoreError("receipt_temp_invalid")
    if not isinstance(document, dict):
        raise RestoreError("receipt_temp_invalid")
    if (document.get("format") != RECEIPT_FORMAT or document.get("status") != "ok"
            or document.get("isolated_restore") is not True):
        raise RestoreError("receipt_temp_status_changed")
    if document.get("run_id") != args.run_id or document.get("project") != args.project:
        raise RestoreError("receipt_temp_identity_changed")
    archive = document.get("archive")
    if not isinstance(archive, dict) or archive.get("name") != args.run_id + ".tar.gz.gpg":
        raise RestoreError("receipt_temp_archive_changed")
    archive_bytes = archive.get("bytes")
    archive_sha = archive.get("sha256")
    if isinstance(archive_bytes, bool) or not isinstance(archive_bytes, int) or archive_bytes < 0:
        raise RestoreError("receipt_temp_archive_changed")
    if not isinstance(archive_sha, str) or not backup.HEX_RE.match(archive_sha):
        raise RestoreError("receipt_temp_archive_changed")
    if document.get("archive_sha256") != archive_sha:
        raise RestoreError("receipt_temp_archive_changed")
    manifest_sha = document.get("collection_manifest_sha256")
    if not isinstance(manifest_sha, str) or not backup.HEX_RE.match(manifest_sha):
        raise RestoreError("receipt_temp_collection_changed")
    if document.get("collection_content_hash") != manifest_sha:
        raise RestoreError("receipt_temp_collection_changed")
    return document


def prepare(args) -> int:
    receipt, document, data = build_receipt(args)
    temp = Path(args.receipt_temp)
    if temp.name == receipt.name:
        raise RestoreError("receipt_temp_not_distinct")
    write_temp_exclusive(temp, data)
    digest = sha256_bytes(data)
    backup.write_exclusive(Path(args.digest_file), (digest + "\n").encode("utf-8"))
    print("restore_receipt_prepared=" + temp.name)
    print("restore_receipt_sha256=" + digest)
    print("restore_receipt_bytes=" + str(len(data)))
    return 0


def commit(args) -> int:
    receipt = Path(args.receipt)
    temp = Path(args.receipt_temp)
    digest_raw = read_limited(Path(args.digest_file), "receipt_digest", 256)
    try:
        expected = digest_raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise RestoreError("receipt_digest_invalid")
    if not backup.HEX_RE.match(expected):
        raise RestoreError("receipt_digest_invalid")
    data = read_limited(temp, "receipt_temp", MAX_RECEIPT_BYTES)
    if sha256_bytes(data) != expected:
        raise RestoreError("receipt_temp_changed")
    document = validate_prepared_receipt(data, args)
    expected_receipt = args.run_id + ".tar.gz.gpg.restore-verified.json"
    if receipt.name != expected_receipt:
        raise RestoreError("receipt_name_not_bound_to_archive")
    validate_archive(Path(args.archive), document["archive"]["name"],
                     document["archive"]["bytes"], document["archive"]["sha256"])
    manifest_data = read_limited(Path(args.manifest), "manifest", backup.MAX_MANIFEST_BYTES)
    if sha256_bytes(manifest_data) != document["collection_manifest_sha256"]:
        raise RestoreError("collection_manifest_changed")
    if os.path.lexists(str(receipt)):
        raise RestoreError("output_exists")
    try:
        os.link(str(temp), str(receipt))
    except OSError:
        if os.path.lexists(str(receipt)):
            raise RestoreError("output_exists")
        raise RestoreError("receipt_publish_failed")
    try:
        os.unlink(str(temp))
    except OSError:
        pass
    try:
        directory = os.open(str(receipt.parent), os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError:
        pass
    print("restore_receipt=" + receipt.name)
    print("restore_receipt_sha256=" + expected)
    print("restore_receipt_bytes=" + str(len(data)))
    return 0


def run(command: str, args) -> int:
    if command == "check-manifest":
        return check_manifest(args)
    if command == "verify-inner":
        return verify_inner(args)
    if command == "phase":
        return phase(args)
    if command == "finalize":
        return finalize(args)
    if command == "prepare":
        return prepare(args)
    if command == "commit":
        return commit(args)
    raise RestoreError("unknown_command")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check-manifest")
    check.add_argument("--archive", required=True)
    check.add_argument("--manifest", required=True)
    check.add_argument("--run-id", required=True)
    check.add_argument("--state-out", required=True)

    inner = sub.add_parser("verify-inner")
    inner.add_argument("--state", required=True)
    inner.add_argument("--root", required=True)

    record = sub.add_parser("phase")
    record.add_argument("--log", required=True)
    record.add_argument("--name", required=True)
    record.add_argument("--status", required=True)
    record.add_argument("--detail", default="")

    end = sub.add_parser("finalize")
    end.add_argument("--state", required=True)
    end.add_argument("--archive", required=True)
    end.add_argument("--manifest", required=True)
    end.add_argument("--phases", required=True)
    end.add_argument("--stop-log", required=True)
    end.add_argument("--receipt", required=True)
    end.add_argument("--run-id", required=True)
    end.add_argument("--project", required=True)
    end.add_argument("--dsn", default="")
    end.add_argument("--completed-at")

    prep = sub.add_parser("prepare")
    prep.add_argument("--state", required=True)
    prep.add_argument("--archive", required=True)
    prep.add_argument("--manifest", required=True)
    prep.add_argument("--phases", required=True)
    prep.add_argument("--stop-log", required=True)
    prep.add_argument("--receipt", required=True)
    prep.add_argument("--receipt-temp", required=True)
    prep.add_argument("--digest-file", required=True)
    prep.add_argument("--run-id", required=True)
    prep.add_argument("--project", required=True)
    prep.add_argument("--dsn", default="")
    prep.add_argument("--completed-at")

    finish = sub.add_parser("commit")
    finish.add_argument("--archive", required=True)
    finish.add_argument("--manifest", required=True)
    finish.add_argument("--receipt", required=True)
    finish.add_argument("--receipt-temp", required=True)
    finish.add_argument("--digest-file", required=True)
    finish.add_argument("--run-id", required=True)
    finish.add_argument("--project", required=True)

    args = parser.parse_args(argv)
    try:
        return run(args.command, args)
    except (ManifestError, RestoreError) as error:
        print("restore_collection_failed=" + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
