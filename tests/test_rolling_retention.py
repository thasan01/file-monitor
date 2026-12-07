import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from file_monitor.events import FileEvent
from file_monitor.plugins.rolling_retention import RollingRetentionPlugin


def trigger_child_additions(root: Path, plugin: RollingRetentionPlugin, dry_run: bool = False) -> None:
    for child in root.iterdir():
        if child.is_dir():
            plugin.handle(
                FileEvent(
                    event_type="created",
                    path=child / "added.mp4",
                    watch_name="test-watch",
                    watch_root=root,
                    dry_run=dry_run,
                )
            )


class RollingRetentionPluginTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.raw_config = {
            "min_age_seconds": 300,
            "rules": [{"folder": "*", "max_size": 100, "target_size": 60}],
        }

    def make_plugin(self, raw_config=None) -> RollingRetentionPlugin:
        cfg = self.raw_config if raw_config is None else raw_config
        return RollingRetentionPlugin(RollingRetentionPlugin.validate_config(cfg))

    def make_file(self, name: str, size: int = 40, age: int = 1000, root: Path | None = None) -> Path:
        base = self.root if root is None else root
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        timestamp = time.time() - age
        os.utime(path, (timestamp, timestamp))
        return path

    def test_oldest_first_preserves_root_files_and_directories(self):
        script = self.make_file("check_size.sh", 200)
        oldest = self.make_file("camera/day/old.mp4", age=3000)
        middle = self.make_file("camera/day/middle.mp4", age=2000)
        newest = self.make_file("camera/day/new.mp4")
        trigger_child_additions(self.root, self.make_plugin())
        self.assertFalse(oldest.exists())
        self.assertFalse(middle.exists())
        self.assertTrue(newest.exists())
        self.assertTrue(script.exists())
        self.assertTrue(oldest.parent.is_dir())

    def test_dry_run_does_not_delete(self):
        paths = [self.make_file(f"camera/{n}.mp4") for n in range(3)]
        trigger_child_additions(self.root, self.make_plugin(), dry_run=True)
        self.assertTrue(all(path.exists() for path in paths))

    def test_empty_directories_removed_recursively_but_child_folder_preserved(self):
        recording = self.make_file("camera/year/day/hour/video.mp4", 120)
        empty = self.root / "camera/previous/day"
        empty.mkdir(parents=True)
        trigger_child_additions(self.root, self.make_plugin())
        self.assertFalse(recording.exists())
        self.assertEqual(list((self.root / "camera").iterdir()), [])
        self.assertTrue(self.root.is_dir())

    def test_existing_empty_directories_removed_below_size_limit(self):
        empty = self.root / "camera/year/day/hour"
        empty.mkdir(parents=True)
        recording = self.make_file("camera/keep/video.mp4", 40)
        trigger_child_additions(self.root, self.make_plugin())
        self.assertFalse((self.root / "camera/year").exists())
        self.assertTrue(recording.exists())

    def test_dry_run_projects_empty_parents_without_removing_them(self):
        recording = self.make_file("camera/year/day/hour/video.mp4", 120)
        with self.assertLogs("file_monitor.plugins.rolling_retention", level="DEBUG") as logs:
            trigger_child_additions(self.root, self.make_plugin(), dry_run=True)
        for relative in ("year/day/hour", "year/day", "year"):
            self.assertIn(
                f"Would remove empty directory {self.root / 'camera' / relative}",
                "\n".join(logs.output),
            )
        self.assertTrue(recording.exists())

    def test_directory_receiving_new_file_before_rmdir_is_kept(self):
        empty = self.root / "camera/year/day"
        empty.mkdir(parents=True)
        original_rmdir = Path.rmdir

        def concurrent_write(path):
            if path == empty:
                (path / "new.mp4").write_bytes(b"new recording")
            original_rmdir(path)

        with patch.object(Path, "rmdir", concurrent_write):
            trigger_child_additions(self.root, self.make_plugin())
        self.assertTrue((empty / "new.mp4").exists())

    def test_recent_files_are_kept_even_over_limit(self):
        old = self.make_file("camera/old.mp4", 50)
        active = self.make_file("camera/active.mp4", 120, age=0)
        trigger_child_additions(self.root, self.make_plugin())
        self.assertFalse(old.exists())
        self.assertTrue(active.exists())

    def test_rules_are_per_folder_and_first_match_wins(self):
        cfg = {
            "min_age_seconds": 300,
            "rules": [
                {"folder": "special*", "max_size": 200, "target_size": 150},
                {"folder": "*", "max_size": 100, "target_size": 60},
            ],
        }
        special = self.make_file("special-camera/video", 120)
        first = self.make_file("new-camera/video", 120)
        second = self.make_file("another-camera/video", 120)
        trigger_child_additions(self.root, self.make_plugin(cfg))
        self.assertTrue(special.exists())
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())

    def test_symlink_targets_are_not_touched(self):
        with tempfile.TemporaryDirectory() as outside:
            target = Path(outside) / "video"
            target.write_bytes(b"x" * 200)
            (self.root / "linked-camera").symlink_to(outside, target_is_directory=True)
            camera = self.root / "camera"
            camera.mkdir()
            (camera / "linked-day").symlink_to(outside, target_is_directory=True)
            (camera / "linked-video").symlink_to(target)
            trigger_child_additions(self.root, self.make_plugin())
            self.assertTrue(target.exists())
            self.assertTrue((camera / "linked-video").is_symlink())

    def test_under_limit_and_unmatched_folders_are_untouched(self):
        cfg = {
            "min_age_seconds": 300,
            "rules": [{"folder": "camera*", "max_size": 100, "target_size": 60}],
        }
        small = self.make_file("camera/small", 100)
        unmatched = self.make_file("other/large", 200)
        trigger_child_additions(self.root, self.make_plugin(cfg))
        self.assertTrue(small.exists())
        self.assertTrue(unmatched.exists())

    def test_top_level_files_and_directories_do_not_trigger_child_rule_cleanup(self):
        recording = self.make_file("camera/old.mp4", 120)
        plugin = self.make_plugin()
        plugin.handle(FileEvent("created", self.root / "check_size.sh", "w", self.root))
        plugin.handle(FileEvent("created", recording.parent, "w", self.root, is_directory=True))
        self.assertTrue(recording.exists())

    def test_same_plugin_instance_works_across_multiple_independent_paths(self):
        path_a = self.root / "cameras"
        path_b = self.root / "backups"
        cam_old = self.make_file("front/old.mp4", 120, root=path_a)
        bak_old = self.make_file("db/old.sql", 120, root=path_b)
        plugin = self.make_plugin()

        plugin.handle(FileEvent("created", path_a / "front/new.mp4", "cam-watch", path_a))
        self.assertFalse(cam_old.exists())
        self.assertTrue(bak_old.exists())

        plugin.handle(FileEvent("created", path_b / "db/new.sql", "bak-watch", path_b))
        self.assertFalse(bak_old.exists())

    def test_root_cap_mode_cleans_watch_root_directly(self):
        plugin = self.make_plugin({"min_age_seconds": 300, "max_size": 100, "target_size": 60})
        oldest = self.make_file("old.log", 60, age=3000)
        newest = self.make_file("sub/new.log", 60, age=1000)
        plugin.handle(FileEvent("created", self.root / "trigger.log", "flat-watch", self.root))
        self.assertFalse(oldest.exists())
        self.assertTrue(newest.exists())
        self.assertTrue(self.root.is_dir())

    def test_config_validation(self):
        valid = RollingRetentionPlugin.validate_config(
            {"rules": [{"folder": "*", "max_size": "10 GiB", "target_size": "8 GiB"}]}
        )
        self.assertEqual(valid["rules"][0]["max_size"], 10 * 1024**3)
        for bad_config in (
            {"rules": [{"folder": "../*", "max_size": 100, "target_size": 50}]},
            {"rules": [{"folder": "*", "max_size": 100, "target_size": 100}]},
            {"rules": [{"folder": "*", "max_size": "nonsense", "target_size": 50}]},
            {"rules": [{"folder": "*", "max_size": 100, "target_size": 50}], "max_size": 100, "target_size": 50},
            {"max_size": 100, "target_size": 120},
            {},
        ):
            with self.assertRaises(ValueError):
                RollingRetentionPlugin.validate_config(bad_config)


if __name__ == "__main__":
    unittest.main()
