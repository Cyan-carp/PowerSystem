#!/usr/bin/env python3
"""Verify saved image blobs in a restored release-assets tree.

New release-assets manifests record the full OCI descriptor proof. Older
archives without that proof keep the existing config-label check and are
reported as unproven rather than silently treated as fully verified.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True


def load_assets():
    spec = importlib.util.spec_from_file_location(
        "backup_assets", Path(__file__).with_name("backup-release-assets.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assets = load_assets()
    rows = [manifest["frontend_image"]] + list(manifest.get("manual_images", []))
    verified = []
    legacy = []
    for row in rows:
        if not row.get("saved_root_digest"):
            legacy.append(row.get("file"))
            continue
        result = assets.verify_saved_image(root / row["file"], row["image"])
        for key in ("saved_root_digest", "verified_blob_count", "saved_config_sha256"):
            if row.get(key) != result.get(key):
                raise ValueError("restored_image_graph_proof_changed:" + str(row.get("file")))
        verified.append({"file": row["file"], "image": row["image"],
                         "verified_blob_count": result["verified_blob_count"]})
    if not verified and not legacy:
        raise ValueError("restored_image_set_missing")
    print(json.dumps({"restored_oci_verified": len(verified), "legacy_unproven": legacy},
                     sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
