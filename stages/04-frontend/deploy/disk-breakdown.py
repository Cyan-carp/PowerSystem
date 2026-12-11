#!/usr/bin/env python3
"""Read-only, bounded disk breakdown for the demo console.

Run on the host from a separate timer. Never run a filesystem walk in an API
request. A failed or interrupted scan leaves the last snapshot to expire.
"""

import argparse
import datetime as dt
import json
import os
import pathlib
import shutil
import subprocess
import tempfile

ROOT = pathlib.Path("/srv/powersystem-data")
OUTPUT = pathlib.Path("/var/lib/powersystem-capacity/dashboard/disk-breakdown.json")
BUDGETS = pathlib.Path(__file__).with_name("disk-breakdown-budgets.json")

LABELS = {
    "postgres": "PostgreSQL 数据",
    "tdengine": "TDengine 数据",
    "simulator": "模拟器状态",
    "restore_volumes": "恢复演练卷",
    "emqx_data": "EMQX 数据",
    "tdengine_logs": "TDengine 日志",
    "rag_qdrant": "RAG 向量库",
    "other_volumes": "其他容器卷",
    "container_logs": "容器日志及元数据",
    "images_cache": "镜像、写入层及构建缓存",
    "other_docker": "其他 Docker 数据",
    "backups": "本机备份",
    "project": "项目文件与运行产物",
    "containerd": "containerd 数据",
    "incoming": "上传与迁移文件",
    "other_files": "其他业务盘文件",
}


def children(path):
    if not path.is_dir() or path.is_symlink():
        raise ValueError(f"missing or unsafe directory: {path}")
    result = subprocess.run(
        ["du", "-x", "-B1", "-d1", "-0", "--", str(path)],
        capture_output=True, timeout=120, check=True,
    )
    sizes = {}
    for item in result.stdout.split(b"\0"):
        if not item:
            continue
        size, name = item.split(b"\t", 1)
        sizes[os.fsdecode(name)] = int(size)
    if str(path) not in sizes:
        raise ValueError(f"incomplete disk scan: {path}")
    return sizes


def direct(mapping, path):
    return mapping.get(str(path), 0)


def remainder(total, *parts):
    value = total - sum(parts)
    if value < 0:
        raise ValueError("disk categories overlap or changed during scan")
    return value


def collect(root, budgets):
    if root.is_symlink() or not os.path.ismount(root):
        raise ValueError(f"data disk is not mounted: {root}")
    top = children(root)
    docker_root = root / "docker"
    docker = children(docker_root)
    volumes_root = docker_root / "volumes"
    volumes = children(volumes_root)
    volume_sizes = {
        "postgres": direct(volumes, volumes_root / "powersystem-stage4_postgres-data"),
        "tdengine": direct(volumes, volumes_root / "powersystem-stage4_tdengine-data"),
        "simulator": direct(volumes, volumes_root / "powersystem-stage4_simulator-state"),
        "restore_volumes": sum(size for name, size in volumes.items()
                               if pathlib.Path(name).parent == volumes_root
                               and pathlib.Path(name).name.startswith("powersystem-restore-")),
        "emqx_data": direct(volumes, volumes_root / "powersystem-stage4_emqx-data"),
        "tdengine_logs": direct(volumes, volumes_root / "powersystem-stage4_tdengine-log"),
        "rag_qdrant": direct(volumes, volumes_root / "powersystem-stage4_rag-qdrant"),
    }
    volume_sizes["other_volumes"] = remainder(volumes[str(volumes_root)], *volume_sizes.values())
    docker_sizes = {
        "container_logs": direct(docker, docker_root / "containers"),
        "images_cache": sum(direct(docker, docker_root / name) for name in ("overlay2", "image", "buildkit")),
    }
    docker_sizes["other_docker"] = remainder(
        docker[str(docker_root)], volumes[str(volumes_root)], *docker_sizes.values()
    )
    root_sizes = {
        "backups": direct(top, root / "backups"),
        "project": direct(top, root / "project"),
        "containerd": direct(top, root / "containerd"),
        "incoming": direct(top, root / "incoming") + direct(top, root / "migration-web"),
    }
    root_sizes["other_files"] = remainder(
        top[str(root)], direct(top, docker_root), *root_sizes.values()
    )
    actual = {**volume_sizes, **docker_sizes, **root_sizes}
    # The three walks are sequential. A live database can grow between them,
    # so use the measured category sum rather than forcing it to the first walk.
    scanned = sum(actual.values())
    usage = shutil.disk_usage(root)
    used = usage.total - usage.free
    if scanned > used:
        raise ValueError("directory scan exceeds filesystem used bytes")
    return {
        "schema_version": 1,
        "mountpoint": str(root),
        "observed_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "scanned_bytes": scanned,
        "unattributed_bytes": used - scanned,
        "categories": [
            {"id": key, "label": label, "actual_bytes": actual[key], "budget_bytes": budgets[key]}
            for key, label in LABELS.items()
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=pathlib.Path, default=ROOT)
    parser.add_argument("--output", type=pathlib.Path, default=OUTPUT)
    parser.add_argument("--budgets", type=pathlib.Path, default=BUDGETS)
    args = parser.parse_args()
    budgets = json.loads(args.budgets.read_text(encoding="utf-8"))
    if set(budgets) != set(LABELS) or any(
        value is not None and (type(value) is not int or value <= 0) for value in budgets.values()
    ):
        raise ValueError("budgets must contain each category as positive bytes or null")
    snapshot = collect(args.root, budgets)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=args.output.parent, delete=False) as tmp:
        json.dump(snapshot, tmp, ensure_ascii=False, separators=(",", ":"))
        tmp.write("\n")
        temp_name = tmp.name
    try:
        os.chmod(temp_name, 0o644)
        os.replace(temp_name, args.output)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


if __name__ == "__main__":
    main()
