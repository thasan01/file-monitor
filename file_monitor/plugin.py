"""Plugin base contract and registry with drop-in directory discovery."""

from __future__ import annotations

from abc import ABC, abstractmethod
import importlib.util
import inspect
import logging
from pathlib import Path
from typing import Any
import uuid

from file_monitor.events import FileEvent


LOG = logging.getLogger(__name__)


class Plugin(ABC):
    """Base class for file monitor plugins.

    Plugins are decoupled from watched paths: configuration describes *behavior*,
    while target paths arrive on each FileEvent at runtime.
    """

    name: str = ""

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config

    @classmethod
    def validate_config(cls, config: dict[str, Any]) -> dict[str, Any]:
        """Validate and normalize plugin-specific configuration."""
        if not isinstance(config, dict):
            raise ValueError(f"Plugin '{cls.name}' config must be a JSON object")
        return dict(config)

    @abstractmethod
    def handle(self, event: FileEvent) -> None:
        """Process a matching filesystem event."""

    def close(self) -> None:
        """Optional cleanup hook invoked on service shutdown or reload."""


class PluginRegistry:
    """Stores built-in and dynamically loaded plugins by name."""

    def __init__(self) -> None:
        self._plugins: dict[str, type[Plugin]] = {}

    def register(self, plugin_cls: type[Plugin]) -> None:
        if not inspect.isclass(plugin_cls) or not issubclass(plugin_cls, Plugin) or plugin_cls is Plugin:
            raise TypeError(f"{plugin_cls!r} must be a concrete subclass of Plugin")
        name = getattr(plugin_cls, "name", "")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"Plugin class {plugin_cls.__name__} must define a non-empty 'name'")
        if name in self._plugins:
            raise ValueError(f"Duplicate plugin name: {name!r}")
        self._plugins[name] = plugin_cls

    def get(self, name: str) -> type[Plugin]:
        try:
            return self._plugins[name]
        except KeyError as error:
            available = ", ".join(sorted(self._plugins)) or "(none)"
            raise ValueError(f"Unknown plugin {name!r}; available plugins: {available}") from error

    def create(self, name: str, raw_config: dict[str, Any]) -> Plugin:
        plugin_cls = self.get(name)
        validated = plugin_cls.validate_config(raw_config)
        return plugin_cls(validated)

    def names(self) -> list[str]:
        return sorted(self._plugins)

    def load_directory(self, directory: str | Path) -> list[str]:
        """Discover and register Plugin subclasses from *.py files in a directory."""
        plugin_dir = Path(directory)
        if not plugin_dir.is_dir():
            raise ValueError(f"Plugin directory does not exist: {plugin_dir}")

        loaded: list[str] = []
        for path in sorted(plugin_dir.glob("*.py")):
            if path.name.startswith("_"):
                continue
            loaded.extend(self.load_file(path))
        return loaded

    def load_file(self, path: str | Path) -> list[str]:
        """Load a single Python file and register all Plugin subclasses defined in it."""
        file_path = Path(path).resolve()
        # Unique module name guarantees fresh imports on service reload.
        module_name = f"file_monitor_external_{file_path.stem}_{uuid.uuid4().hex[:8]}"
        spec = importlib.util.spec_from_file_location(module_name, file_path)
        if spec is None or spec.loader is None:
            raise ValueError(f"Cannot load plugin module from {file_path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        loaded: list[str] = []
        register_hook = getattr(module, "register", None)
        if callable(register_hook):
            before = set(self._plugins)
            register_hook(self)
            loaded.extend(sorted(set(self._plugins) - before))
            return loaded

        for _, obj in inspect.getmembers(module, inspect.isclass):
            if (
                issubclass(obj, Plugin)
                and obj is not Plugin
                and obj.__module__ == module_name
                and not inspect.isabstract(obj)
            ):
                self.register(obj)
                loaded.append(obj.name)
                LOG.debug("Loaded external plugin %r from %s", obj.name, file_path)
        return loaded


def default_registry(plugin_dirs: list[Path] | tuple[Path, ...] = ()) -> PluginRegistry:
    """Create a registry populated with built-in plugins and any configured plugin_dirs."""
    from file_monitor.plugins import BUILTIN_PLUGINS

    registry = PluginRegistry()
    for plugin_cls in BUILTIN_PLUGINS:
        registry.register(plugin_cls)
    for directory in plugin_dirs:
        registry.load_directory(directory)
    return registry
