#!/usr/bin/env python3
"""Offline, evidence-bound budget arithmetic for the CAP new lifecycle.

This module only reads local evidence files. It validates the source SHAs,
lifecycle identity, database name and strict UTC order. It never connects to
the server and never generates a total gap from unknown upper bounds.

PG database_size is inclusive of relation indexes and TOAST; WAL is separate.
generated file-size growth is unknown unless a real initial file-size evidence
exists. Missing bounds remain null, not a scenario reserve.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
from decimal import Decimal
from pathlib import Path


def _raw(path):
    return Path(path).read_bytes()


class QgaInputError(ValueError):
    pass


def _doc(path):
    raw = _raw(path)
    outer = json.loads(raw)
    markers = ("out-data", "exitcode", "exited", "out-truncated")
    if any(key in outer for key in markers):
        for key in ("exitcode", "exited", "out-truncated", "out-data"):
            if key not in outer:
                raise QgaInputError("qga_envelope_missing:" + key)
        if outer.get("exitcode") != 0:
            raise QgaInputError("qga_exitcode_nonzero")
        if not outer.get("exited"):
            raise QgaInputError("qga_not_exited")
        if outer.get("out-truncated") != 0:
            raise QgaInputError("qga_output_truncated")
        if not isinstance(outer.get("out-data"), str):
            raise QgaInputError("qga_out_data_missing")
        inner = json.loads(outer["out-data"])
    else:
        inner = outer
    return raw, outer, inner


def _kind(outer):
    return "qga" if "out-data" in outer else "derived_summary"


def _time_field(value, label):
    if not isinstance(value, str) or not value:
        raise ValueError("time_missing:" + label)
    return _time(value)


def _time(value):
    parsed = datetime.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp_without_timezone")
    return parsed


def _seconds(start, end):
    delta = end - start
    return (Decimal(delta.days) * Decimal(86400) + Decimal(delta.seconds)
            + Decimal(delta.microseconds) / Decimal(1000000)).quantize(Decimal("0.000001"))


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def initial_pg(path, database):
    raw, outer, inner = _doc(path)
    if not database:
        raise ValueError("current_database_identity_missing")
    rows = inner["db_sizes"][0]
    row = next((item for item in rows if item.get("db") == database), None)
    if row is None:
        raise ValueError("initial_database_not_present:" + database)
    return {"source": str(path), "sha256": _sha(raw), "utc": inner["utc"], "kind": _kind(outer),
            "database": row["db"], "database_identity_source": "out-data.db_sizes[0].db",
            "database_bytes": int(row["bytes"]), "wal_bytes": int(inner["wal_bytes"]),
            "fields": {"utc": "out-data.utc", "database_bytes": "out-data.db_sizes[0][db=" + database + "].bytes",
                       "wal_bytes": "out-data.wal_bytes"}}


def later_pg(path):
    raw, outer, inner = _doc(path)
    row = inner["database"][0]
    database = row.get("db") if isinstance(row.get("db"), str) else None
    return {"source": str(path), "sha256": _sha(raw), "utc": row["utc"], "kind": _kind(outer),
            "database": database,
            "database_identity_source": ("out-data.database[0].db" if database else
                                         "unknown_legacy_missing_database_name_field"),
            "database_bytes": int(row["database_bytes"]), "wal_bytes": int(row["wal_bytes"]),
            "fields": {"utc": "out-data.database[0].utc", "database_bytes": "out-data.database[0].database_bytes",
                       "wal_bytes": "out-data.database[0].wal_bytes"}}


def current_pg(path):
    raw, outer, inner = _doc(path)
    database = json.loads(inner["database"]) if isinstance(inner["database"], str) else inner["database"]
    wal = json.loads(inner["wal"]) if isinstance(inner["wal"], str) else inner["wal"]
    database_name = database.get("database") if isinstance(database, dict) else None
    return {"source": str(path), "sha256": _sha(raw), "utc": inner["at"], "kind": _kind(outer),
            "database": database_name,
            "database_identity_source": ("database.database" if database_name else
                                         "missing_database_name_field"),
            "database_bytes": int(database["size_bytes"]), "wal_bytes": int(wal["wal_bytes"]),
            "fields": {"utc": "at", "database_bytes": "database.size_bytes",
                       "wal_bytes": "wal.wal_bytes"}}


def simulator_initial(path):
    raw, outer, inner = _doc(path)
    return {"source": str(path), "sha256": _sha(raw), "utc": inner["utc"], "kind": _kind(outer),
            "generated_rows": int(inner["seed"]["generated_rows"]),
            "retention_index": bool(inner["seed"]["retention_index"]),
            "fields": {"utc": "out-data.utc", "generated_rows": "out-data.seed.generated_rows",
                       "retention_index": "out-data.seed.retention_index"}}


def simulator_start(path):
    raw, outer, inner = _doc(path)
    return {"source": str(path), "sha256": _sha(raw), "kind": _kind(outer),
            "started_at": inner["bindings"]["simulator"]["started_at"],
            "fields": {"started_at": "out-data.bindings.simulator.started_at"}}


def current_simulator(path):
    raw = _raw(path)
    inner = json.loads(raw)
    sim = inner["simulator"]
    return {"source": str(path), "sha256": _sha(raw), "utc": inner["at"],
            "kind": "derived_summary",
            "generated_bytes": int(sim["bytes"]),
            "generated_rows_upper_bound": int(sim["generated_max_rowid"]),
            "retention_index_info": sim.get("retention_index_info"),
            "capacity_lock": sim.get("capacity_lock"),
            "capacity_lease": sim.get("capacity_lease"),
            "fields": {"utc": "at", "generated_bytes": "simulator.bytes",
                       "generated_rows_upper_bound": "simulator.generated_max_rowid"}}

def current_probe(path):
    raw = _raw(path)
    inner = json.loads(raw)
    return {"source": str(path), "sha256": _sha(raw),
            "utc": inner["collected_at_utc"], "kind": "derived_summary",
            "identity": inner["identity"],
            "space": inner.get("space"),
            "budget_trend": inner.get("budget_trend"),
            "fields": {"utc": "collected_at_utc", "active": "identity.active",
                       "space": "space.data_path"}}


def _sum_verified_map(values):
    if not isinstance(values, dict) or not values:
        raise ValueError("missing_bytes_map")
    numbers = []
    for value in values.values():
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("invalid_bytes_value")
        numbers.append(value)
    return sum(numbers)


def _group(item, commands=None):
    if not isinstance(item, dict):
        return {"status": "unknown", "reason": "group_missing"}
    if item.get("error"):
        return {"status": "unknown", "reason": "group_error",
                "detail": str(item.get("detail") or item.get("error"))[:240]}
    try:
        apparent = _sum_verified_map(item.get("apparent_bytes"))
        allocated = _sum_verified_map(item.get("allocated_bytes"))
    except ValueError as error:
        return {"status": "unknown", "reason": str(error)}
    if item.get("st_dev") is None:
        return {"status": "unknown", "reason": "device_missing"}
    return {"status": "verified", "apparent_bytes": apparent,
            "allocated_bytes": allocated, "st_dev": item.get("st_dev"),
            "commands": commands}


def allocated_groups(path):
    raw = _raw(path)
    inner = json.loads(raw)
    commands = inner.get("commands")
    groups = {}
    for name in ("backup_root", "restore_clear_dirs", "restore_volumes", "tdengine", "pg_data_volume"):
        groups[name] = _group(inner.get(name), commands)
    archives = []
    for item in inner.get("archives", []):
        records = {key: item.get(key) for key in
                   ("file", "device", "apparent_bytes", "allocated_bytes")}
        records["status"] = ("verified" if records["device"] is not None
                             and isinstance(records["apparent_bytes"], int)
                             and isinstance(records["allocated_bytes"], int) else "unknown")
        archives.append(records)
    logs = {}
    for name in ("running", "all"):
        rows = inner.get("docker_logs", {}).get(name, [])
        try:
            devices = {row.get("st_dev") for row in rows}
            apparent = sum(int(row["apparent_bytes"]) for row in rows)
            allocated = sum(int(row["allocated_bytes"]) for row in rows)
            if len(devices) != 1 or None in devices:
                raise ValueError("device_mixed_or_missing")
            logs[name] = {"status": "verified", "containers": len(rows),
                          "apparent_bytes": apparent, "allocated_bytes": allocated,
                          "st_dev": next(iter(devices))}
        except (KeyError, TypeError, ValueError):
            logs[name] = {"status": "unknown", "reason": "log_group_incomplete_or_mixed",
                          "containers": len(rows)}
    return {"source": str(path), "sha256": _sha(raw), "groups": groups,
            "archives": archives, "docker_logs": logs,
            "commands": commands,
            "docker_system_df_human_only": inner.get("docker_system_df_human_only"),
            "inclusion_notes": inner.get("inclusion_notes")}


def load_expected_manifest(path):
    raw = _raw(path)
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("expected_manifest_invalid")
    if not isinstance(data.get("release"), str) or not isinstance(data.get("active_sha256"), str):
        raise ValueError("expected_manifest_identity_missing")
    sources = data.get("sources")
    if not isinstance(sources, dict) or not sources:
        raise ValueError("expected_manifest_sources_missing")
    for role, item in sources.items():
        if (not isinstance(item, dict) or not isinstance(item.get("path"), str)
                or not isinstance(item.get("sha256"), str)):
            raise ValueError("expected_manifest_entry_invalid:" + role)
    return data, _sha(raw)


def _norm_path(path):
    return os.path.normcase(os.path.abspath(str(path)))


def verify_expected_sources(manifest, actual, *, release, active_sha):
    if manifest["release"] != release or manifest["active_sha256"] != active_sha:
        raise ValueError("expected_manifest_lifecycle_mismatch")
    expected = manifest["sources"]
    for role, item in expected.items():
        if role not in actual or actual[role] is None:
            raise ValueError("expected_source_missing:" + role)
        if _norm_path(item["path"]) != _norm_path(actual[role]["path"]):
            raise ValueError("expected_source_path_mismatch:" + role)
        if item["sha256"] != actual[role]["sha256"]:
            raise ValueError("expected_source_sha_mismatch:" + role)
    for role in actual:
        if role not in expected and actual[role] is not None:
            raise ValueError("unexpected_source_without_manifest:" + role)
    return {"mode": "expected_manifest_verified", "manifest_sha256": manifest.get("_manifest_sha256"),
            "release": manifest["release"], "active_sha256": manifest["active_sha256"],
            "roles": sorted(expected)}


def build_report(*, initial_path, later_path, current_path, probe_path,
                 sim_initial_path, sim_start_path, sim_current_path,
                 activation, active_release, active_sha, allocated_path=None,
                 expected_manifest_path=None):
    current = current_pg(current_path)
    database_name = current.get("database")
    if not database_name:
        raise ValueError("current_database_identity_missing")
    initial = initial_pg(initial_path, database_name)
    later = later_pg(later_path)
    probe = current_probe(probe_path)
    sim_reset = simulator_initial(sim_initial_path)
    sim_start = simulator_start(sim_start_path)
    sim_current = current_simulator(sim_current_path)
    allocated = allocated_groups(allocated_path) if allocated_path else None

    start = _time_field(initial.get("utc"), "pg_initial")
    follow = _time_field(later.get("utc"), "pg_later")
    now = _time_field(current.get("utc"), "pg_current")
    activation_time = _time_field(activation, "activation")
    if start < activation_time:
        raise ValueError("pg_initial_before_activation")
    if follow <= start or now <= follow:
        raise ValueError("pg_time_order_invalid")
    if now > start + datetime.timedelta(days=30):
        raise ValueError("pg_window_exceeded_30d")
    active = probe["identity"]["active"]
    if active.get("release") != active_release or probe["identity"].get("active_sha256") != active_sha:
        raise ValueError("current_active_identity_mismatch")
    known_databases = [item["database"] for item in (initial, later, current) if item.get("database")]
    if len(set(known_databases)) > 1:
        raise ValueError("pg_database_changed")
    database_identity_verified = (len(known_databases) == 3 and len(set(known_databases)) == 1)
    if initial["database"] and current["database"] and initial["database"] != current["database"]:
        raise ValueError("pg_database_changed")
    if sim_reset["generated_rows"] != 0:
        raise ValueError("simulator_initial_not_empty")

    interval_seconds = _seconds(start, follow)
    current_seconds = _seconds(start, now)
    pg_growth = later["database_bytes"] - initial["database_bytes"]
    if pg_growth < 0:
        raise ValueError("pg_growth_negative")
    daily = Decimal(pg_growth) * Decimal(86400) / interval_seconds
    pg_total_30d = Decimal(initial["database_bytes"]) + daily * Decimal(30)
    pg_next_30d = daily * Decimal(30)
    pg_to_initial_plus_30d = daily * (Decimal(30 * 86400) - current_seconds) / Decimal(86400)

    sim_reset_time = _time_field(sim_reset.get("utc"), "simulator_reset")
    sim_start_time = _time_field(sim_start.get("started_at"), "simulator_start")
    sim_now = _time_field(sim_current.get("utc"), "simulator_current")
    if sim_start_time < sim_reset_time or sim_now <= sim_start_time:
        raise ValueError("simulator_time_order_invalid")
    sim_seconds = _seconds(sim_start_time, sim_now)
    row_upper_bound = Decimal(sim_current["generated_rows_upper_bound"]) * Decimal(86400) / sim_seconds

    space = probe.get("space")
    data_path = space.get("data_path") if isinstance(space, dict) else None
    if not isinstance(data_path, dict):
        raise ValueError("current_space_missing")
    try:
        free_bytes = int(data_path["bytes_available"])
        total_bytes = int(data_path["bytes_total"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("current_space_unverified")
    if free_bytes < 0 or total_bytes <= 0 or free_bytes > total_bytes:
        raise ValueError("current_space_invalid")

    source_map = {
        "initial_pg": {"path": initial["source"], "sha256": initial["sha256"],
                       "kind": initial.get("kind"), "fields": initial["fields"]},
        "later_pg": {"path": later["source"], "sha256": later["sha256"],
                     "kind": later.get("kind"), "fields": later["fields"]},
        "current_pg": {"path": current["source"], "sha256": current["sha256"],
                       "kind": current.get("kind"), "fields": current["fields"]},
        "current_probe": {"path": probe["source"], "sha256": probe["sha256"],
                          "kind": probe.get("kind"), "fields": probe["fields"]},
        "simulator_initial": {"path": sim_reset["source"], "sha256": sim_reset["sha256"],
                              "kind": sim_reset.get("kind"), "fields": sim_reset["fields"]},
        "simulator_start": {"path": sim_start["source"], "sha256": sim_start["sha256"],
                            "kind": sim_start.get("kind"), "fields": sim_start["fields"]},
        "simulator_current": {"path": sim_current["source"], "sha256": sim_current["sha256"],
                              "kind": sim_current.get("kind"), "fields": sim_current["fields"]},
        "allocated": ({"path": allocated["source"], "sha256": allocated["sha256"],
                       "kind": "derived_summary"} if allocated else None),
    }
    if expected_manifest_path:
        manifest, manifest_sha = load_expected_manifest(expected_manifest_path)
        manifest["_manifest_sha256"] = manifest_sha
        provenance = verify_expected_sources(manifest, source_map, release=active_release,
                                             active_sha=active_sha)
    else:
        provenance = {"mode": "provenance_only_unverified",
                      "reason": "no_expected_source_manifest",
                      "claim": "recorded SHA only; not an independent verification"}

    result = {
        "schema_version": 1,
        "status": "budget_pending_incomplete",
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "sources": source_map,
        "source_provenance": provenance,
        "lifecycle": {"activation": activation, "release": active_release,
                      "active_sha256": active_sha, "database": current["database"],
                      "database_identity": {
                          "initial": initial.get("database"), "later": later.get("database"),
                          "current": current.get("database"), "verified": database_identity_verified,
                          "reason": ("all_three_sources_record_same_database" if database_identity_verified
                                     else "later_or_current_source_missing_database_name")},
                      "pg_scope": "pg_database_size includes relation indexes and TOAST; WAL is separate"},
        "pg": {
            "initial": initial, "later": later, "current": current,
            "interval_seconds": str(interval_seconds),
            "observed_growth_bytes": pg_growth,
            "observed_rate_bytes_per_day": str(daily),
            "linear_total_at_initial_plus_30d_bytes": int(pg_total_30d.to_integral_value()),
            "additional_next_30d_from_current_bytes": int(pg_next_30d.to_integral_value()),
            "additional_to_initial_plus_30d_bytes": int(pg_to_initial_plus_30d.to_integral_value()),
            "wal_current_bytes": current["wal_bytes"], "wal_growth_bound_bytes": None,
            "note": "sub-day linear trend only; not a validated 30-day rate or retention equilibrium",
        },
        "generated": {
            "initial_rows": sim_reset["generated_rows"],
            "initial_file_bytes": None,
            "initial_file_bytes_status": "unknown_no_real_initial_file_size_evidence",
            "current_file_bytes": sim_current["generated_bytes"],
            "future_byte_baseline": {"utc": sim_current["utc"], "bytes": sim_current["generated_bytes"],
                                     "source": sim_current["source"],
                                     "note": "future bounded-difference baseline; not a historical initial size"},
            "current_rows_upper_bound": sim_current["generated_rows_upper_bound"],
            "row_count_semantics": "MAX(rowid) upper bound, not COUNT and not a validated daily rate",
            "row_upper_bound_throughput_per_day": str(row_upper_bound),
            "byte_trend": None,
            "note": "row upper-bound indicator only; file byte growth unknown because initial file size is not recorded",
        },
        "current_space": space,
        "apparent_allocated": allocated,
        "budget": {
            "status": "budget_pending_incomplete",
            "margin_bytes": 25 * 1024 ** 3,
            "current_free_bytes": free_bytes,
            "current_used_bytes": total_bytes - free_bytes,
            "known_growth_bytes": None,
            "projected_free_bytes": None,
            "projected_shortfall_bytes": None,
            "reason": "generated file-size baseline, WAL/backup upper bounds, TD/log/container-log growth and full-day sample are unknown",
        },
    }
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--initial", required=True)
    parser.add_argument("--later", required=True)
    parser.add_argument("--current", required=True)
    parser.add_argument("--probe", required=True)
    parser.add_argument("--sim-initial", required=True)
    parser.add_argument("--sim-start", required=True)
    parser.add_argument("--sim-current", required=True)
    parser.add_argument("--allocated")
    parser.add_argument("--expected-source-manifest")
    parser.add_argument("--activation", required=True)
    parser.add_argument("--release", required=True)
    parser.add_argument("--active-sha", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    result = build_report(
        initial_path=args.initial, later_path=args.later, current_path=args.current,
        probe_path=args.probe, sim_initial_path=args.sim_initial,
        sim_start_path=args.sim_start, sim_current_path=args.sim_current,
        activation=args.activation, active_release=args.release,
        active_sha=args.active_sha, allocated_path=args.allocated,
        expected_manifest_path=args.expected_source_manifest)
    Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                                 encoding="utf-8")
    print(json.dumps({"status": result["status"], "output": args.output,
                       "source_provenance": result["source_provenance"]["mode"],
                       "pg_interval_seconds": result["pg"]["interval_seconds"],
                       "generated_byte_trend": result["generated"]["byte_trend"],
                       "known_growth_bytes": result["budget"]["known_growth_bytes"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
