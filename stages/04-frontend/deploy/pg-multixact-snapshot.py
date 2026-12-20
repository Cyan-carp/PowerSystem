#!/usr/bin/env python3
"""Periodic read-only snapshot of PostgreSQL multixact storage for the observatory.

The API validates freshness and exposes the values on the server disk page.
A failed read writes null fields with a bounded error list; stale values are
never carried forward.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

from pg_maintenance_common import DASHBOARD, atomic_write_json, collect_monitoring, container_name


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=pathlib.Path,
                        default=DASHBOARD / "pg-maintenance.json")
    parser.add_argument("--container", default=container_name())
    args = parser.parse_args()
    snapshot = collect_monitoring(args.container)
    atomic_write_json(args.output, snapshot)
    print(json.dumps({
        "output": str(args.output),
        "observed_at": snapshot["observed_at"],
        "errors": snapshot["errors"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
