import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest

from watchdog.events import DirCreatedEvent, FileCreatedEvent, FileModifiedEvent, FileMovedEvent

from file_monitor.cli import main as cli_main
from file_monitor.config import load_service_config
from file_monitor.events import FileEvent
from file_monitor.plugin import Plugin, PluginRegistry
from file_monitor.service import FileMonitorService, PathDispatcher, matches_watch


class RecorderPlugin(Plugin):
    name = "recorder"

    def __init__(self, config):
        super().__init__(config)
        self.events: list[FileEvent] = []
        self.closed = False
        self.received = threading.Event()

    def handle(self, event: FileEvent) -> None:
        self.events.append(event)
        self.received.set()

    def close(self) -> None:
        self.closed = True


class FailingPlugin(Plugin):
    name = "failing"

    def handle(self, event: FileEvent) -> None:
        raise RuntimeError("boom")


class ServiceAndConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.dir_a = self.root / "dir_a"
        self.dir_b = self.root / "dir_b"
        self.dir_a.mkdir()
        self.dir_b.mkdir()

    def _registry(self) -> PluginRegistry:
        registry = PluginRegistry()
        registry.register(RecorderPlugin)
        registry.register(FailingPlugin)
        return registry

    def test_config_loads_dropins_and_expands_env_vars(self):
        conf_d = self.root / "conf.d"
        conf_d.mkdir()
        (conf_d / "extra.json").write_text(
            json.dumps(
                {
                    "name": "dropin-watch",
                    "path": str(self.dir_b),
                    "events": ["closed"],
                    "patterns": ["*.pdf"],
                    "plugin": "recorder",
                    "config": {"token": "${TEST_SECRET}"},
                }
            ),
            encoding="utf-8",
        )
        config_path = self.root / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "include_dirs": [str(conf_d)],
                    "workers": 1,
                    "watches": [
                        {
                            "name": "main-watch",
                            "path": str(self.dir_a),
                            "plugin": "recorder",
                            "config": {},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        cfg = load_service_config(
            config_path,
            registry=self._registry(),
            environ={"TEST_SECRET": "s3cr3t"},
        )
        self.assertEqual([w.name for w in cfg.watches], ["main-watch", "dropin-watch"])
        self.assertEqual(cfg.watches[1].plugin.config["token"], "s3cr3t")

    def test_missing_env_var_raises_validation_error(self):
        config_path = self.root / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "watches": [
                        {
                            "name": "w",
                            "path": str(self.dir_a),
                            "plugin": "recorder",
                            "config": {"token": "${UNSET_VAR_XYZ}"},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            load_service_config(config_path, registry=self._registry(), environ={})

    def test_event_and_pattern_filtering(self):
        config_path = self.root / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "watches": [
                        {
                            "name": "mp4-only",
                            "path": str(self.dir_a),
                            "recursive": False,
                            "events": ["created", "moved"],
                            "patterns": ["*.mp4"],
                            "ignore_patterns": ["ignore_*.mp4"],
                            "plugin": "recorder",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        cfg = load_service_config(config_path, registry=self._registry())
        watch = cfg.watches[0]

        self.assertTrue(matches_watch(watch, "created", self.dir_a / "clip.mp4", False))
        self.assertFalse(matches_watch(watch, "modified", self.dir_a / "clip.mp4", False))
        self.assertFalse(matches_watch(watch, "created", self.dir_a / "clip.txt", False))
        self.assertFalse(matches_watch(watch, "created", self.dir_a / "ignore_1.mp4", False))
        self.assertFalse(matches_watch(watch, "created", self.dir_a / "nested/clip.mp4", False))
        self.assertFalse(matches_watch(watch, "created", self.dir_a / "clip.mp4", True))

    def test_fault_isolation_and_multi_plugin_same_path(self):
        config_path = self.root / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "workers": 2,
                    "watches": [
                        {"name": "bad", "path": str(self.dir_a), "events": ["created"], "plugin": "failing"},
                        {"name": "good", "path": str(self.dir_a), "events": ["created"], "plugin": "recorder"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        cfg = load_service_config(config_path, registry=self._registry())
        service = FileMonitorService(cfg)
        service.start()
        try:
            dispatcher = PathDispatcher(list(cfg.watches), service._enqueue)
            with self.assertLogs("file_monitor.service", level="ERROR"):
                dispatcher.on_created(FileCreatedEvent(str(self.dir_a / "hello.txt")))
                service.wait_until_idle()
            recorder = cfg.watches[1].plugin
            self.assertEqual(len(recorder.events), 1)
            self.assertEqual(recorder.events[0].path, self.dir_a / "hello.txt")
        finally:
            service.stop()
        self.assertTrue(cfg.watches[1].plugin.closed)

    def test_live_service_dispatches_to_rolling_retention_on_multiple_paths(self):
        cam_old = self.dir_a / "cam1/old.mp4"
        cam_old.parent.mkdir(parents=True)
        cam_old.write_bytes(b"x" * 120)
        os.utime(cam_old, (time.time() - 1000, time.time() - 1000))

        bak_old = self.dir_b / "old.tar"
        bak_old.write_bytes(b"y" * 120)
        os.utime(bak_old, (time.time() - 1000, time.time() - 1000))

        config_path = self.root / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "watches": [
                        {
                            "name": "cameras",
                            "path": str(self.dir_a),
                            "events": ["created", "moved"],
                            "plugin": "rolling_retention",
                            "config": {
                                "min_age_seconds": 300,
                                "rules": [{"folder": "*", "max_size": 100, "target_size": 60}],
                            },
                        },
                        {
                            "name": "backups",
                            "path": str(self.dir_b),
                            "events": ["created", "moved"],
                            "plugin": "rolling_retention",
                            "config": {
                                "min_age_seconds": 300,
                                "max_size": 100,
                                "target_size": 60,
                            },
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        service = FileMonitorService(config_path=config_path)
        service.start()
        try:
            (self.dir_a / "cam1/new.mp4").write_bytes(b"a")
            (self.dir_b / "new.tar").write_bytes(b"b")
            deadline = time.time() + 5.0
            while time.time() < deadline and (cam_old.exists() or bak_old.exists()):
                time.sleep(0.05)
            service.wait_until_idle()
            self.assertFalse(cam_old.exists())
            self.assertFalse(bak_old.exists())
        finally:
            service.stop()

    def test_reload_applies_valid_config_and_preserves_old_on_error(self):
        plugin_dir = self.root / "plugins"
        plugin_dir.mkdir()
        (plugin_dir / "echo_plugin.py").write_text(
            "from file_monitor.plugin import Plugin\n"
            "class EchoPlugin(Plugin):\n"
            "    name = 'echo'\n"
            "    def handle(self, event):\n"
            "        pass\n",
            encoding="utf-8",
        )
        config_path = self.root / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "plugin_dirs": [str(plugin_dir)],
                    "watches": [{"name": "first", "path": str(self.dir_a), "plugin": "echo"}],
                }
            ),
            encoding="utf-8",
        )
        service = FileMonitorService(config_path=config_path)
        service.start()
        try:
            self.assertEqual([w.name for w in service.config.watches], ["first"])

            # Invalid config should abort reload without crashing or dropping "first".
            config_path.write_text("{invalid json", encoding="utf-8")
            with self.assertLogs("file_monitor.service", level="ERROR"):
                self.assertFalse(service.reload())
            self.assertEqual([w.name for w in service.config.watches], ["first"])

            # Valid updated config should swap in cleanly.
            config_path.write_text(
                json.dumps(
                    {
                        "plugin_dirs": [str(plugin_dir)],
                        "watches": [
                            {"name": "first", "path": str(self.dir_a), "plugin": "echo"},
                            {"name": "second", "path": str(self.dir_b), "plugin": "echo"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self.assertTrue(service.reload())
            self.assertEqual([w.name for w in service.config.watches], ["first", "second"])
        finally:
            service.stop()

    def test_cli_validate_only(self):
        config_path = self.root / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "watches": [
                        {
                            "name": "cam",
                            "path": str(self.dir_a),
                            "plugin": "rolling_retention",
                            "config": {"max_size": "1 GiB", "target_size": "512 MiB"},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(cli_main(["--config", str(config_path), "--validate-only"]), 0)


if __name__ == "__main__":
    unittest.main()
