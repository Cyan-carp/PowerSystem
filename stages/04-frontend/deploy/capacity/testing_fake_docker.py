#!/usr/bin/env python3
"""Deterministic fake docker used only by isolated capacity tests."""

import json
import os
import sys


def main() -> int:
    root = os.environ["CAPACITY_FAKE_ROOT"].replace("\\", "/")
    args = sys.argv[1:]
    context = None
    if args[:1] == ["--context"]:
        context = args[1] if len(args) > 1 else None
        args = args[2:]
    allowed = os.environ.get("CAPACITY_FAKE_CONTEXTS")
    if context and allowed is not None and context not in allowed.split(","):
        sys.stderr.write("fake docker: context not found: " + context + "\n")
        return 2
    broken = {item for item in os.environ.get("CAPACITY_FAKE_BREAK", "").split(",") if item}
    if args[:1] and args[0] in broken:
        sys.stderr.write("fake docker: simulated failure: " + args[0] + "\n")
        return 3
    joined = " ".join(sys.argv[1:])
    if args[:2] == ["info", "--format"]:
        print(json.dumps({"ID": "FAKE-DAEMON-1", "DockerRootDir": root + "/var/lib/docker",
                          "ServerVersion": "26.0.0"}))
        return 0
    if args[:2] == ["context", "inspect"]:
        name = args[2] if len(args) > 2 and not args[2].startswith("--") else ""
        if allowed is not None and name not in allowed.split(","):
            sys.stderr.write("fake docker: context not found: " + name + "\n")
            return 2
        print(json.dumps({"Name": name, "Endpoints": {"docker": {"Host": "unix:///run/powersystem-capacity/buildkitd.sock"}}}))
        return 0
    if args[:2] == ["buildx", "inspect"]:
        print(json.dumps({"Driver": "remote", "Nodes": [{"Endpoint": "unix:///run/powersystem-capacity/buildkitd.sock"}]}))
        return 0
    if args[:3] == ["buildx", "prune", "--help"]:
        print("--builder string --filter string --force --keep-storage bytes")
        return 0
    if args[:2] == ["buildx", "du"]:
        print(json.dumps({"ID": "sha256:coldcache", "Size": "1GB",
                          "LastUsedAt": "2025-01-01T00:00:00Z", "Mutable": False, "Reclaimable": True}))
        print(json.dumps({"ID": "sha256:newcache", "Size": "128MB",
                          "LastUsedAt": "2026-12-01T00:00:00Z", "Mutable": False, "Reclaimable": True}))
        return 0
    if args[:3] == ["buildx", "prune", "--builder"]:
        print("builder-scoped prune simulated")
        return 0
    if args[:2] == ["compose", "ls"]:
        print(json.dumps([{"Name": "powersystem-stage4", "Status": "running(14)",
                           "ConfigFiles": root + "/stages/04-frontend/deploy/compose.yaml"}]))
        return 0
    if args[:2] == ["ps", "-aq"]:
        print("abc123")
        return 0
    if args[:2] == ["inspect", "--format"]:
        mounts = [
            {"Type": "bind", "Source": root + "/var/log/powersystem", "Destination": "/var/log/powersystem"},
            {"Type": "bind", "Source": root + "/var/backups/powersystem", "Destination": "/backup"},
        ]
        labels = {"com.docker.compose.project": "powersystem-stage4", "com.docker.compose.service": "api"}
        log_config = {"Type": "json-file", "Config": {"max-size": "20m", "max-file": "5"}}
        print("|".join(["abc123", "sha256:liveimage", "powersystem/api:latest", "true",
                        json.dumps(mounts), json.dumps(labels), root + "/var/lib/docker/containers/abc/abc-json.log",
                        json.dumps(log_config)]))
        return 0
    if args[:2] == ["volume", "ls"]:
        print("powersystem-stage4_simulator-state")
        return 0
    if args[:2] == ["volume", "inspect"]:
        mountpoint = root + "/var/lib/docker/volumes/powersystem-stage4_simulator-state/_data"
        labels = {"com.docker.compose.project": "powersystem-stage4"}
        print("|".join(["powersystem-stage4_simulator-state", "local", mountpoint, json.dumps(labels)]))
        return 0
    sys.stderr.write("unsupported fake docker command: " + joined + "\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
