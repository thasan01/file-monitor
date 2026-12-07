"""Configuration loading, environment expansion, conf.d merging, and validation."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import Any

from file_monitor.events import VALID_EVENT_TYPES
from file_monitor.plugin import Plugin, PluginRegistry, default_registry


_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand_env_vars(value: Any, environ: dict[str, str] | None = None) -> Any:
    """Recursively expand ${VAR} placeholders in strings within config structures."""
    env = os.environ if environ is None else environ
    if isinstance(value, str):
        def replace(match: re.Match[str]) -> str:
            var_name = match.group(1)
            if var_name not in env:
                raise ValueError(f"Environment variable '{var_name}' is not set")
            return env[var_name]
        return _ENV_VAR_PATTERN.sub(replace, value)
    if isinstance(value, list):
        return [expand_env_vars(item, env) for item in value]
    if isinstance(value, dict):
        return {key: expand_env_vars(item, env) for key, item in value.items()}
    return value


def _validate_string_list(value: Any, field_name: str, allow_empty: bool = True) -> tuple[str, ...]:
    if not isinstance(value, list) or (not allow_empty and not value):
        qualifier = "" if allow_empty else "non-empty "
        raise ValueError(f"'{field_name}' must be a {qualifier}list of strings")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise ValueError(f"Each entry in '{field_name}' must be a non-empty string")
        result.append(item)
    return tuple(result)


@dataclass(frozen=True)
class WatchConfig:
    """Validated binding between a filesystem path, event filters, and a plugin instance."""

    name: str
    path: Path
    recursive: bool
    events: frozenset[str]
    patterns: tuple[str, ...]
    ignore_patterns: tuple[str, ...]
    include_directories: bool
    plugin_name: str
    plugin: Plugin


@dataclass(frozen=True)
class ServiceConfig:
    """Complete validated service configuration."""

    watches: tuple[WatchConfig, ...]
    plugin_dirs: tuple[Path, ...]
    include_dirs: tuple[Path, ...]
    workers: int


def _load_json(path: Path) -> Any:
    with open(path, encoding="utf-8") as source:
        return json.load(source)


def _load_dropin_watches(include_dir: Path) -> list[dict[str, Any]]:
    if not include_dir.is_dir():
        raise ValueError(f"Include directory does not exist: {include_dir}")
    watches: list[dict[str, Any]] = []
    for path in sorted(include_dir.glob("*.json")):
        data = _load_json(path)
        if not isinstance(data, dict):
            raise ValueError(f"Drop-in config {path} must contain a JSON object")
        if "watches" in data:
            entries = data["watches"]
            if not isinstance(entries, list):
                raise ValueError(f"'watches' in {path} must be a list")
            watches.extend(entries)
        else:
            watches.append(data)
    return watches


def _resolve_dir_list(raw_dirs: Any, field_name: str, base_dir: Path) -> tuple[Path, ...]:
    if raw_dirs is None:
        return ()
    entries = _validate_string_list(raw_dirs, field_name, allow_empty=True)
    resolved: list[Path] = []
    for entry in entries:
        path = Path(entry)
        if not path.is_absolute():
            path = (base_dir / path).resolve()
        resolved.append(path)
    return tuple(resolved)


def _build_watch(raw: Any, index: int, registry: PluginRegistry, seen_names: set[str]) -> WatchConfig:
    if not isinstance(raw, dict):
        raise ValueError(f"Watch entry #{index + 1} must be a JSON object")

    name = raw.get("name") or f"watch-{index + 1}"
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"Watch entry #{index + 1} has an invalid 'name'")
    if name in seen_names:
        raise ValueError(f"Duplicate watch name: {name!r}")
    seen_names.add(name)

    raw_path = raw.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError(f"Watch {name!r} must specify a non-empty 'path'")
    watch_path = Path(raw_path).resolve()
    if not watch_path.is_dir():
        raise ValueError(f"Watch {name!r} path must be an existing directory: {watch_path}")

    recursive = raw.get("recursive", True)
    if not isinstance(recursive, bool):
        raise ValueError(f"Watch {name!r} 'recursive' must be a boolean")

    raw_events = raw.get("events", ["created", "moved"])
    event_list = _validate_string_list(raw_events, f"watches[{name}].events", allow_empty=False)
    invalid_events = sorted(set(event_list) - VALID_EVENT_TYPES)
    if invalid_events:
        raise ValueError(
            f"Watch {name!r} has invalid event(s): {', '.join(invalid_events)}; "
            f"valid events: {', '.join(sorted(VALID_EVENT_TYPES))}"
        )

    patterns = _validate_string_list(raw.get("patterns", ["*"]), f"watches[{name}].patterns", allow_empty=False)
    ignore_patterns = _validate_string_list(
        raw.get("ignore_patterns", []), f"watches[{name}].ignore_patterns", allow_empty=True
    )

    include_directories = raw.get("include_directories", False)
    if not isinstance(include_directories, bool):
        raise ValueError(f"Watch {name!r} 'include_directories' must be a boolean")

    plugin_name = raw.get("plugin")
    if not isinstance(plugin_name, str) or not plugin_name.strip():
        raise ValueError(f"Watch {name!r} must specify a 'plugin' name")

    plugin_config = raw.get("config", {})
    if not isinstance(plugin_config, dict):
        raise ValueError(f"Watch {name!r} 'config' must be a JSON object")

    plugin = registry.create(plugin_name, plugin_config)
    return WatchConfig(
        name=name,
        path=watch_path,
        recursive=recursive,
        events=frozenset(event_list),
        patterns=patterns,
        ignore_patterns=ignore_patterns,
        include_directories=include_directories,
        plugin_name=plugin_name,
        plugin=plugin,
    )


def load_service_config(
    config_path: str | Path,
    *,
    registry: PluginRegistry | None = None,
    environ: dict[str, str] | None = None,
) -> ServiceConfig:
    """Load, expand, and validate a service configuration file and any drop-ins."""
    path = Path(config_path).resolve()
    raw = _load_json(path)
    if not isinstance(raw, dict):
        raise ValueError("Service config must be a JSON object")
    expanded = expand_env_vars(raw, environ=environ)

    base_dir = path.parent
    plugin_dirs = _resolve_dir_list(expanded.get("plugin_dirs"), "plugin_dirs", base_dir)
    include_dirs = _resolve_dir_list(expanded.get("include_dirs"), "include_dirs", base_dir)

    workers = expanded.get("workers", 2)
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise ValueError("'workers' must be a positive integer")

    active_registry = registry if registry is not None else default_registry(plugin_dirs)
    if registry is not None:
        for directory in plugin_dirs:
            active_registry.load_directory(directory)

    raw_watches = expanded.get("watches", [])
    if not isinstance(raw_watches, list):
        raise ValueError("'watches' must be a list")

    combined_watches: list[Any] = list(raw_watches)
    for include_dir in include_dirs:
        for dropin in _load_dropin_watches(include_dir):
            combined_watches.append(expand_env_vars(dropin, environ=environ))

    if not combined_watches:
        raise ValueError("At least one watch must be configured in 'watches' or 'include_dirs'")

    seen_names: set[str] = set()
    watches = tuple(
        _build_watch(entry, idx, active_registry, seen_names)
        for idx, entry in enumerate(combined_watches)
    )
    return ServiceConfig(
        watches=watches,
        plugin_dirs=plugin_dirs,
        include_dirs=include_dirs,
        workers=workers,
    )
