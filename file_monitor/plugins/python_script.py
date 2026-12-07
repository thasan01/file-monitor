"""Built-in plugin to run external Python scripts as isolated subprocesses."""

from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from file_monitor.events import FileEvent
from file_monitor.plugin import Plugin


LOG = logging.getLogger(__name__)


class PythonScriptPlugin(Plugin):
    """Execute an external Python script for each matching event.

    Each invocation receives:
    - The full serialized FileEvent as JSON on stdin.
    - FILE_MONITOR_EVENT, FILE_MONITOR_PATH, FILE_MONITOR_WATCH_ROOT, and
      FILE_MONITOR_WATCH_NAME environment variables.
    - Optional CLI args formatted safely per argument (never via a shell).
    """

    name = "python_script"

    @classmethod
    def validate_config(cls, config: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(config, dict):
            raise ValueError("python_script config must be a JSON object")

        raw_script = config.get("script")
        if not isinstance(raw_script, str) or not raw_script.strip():
            raise ValueError("python_script requires a non-empty 'script' path")
        script_path = Path(raw_script).resolve()
        if not script_path.is_file():
            raise ValueError(f"python_script 'script' does not exist: {script_path}")

        raw_python = config.get("python", sys.executable)
        if not isinstance(raw_python, str) or not raw_python.strip():
            raise ValueError("python_script 'python' must be a non-empty executable path")

        args = config.get("args", [])
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise ValueError("python_script 'args' must be a list of strings")
        sample_placeholders = {
            "path": "",
            "relative_path": "",
            "watch_root": "",
            "watch_name": "",
            "event_type": "",
            "src_path": "",
        }
        for arg in args:
            try:
                arg.format(**sample_placeholders)
            except (KeyError, ValueError) as error:
                raise ValueError(f"Invalid placeholder in python_script arg {arg!r}: {error}") from error

        timeout = config.get("timeout_seconds", 60)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("python_script 'timeout_seconds' must be a positive number")

        env = config.get("env", {})
        if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
            raise ValueError("python_script 'env' must be an object mapping strings to strings")

        cwd = config.get("cwd")
        if cwd is not None:
            if not isinstance(cwd, str) or not Path(cwd).is_dir():
                raise ValueError(f"python_script 'cwd' must be an existing directory: {cwd!r}")
            cwd = str(Path(cwd).resolve())

        return {
            "script": str(script_path),
            "python": raw_python,
            "args": list(args),
            "timeout_seconds": float(timeout),
            "env": dict(env),
            "cwd": cwd,
        }

    def handle(self, event: FileEvent) -> None:
        event_dict = event.to_dict()
        placeholders = {
            "path": event_dict["path"],
            "relative_path": event_dict["relative_path"] or "",
            "watch_root": event_dict["watch_root"],
            "watch_name": event_dict["watch_name"],
            "event_type": event_dict["event_type"],
            "src_path": event_dict["src_path"] or "",
        }
        try:
            formatted_args = [arg.format(**placeholders) for arg in self.config["args"]]
        except KeyError as error:
            LOG.error("[%s] Unknown placeholder %s in python_script args", event.watch_name, error)
            return

        command = [self.config["python"], self.config["script"], *formatted_args]
        if event.dry_run:
            LOG.info("[%s] Dry run: would run %s", event.watch_name, command)
            return

        env = {
            **os.environ,
            **self.config["env"],
            "FILE_MONITOR_EVENT": event.event_type,
            "FILE_MONITOR_PATH": str(event.path),
            "FILE_MONITOR_WATCH_ROOT": str(event.watch_root),
            "FILE_MONITOR_WATCH_NAME": event.watch_name,
        }
        try:
            result = subprocess.run(
                command,
                input=json.dumps(event_dict),
                text=True,
                capture_output=True,
                timeout=self.config["timeout_seconds"],
                env=env,
                cwd=self.config["cwd"],
                shell=False,
                check=False,
            )
        except subprocess.TimeoutExpired:
            LOG.error(
                "[%s] Script %s timed out after %.1fs",
                event.watch_name,
                self.config["script"],
                self.config["timeout_seconds"],
            )
            return
        except OSError as error:
            LOG.error("[%s] Cannot run script %s: %s", event.watch_name, self.config["script"], error)
            return

        if result.stdout.strip():
            LOG.debug("[%s] Script stdout: %s", event.watch_name, result.stdout.strip())
        if result.returncode != 0:
            LOG.error(
                "[%s] Script %s exited with status %d: %s",
                event.watch_name,
                self.config["script"],
                result.returncode,
                result.stderr.strip() or "(no stderr)",
            )
        else:
            LOG.info("[%s] Script %s completed", event.watch_name, self.config["script"])
