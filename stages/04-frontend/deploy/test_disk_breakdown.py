"""Accounting checks for the host disk snapshot used by the demo console."""

import importlib.util
import pathlib
import unittest
from collections import namedtuple
from unittest import mock

SCRIPT = pathlib.Path(__file__).with_name("disk-breakdown.py")
SPEC = importlib.util.spec_from_file_location("disk_breakdown", SCRIPT)
disk_breakdown = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(disk_breakdown)


class DiskBreakdownTest(unittest.TestCase):
    def test_accounts_for_nested_docker_and_filesystem_remainder(self):
        root = pathlib.Path("/srv/powersystem-data")
        docker = root / "docker"
        volumes = docker / "volumes"
        sizes = {
            root: {str(root): 1000, str(docker): 600, str(root / "backups"): 100,
                   str(root / "project"): 100, str(root / "containerd"): 50,
                   str(root / "incoming"): 20, str(root / "migration-web"): 10},
            docker: {str(docker): 600, str(volumes): 300,
                     str(docker / "containers"): 100, str(docker / "overlay2"): 100,
                     str(docker / "image"): 50, str(docker / "buildkit"): 20},
            volumes: {str(volumes): 300,
                      str(volumes / "powersystem-stage4_postgres-data"): 100,
                      str(volumes / "powersystem-stage4_tdengine-data"): 60,
                      str(volumes / "powersystem-stage4_simulator-state"): 40,
                      str(volumes / "powersystem-restore-123_postgres-restore-data"): 30},
        }
        usage = namedtuple("Usage", "total used free")(2000, 1200, 800)
        with mock.patch.object(disk_breakdown.os.path, "ismount", return_value=True), \
             mock.patch.object(disk_breakdown, "children", side_effect=lambda path: sizes[path]), \
             mock.patch.object(disk_breakdown.shutil, "disk_usage", return_value=usage):
            snapshot = disk_breakdown.collect(root, {key: None for key in disk_breakdown.LABELS})
        actual = {item["id"]: item["actual_bytes"] for item in snapshot["categories"]}
        self.assertEqual(sum(actual.values()), 1000)
        self.assertEqual(actual["restore_volumes"], 30)
        self.assertEqual(actual["other_volumes"], 70)
        self.assertEqual(actual["other_docker"], 30)
        self.assertEqual(actual["other_files"], 120)
        self.assertEqual(snapshot["unattributed_bytes"], 200)

    def test_live_growth_between_walks_is_not_double_counted(self):
        root = pathlib.Path("/srv/powersystem-data")
        docker = root / "docker"
        volumes = docker / "volumes"
        sizes = {
            root: {str(root): 1000, str(docker): 600},
            docker: {str(docker): 610, str(volumes): 300},
            volumes: {str(volumes): 300},
        }
        usage = namedtuple("Usage", "total used free")(2000, 1200, 800)
        with mock.patch.object(disk_breakdown.os.path, "ismount", return_value=True), \
             mock.patch.object(disk_breakdown, "children", side_effect=lambda path: sizes[path]), \
             mock.patch.object(disk_breakdown.shutil, "disk_usage", return_value=usage):
            snapshot = disk_breakdown.collect(root, {key: None for key in disk_breakdown.LABELS})
        actual = {item["id"]: item["actual_bytes"] for item in snapshot["categories"]}
        self.assertEqual(actual["other_files"], 400)
        self.assertEqual(actual["other_docker"], 310)
        self.assertEqual(snapshot["scanned_bytes"], 1010)
        self.assertEqual(snapshot["unattributed_bytes"], 190)


if __name__ == "__main__":
    unittest.main()
