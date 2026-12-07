"""Normalized filesystem event representation and path safety helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import time
from typing import Any


VALID_EVENT_TYPES = frozenset({"created", "modified", "moved", "deleted", "closed"})


def safe_relative_path(root: Path, candidate: Path) -> Path | None:
    """Return candidate's path relative to root if inside root without traversing symlinks."""
    resolved_root = Path(root).resolve()
    path = Path(candidate)
    if not path.is_absolute():
        path = Path.cwd() / path
    try:
        relative = path.relative_to(resolved_root)
    except ValueError:
        return None
    if ".." in relative.parts:
        return None
    current = resolved_root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return None
    return relative


@dataclass(frozen=True)
class FileEvent:
    """Normalized filesystem event dispatched to plugins."""

    event_type: str
    path: Path
    watch_name: str
    watch_root: Path
    is_directory: bool = False
    src_path: Path | None = None
    dry_run: bool = False
    timestamp: float = field(default_factory=time.time)

    @property
    def relative_path(self) -> Path | None:
        """Path relative to watch_root, or None if outside watch_root."""
        try:
            return self.path.relative_to(self.watch_root)
        except ValueError:
            return None

    def to_dict(self) -> dict[str, Any]:
        """Serialize event metadata for webhooks, scripts, and logging."""
        relative = self.relative_path
        return {
            "event_type": self.event_type,
            "path": str(self.path),
            "relative_path": str(relative) if relative is not None else None,
            "watch_name": self.watch_name,
            "watch_root": str(self.watch_root),
            "is_directory": self.is_directory,
            "src_path": str(self.src_path) if self.src_path is not None else None,
            "dry_run": self.dry_run,
            "timestamp": self.timestamp,
        }
