# File Monitor Service — Design & Plugin Guide

## 1. High-Level Overview

The File Monitor Service watches one or more filesystem directories, filters incoming OS events, and dispatches normalized events to reusable plugins.

Its central design rule is **separation of paths from behavior**:
- **Watches** (in config) define *where* to watch and *which* events/globs trigger.
- **Plugins** (in Python) define *what* to do and never hardcode paths—the same plugin (such as `rolling_retention`) can be attached to any number of paths with independent settings.

```text
  /etc/file-monitor/config.json (+ conf.d/*.json)
                       │
                       ▼
             ┌──────────────────┐
             │  Config Loader   │──▶ PluginRegistry (built-ins + plugin_dirs/*.py)
             └────────┬─────────┘
                      ▼
          ┌───────────────────────┐
          │   watchdog Observer   │  (1 OS watch per unique path + recursive flag)
          └───────────┬───────────┘
                      ▼
          ┌───────────────────────┐
          │    PathDispatcher     │  (filters event_type, patterns, ignore_patterns)
          └───────────┬───────────┘
                      ▼
          ┌───────────────────────┐
          │  Event Queue + Pool   │  (non-blocking workers, per-watch serialization)
          └───────────┬───────────┘
                      │
        ┌─────────────┼─────────────┬──────────────────┐
        ▼             ▼             ▼                  ▼
rolling_retention  webhook    python_script     custom plugin (.py)
```

---

## 2. Core Concepts & Module Map

### Core Concepts

| Concept | Role |
| :--- | :--- |
| **Watch** (`WatchConfig`) | Binds a directory `path`, `recursive` flag, event/glob filters, and one `plugin` instance. Multiple watches can target the same path. |
| **Event** (`FileEvent`) | Immutable payload passed to plugins: `event_type`, `path`, `watch_root`, `watch_name`, `is_directory`, `src_path`, `dry_run`, `timestamp`. |
| **Plugin** (`Plugin`) | Stateless or stateful handler implementing `validate_config(cfg)` and `handle(event)`. Receives target paths exclusively via `event`. |
| **Registry** (`PluginRegistry`) | Maps plugin names (e.g. `"rolling_retention"`) to classes, loading built-ins plus drop-in `.py` files from `plugin_dirs`. |

### Module Layout

| File | Responsibility |
| :--- | :--- |
| `file_monitor/events.py` | `FileEvent` dataclass, serialization (`to_dict()`), and `safe_relative_path()` symlink guard. |
| `file_monitor/plugin.py` | `Plugin` ABC and `PluginRegistry` (built-ins + dynamic loading from `plugin_dirs`). |
| `file_monitor/config.py` | JSON loading, `include_dirs` (`conf.d/*.json`) merging, `${ENV_VAR}` expansion, and upfront validation. |
| `file_monitor/service.py` | `FileMonitorService`, `PathDispatcher`, worker pool, fault isolation, and `SIGHUP` reload. |
| `file_monitor/cli.py` | CLI flags (`--config`, `--dry-run`, `--verbose`, `--validate-only`) and OS signal handling. |
| `file_monitor/plugins/` | Built-in plugins: `rolling_retention.py`, `webhook.py`, `python_script.py`. |
| `pyproject.toml` | Package manifest defining dependencies, included runtime modules, and the `file-monitor` CLI script. |

---

## 3. Runtime & Operational Architecture

### Event Dispatch & Concurrency
1. **Multiplexed watching**: Watches sharing the same `(path, recursive)` pair share one `PathDispatcher` on a single `watchdog.Observer`, avoiding duplicate OS inotify watches.
2. **Non-blocking queue**: `PathDispatcher` filters events and places `(WatchConfig, FileEvent)` onto a thread-safe `queue.Queue`. The watchdog callback returns immediately so slow plugins (HTTP calls, subprocesses, directory scans) never stall event delivery.
3. **Per-watch locking**: Worker threads acquire a per-watch `threading.Lock` before calling `plugin.handle(event)`. Events on *different* watches run concurrently across `workers`; events on the *same* watch are serialized to prevent race conditions.
4. **Fault isolation**: Every `plugin.handle(event)` call is wrapped in `try/except`. An unhandled exception is logged with a traceback and never terminates the worker thread or impacts other watches.

### Configuration, Secrets & Drop-ins
- **Main config** (`config.json`): Sets `workers`, optional `plugin_dirs`, optional `include_dirs`, and `watches`.
- **Drop-in configs** (`include_dirs`): Any `*.json` file in an include directory may define either a single watch object or `{"watches": [...]}`.
- **Secrets**: String values support `${ENV_VAR}` expansion at load time (failing fast if unset). On Ubuntu, store secrets in a `chmod 600` file loaded via systemd `EnvironmentFile=-/etc/file-monitor/secrets.env`.
- **Validation**: All paths, event types (`created`, `modified`, `moved`, `deleted`, `closed`), globs, and plugin configs are validated before startup or reload.

### Zero-Redeploy Updates on Ubuntu (`systemd`)
Keep the installed package and user extensions separate:
- `/opt/file-monitor/.venv/` — installed `file-monitor` package and `file-monitor` CLI binary (upgraded via `pip install --upgrade`).
- `/etc/file-monitor/` — `config.json`, `conf.d/`, `plugins/`, `scripts/`, `secrets.env`.

