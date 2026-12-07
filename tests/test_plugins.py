from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

from file_monitor.events import FileEvent
from file_monitor.plugin import PluginRegistry, default_registry
from file_monitor.plugins.python_script import PythonScriptPlugin
from file_monitor.plugins.webhook import WebhookPlugin


class WebhookPluginTests(unittest.TestCase):
    def setUp(self):
        self.received: list[dict] = []
        self.status_sequence: list[int] = [200]
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8")
                outer.received.append(
                    {
                        "path": self.path,
                        "headers": dict(self.headers.items()),
                        "body": json.loads(body),
                    }
                )
                status = outer.status_sequence.pop(0) if outer.status_sequence else 200
                self.send_response(status)
                self.end_headers()

            def log_message(self, format, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()

    def test_sends_event_payload_and_headers(self):
        cfg = WebhookPlugin.validate_config(
            {
                "url": f"http://127.0.0.1:{self.port}/hook",
                "headers": {"X-Token": "secret123"},
                "extra_payload": {"source": "unit-test"},
            }
        )
        plugin = WebhookPlugin(cfg)
        event = FileEvent(
            event_type="closed",
            path=Path("/tmp/watch/clip.mp4"),
            watch_name="cam-hook",
            watch_root=Path("/tmp/watch"),
        )
        plugin.handle(event)
        self.assertEqual(len(self.received), 1)
        req = self.received[0]
        self.assertEqual(req["path"], "/hook")
        self.assertEqual(req["headers"].get("X-Token"), "secret123")
        self.assertEqual(req["body"]["source"], "unit-test")
        self.assertEqual(req["body"]["event_type"], "closed")
        self.assertEqual(req["body"]["relative_path"], "clip.mp4")

    def test_retries_on_503_then_succeeds(self):
        self.status_sequence = [503, 200]
        cfg = WebhookPlugin.validate_config(
            {
                "url": f"http://127.0.0.1:{self.port}/retry",
                "retries": 2,
                "retry_backoff_seconds": 0,
            }
        )
        WebhookPlugin(cfg).handle(
            FileEvent("created", Path("/tmp/a/file.txt"), "w", Path("/tmp/a"))
        )
        self.assertEqual(len(self.received), 2)

    def test_dry_run_skips_http_request(self):
        cfg = WebhookPlugin.validate_config({"url": f"http://127.0.0.1:{self.port}/dry"})
        WebhookPlugin(cfg).handle(
            FileEvent("created", Path("/tmp/a/file.txt"), "w", Path("/tmp/a"), dry_run=True)
        )
        self.assertEqual(self.received, [])

    def test_config_validation(self):
        for bad in (
            {"url": "ftp://example.com/hook"},
            {"url": "https://example.com/hook", "method": "GET"},
            {"url": "https://example.com/hook", "timeout_seconds": 0},
            {"url": "https://example.com/hook", "retries": -1},
        ):
            with self.assertRaises(ValueError):
                WebhookPlugin.validate_config(bad)


class PythonScriptPluginTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_executes_script_with_stdin_env_and_args(self):
        output_file = self.root / "out.json"
        script_file = self.root / "handler.py"
        script_file.write_text(
            "import json, os, sys\n"
            "payload = json.load(sys.stdin)\n"
            "result = {\n"
            "  'payload': payload,\n"
            "  'args': sys.argv[1:],\n"
            "  'env_event': os.environ.get('FILE_MONITOR_EVENT'),\n"
            "  'custom_env': os.environ.get('CUSTOM_FLAG'),\n"
            "}\n"
            f"open({str(output_file)!r}, 'w').write(json.dumps(result))\n",
            encoding="utf-8",
        )
        cfg = PythonScriptPlugin.validate_config(
            {
                "script": str(script_file),
                "python": sys.executable,
                "args": ["--file", "{relative_path}"],
                "env": {"CUSTOM_FLAG": "enabled"},
            }
        )
        plugin = PythonScriptPlugin(cfg)
        plugin.handle(
            FileEvent("closed", self.root / "sub/doc.pdf", "inbox", self.root)
        )
        data = json.loads(output_file.read_text(encoding="utf-8"))
        self.assertEqual(data["args"], ["--file", "sub/doc.pdf"])
        self.assertEqual(data["env_event"], "closed")
        self.assertEqual(data["custom_env"], "enabled")
        self.assertEqual(data["payload"]["watch_name"], "inbox")

    def test_dry_run_does_not_execute_script(self):
        marker = self.root / "ran.txt"
        script_file = self.root / "touch.py"
        script_file.write_text(f"open({str(marker)!r}, 'w').write('yes')\n", encoding="utf-8")
        cfg = PythonScriptPlugin.validate_config({"script": str(script_file)})
        PythonScriptPlugin(cfg).handle(
            FileEvent("created", self.root / "a.txt", "w", self.root, dry_run=True)
        )
        self.assertFalse(marker.exists())

    def test_validation_rejects_missing_script_and_bad_placeholder(self):
        with self.assertRaises(ValueError):
            PythonScriptPlugin.validate_config({"script": str(self.root / "missing.py")})
        script_file = self.root / "ok.py"
        script_file.write_text("pass\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            PythonScriptPlugin.validate_config({"script": str(script_file), "args": ["{unknown}"]})


class PluginRegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.plugin_dir = Path(self.temp.name)

    def test_loads_dropin_plugin_from_directory(self):
        (self.plugin_dir / "custom_tagger.py").write_text(
            "from file_monitor.plugin import Plugin\n"
            "class CustomTagger(Plugin):\n"
            "    name = 'custom_tagger'\n"
            "    def handle(self, event):\n"
            "        self.last_event = event\n",
            encoding="utf-8",
        )
        registry = default_registry([self.plugin_dir])
        self.assertIn("rolling_retention", registry.names())
        self.assertIn("webhook", registry.names())
        self.assertIn("python_script", registry.names())
        self.assertIn("custom_tagger", registry.names())

        instance = registry.create("custom_tagger", {"tag": "demo"})
        event = FileEvent("created", Path("/tmp/x"), "w", Path("/tmp"))
        instance.handle(event)
        self.assertEqual(instance.last_event, event)

    def test_unknown_plugin_raises_clear_error(self):
        registry = PluginRegistry()
        with self.assertRaises(ValueError):
            registry.get("nonexistent")


if __name__ == "__main__":
    unittest.main()
