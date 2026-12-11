#!/usr/bin/env python3
"""Publish the backup collection manifest next to a finished encrypted archive.

Only the real backup flow calls this, after SHA256SUMS, the encrypted archive and
its digest exist. Values are computed from the actual files; nothing supplied by
an external caller is signed. The manifest stays small on purpose: the 1 MiB
content listing remains in the archive-internal SHA256SUMS.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

FORMAT = "powersystem-backup-collection/v1"
SHA256SUMS_NAME = "SHA256SUMS"
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_SHA256SUMS_BYTES = 64 * 1024 * 1024
MAX_RELEASE_MANIFEST_BYTES = 1024 * 1024
ARCHIVE_RE = re.compile(r"^powersystem-\d{8}T\d{6}Z\.tar\.gz\.gpg$")
RUN_ID_RE = re.compile(r"^powersystem-\d{8}T\d{6}Z$")
HEX_RE = re.compile(r"^[0-9a-f]{64}$")
TOP_KEYS = {"format", "run_id", "collected_at", "archive", "collection"}
ARCHIVE_KEYS = {"name", "bytes", "sha256"}
COLLECTION_KEYS = {"sha256sums", "release_assets_manifest"}
SUMS_KEYS = {"path", "bytes", "sha256", "entries"}
RELEASE_KEYS = {"path", "bytes", "sha256", "format", "release", "manifest_sha256"}


class ManifestError(ValueError):
    pass


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def regular_file(path: Path, label: str) -> os.stat_result:
    try:
        info = os.lstat(str(path))
    except OSError:
        raise ManifestError(label + "_missing")
    if stat.S_ISLNK(info.st_mode):
        raise ManifestError(label + "_is_symlink")
    if not stat.S_ISREG(info.st_mode):
        raise ManifestError(label + "_not_regular")
    return info


def parse_sha256sums(path: Path) -> dict:
    info = regular_file(path, "sha256sums")
    if info.st_size > MAX_SHA256SUMS_BYTES:
        raise ManifestError("sha256sums_too_large")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise ManifestError("sha256sums_unreadable")
    lines = text.splitlines()
    entries = 0
    seen: set[str] = set()
    for line in lines:
        if not line.strip():
            raise ManifestError("sha256sums_blank_line")
        if line.startswith("\\"):
            raise ManifestError("sha256sums_escaped_line")
        if "  " in line:
            digest, rest = line.split("  ", 1)
        elif " *" in line:
            digest, rest = line.split(" *", 1)
        else:
            raise ManifestError("sha256sums_format_invalid")
        digest = digest.strip().lower()
        rest = rest.strip()
        if not HEX_RE.match(digest):
            raise ManifestError("sha256sums_digest_invalid")
        if not rest or rest.startswith("/") or "\\" in rest or any(ord(ch) < 32 for ch in rest):
            raise ManifestError("sha256sums_path_unsafe")
        parts = rest.split("/")
        if ".." in parts:
            raise ManifestError("sha256sums_path_unsafe")
        if rest in seen:
            raise ManifestError("sha256sums_duplicate_path")
        seen.add(rest)
        entries += 1
    if entries == 0:
        raise ManifestError("sha256sums_empty")
    return {"bytes": info.st_size, "sha256": sha256_file(path), "entries": entries}


def release_binding(path: Path) -> dict:
    info = regular_file(path, "release_manifest")
    if info.st_size > MAX_RELEASE_MANIFEST_BYTES:
        raise ManifestError("release_manifest_too_large")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise ManifestError("release_manifest_invalid")
    if not isinstance(data, dict):
        raise ManifestError("release_manifest_invalid")
    if data.get("format") != "release-backup-assets/v1":
        raise ManifestError("release_manifest_format_changed")
    release = data.get("release")
    manifest_sha = data.get("manifest_sha256")
    if not isinstance(release, str) or not release:
        raise ManifestError("release_manifest_identity_missing")
    if not isinstance(manifest_sha, str) or not HEX_RE.match(manifest_sha):
        raise ManifestError("release_manifest_sha_invalid")
    if data.get("restore_activation_forbidden") is not True:
        raise ManifestError("release_manifest_activation_not_forbidden")
    return {"path": "release-assets/manifest.json", "bytes": info.st_size,
            "sha256": sha256_file(path), "format": "release-backup-assets/v1",
            "release": release, "manifest_sha256": manifest_sha}


def build_document(archive: Path, sums: Path, run_id: str, *, collected_at: str | None = None,
                   release_manifest: Path | None = None) -> dict:
    archive_info = regular_file(archive, "archive")
    if not ARCHIVE_RE.match(archive.name):
        raise ManifestError("archive_name_invalid")
    if not RUN_ID_RE.match(run_id):
        raise ManifestError("run_id_invalid")
    if archive.name != run_id + ".tar.gz.gpg":
        raise ManifestError("archive_run_id_mismatch")
    if sums.name != SHA256SUMS_NAME:
        raise ManifestError("sha256sums_path_not_fixed")
    sums_meta = parse_sha256sums(sums)
    when = collected_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        datetime.strptime(when, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise ManifestError("collected_at_invalid")
    document = {
        "format": FORMAT,
        "run_id": run_id,
        "collected_at": when,
        "archive": {"name": archive.name, "bytes": archive_info.st_size,
                    "sha256": sha256_file(archive)},
        "collection": {
            "sha256sums": {"path": SHA256SUMS_NAME, "bytes": sums_meta["bytes"],
                           "sha256": sums_meta["sha256"], "entries": sums_meta["entries"]},
        },
    }
    if release_manifest is not None:
        document["collection"]["release_assets_manifest"] = release_binding(release_manifest)
    return document


def serialize(document: dict) -> bytes:
    data = json.dumps(document, ensure_ascii=False, sort_keys=False,
                      separators=(",", ":")).encode("utf-8") + b"\n"
    if len(data) > MAX_MANIFEST_BYTES:
        raise ManifestError("manifest_too_large")
    return data


def write_exclusive(path: Path, data: bytes) -> None:
    if len(data) > MAX_MANIFEST_BYTES:
        raise ManifestError("manifest_too_large")
    parent = path.parent
    if not parent.is_dir():
        raise ManifestError("output_directory_missing")
    if os.path.lexists(str(path)):
        raise ManifestError("output_exists")
    temp = parent / ("." + path.name + "." + str(os.getpid()) + ".tmp")
    if os.path.lexists(str(temp)):
        raise ManifestError("temporary_output_exists")
    handle = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(str(temp), 0o600)
        except OSError:
            pass
        os.link(str(temp), str(path))
    except OSError as error:
        try:
            os.unlink(str(temp))
        except OSError:
            pass
        if error.errno == errno.EEXIST:
            raise ManifestError("output_exists")
        raise ManifestError("output_publish_failed")
    try:
        os.unlink(str(temp))
    except OSError:
        pass
    try:
        directory = os.open(str(parent), os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError:
        pass


def verify_archive_digest_file(path: Path, archive: Path, digest: str) -> None:
    info = regular_file(path, "archive_digest_file")
    if info.st_size > 4096:
        raise ManifestError("archive_digest_file_too_large")
    text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    if len(text) != 1:
        raise ManifestError("archive_digest_file_invalid")
    parts = text[0].split(None, 1)
    if len(parts) != 2 or not HEX_RE.match(parts[0]) or parts[1].lstrip("*") != archive.name:
        raise ManifestError("archive_digest_file_invalid")
    if parts[0] != digest:
        raise ManifestError("archive_digest_file_mismatch")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True)
    parser.add_argument("--sha256sums", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--collected-at")
    parser.add_argument("--release-manifest")
    parser.add_argument("--sha256-file")
    args = parser.parse_args(argv)
    archive = Path(args.archive)
    output = Path(args.output)
    try:
        document = build_document(archive, Path(args.sha256sums), args.run_id,
                                  collected_at=args.collected_at,
                                  release_manifest=(Path(args.release_manifest)
                                                    if args.release_manifest else None))
        if args.sha256_file:
            verify_archive_digest_file(Path(args.sha256_file), archive,
                                       document["archive"]["sha256"])
        data = serialize(document)
        expected = archive.name + ".manifest.json"
        if output.name != expected:
            raise ManifestError("output_name_not_bound_to_archive")
        write_exclusive(output, data)
    except ManifestError as error:
        print("collection_manifest_failed=" + str(error), file=sys.stderr)
        return 1
    print("collection_manifest=" + output.name)
    print("collection_manifest_sha256=" + sha256_bytes(data))
    print("collection_manifest_bytes=" + str(len(data)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