`file-monitor.service` configures `ExecReload=/bin/kill -HUP $MAINPID`. When `systemctl reload file-monitor` runs:
1. The service re-reads config and loads plugins into a fresh `PluginRegistry` using unique module names (preventing stale Python import caches).
2. If validation fails, the reload aborts, logs the error, and **keeps the existing watches running**.
3. If validation succeeds, the service swaps in the new observer/workers and calls `close()` on old plugin instances.

---

## 4. Built-in Plugins

| Plugin Name | Purpose | Key Config Fields |
| :--- | :--- | :--- |
| `rolling_retention` | Oldest-first cleanup when a directory exceeds `max_size`, pruning down to `target_size` and removing empty nested folders. Preserves symlinks and recent files (`min_age_seconds`). | **Per child folder**: `rules: [{folder, max_size, target_size}]`<br>**Flat watch root**: top-level `max_size`, `target_size`<br>Optional: `min_age_seconds` (default `300`). |
| `webhook` | Sends `event.to_dict()` (merged with optional `extra_payload`) as JSON via HTTP/HTTPS using stdlib `urllib`. | `url`, `method` (`POST`/`PUT`/`PATCH`), `headers`, `timeout_seconds`, `retries`, `retry_backoff_seconds`, `extra_payload`. |
| `python_script` | Runs an external Python script in a subprocess (`shell=False`) with event JSON on `stdin` and `FILE_MONITOR_*` env vars. Supports a separate venv per script. | `script`, `python` (optional interpreter path), `args` (supports `{path}`, `{relative_path}`, `{watch_root}`, `{watch_name}`, `{event_type}`), `timeout_seconds`, `env`, `cwd`. |

> **Tip (`closed` vs `created`):** On Linux (`inotify`), use `"events": ["closed", "moved"]` for webhooks or scripts that process completed files (e.g. PDFs, videos). Use `["created", "moved"]` for `rolling_retention` where you want immediate size checks on arrival.

---

## 5. Step-by-Step: Adding a New Plugin

### Choosing the Right Mechanism

| Need | Use | Needs Service Reload? |
| :--- | :--- | :--- |
| Notify an HTTP endpoint | Built-in `webhook` plugin | Reload config only |
| Run custom Python with its own dependencies/venv | Built-in `python_script` plugin | Reload config once; script edits apply immediately |
| High-frequency, low-overhead, or stateful Python logic | Drop-in in-process `Plugin` (below) | Reload config + plugin (`systemctl reload`) |

### Creating a Drop-in In-Process Plugin

#### Step 1: Write a `Plugin` subclass
Create a `.py` file (e.g. `/etc/file-monitor/plugins/archive_mover.py`). Subclass `Plugin`, set a unique `name`, validate custom settings in `validate_config`, and implement `handle(event)`. Do **not** store the watched directory in plugin config—read `event.watch_root` and `event.path` at runtime so the plugin stays reusable across paths.

```python
from pathlib import Path
import shutil
from typing import Any

from file_monitor.events import FileEvent
from file_monitor.plugin import Plugin


class ArchiveMoverPlugin(Plugin):
    name = "archive_mover"

    @classmethod
    def validate_config(cls, config: dict[str, Any]) -> dict[str, Any]:
        dest = config.get("destination")
        if not isinstance(dest, str) or not Path(dest).is_dir():
            raise ValueError("archive_mover requires an existing 'destination' directory")
        return {"destination": Path(dest).resolve()}

    def handle(self, event: FileEvent) -> None:
        if event.is_directory or not event.path.exists():
            return
        target = self.config["destination"] / event.path.name
        if event.dry_run:
            return
        shutil.move(str(event.path), str(target))
```

*(Optional: override `close(self)` if your plugin holds open files, sockets, or database connections.)*

#### Step 2: Point `plugin_dirs` to your plugin folder
Ensure your main `/etc/file-monitor/config.json` includes the directory containing the file:

```json
{
  "plugin_dirs": ["/etc/file-monitor/plugins"],
  "include_dirs": ["/etc/file-monitor/conf.d"],
  "workers": 2,
  "watches": []
}
```

Any `*.py` file in `plugin_dirs` (not starting with `_`) is auto-discovered; concrete `Plugin` subclasses are registered by their `name`.

#### Step 3: Attach the plugin to one or more paths
Add a watch entry in `config.json` or drop a standalone file into `/etc/file-monitor/conf.d/archive-inbox.json`:

```json
{
  "name": "archive-pdfs",
  "path": "/mnt/storage/inbox",
  "recursive": false,
  "events": ["closed", "moved"],
  "patterns": ["*.pdf"],
  "plugin": "archive_mover",
  "config": {
    "destination": "/mnt/storage/archive"
  }
}
```

#### Step 4: Validate and reload (no app redeploy required)

```sh
# 1. Verify config, plugin discovery, and plugin-specific validation
/opt/file-monitor/.venv/bin/file-monitor \
  --config /etc/file-monitor/config.json --validate-only

# 2. (Optional) Preview behavior interactively without side effects
/opt/file-monitor/.venv/bin/file-monitor \
  --config /etc/file-monitor/config.json --dry-run --verbose

# 3. Apply live to the running Ubuntu service
sudo systemctl reload file-monitor
```
