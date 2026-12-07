"""Rolling size-based retention plugin, decoupled from any specific watched path."""

from __future__ import annotations

import errno
import fnmatch
import logging
import math
import os
from pathlib import Path
import re
import stat
import time
from typing import Any

from file_monitor.events import FileEvent, safe_relative_path
from file_monitor.plugin import Plugin


LOG = logging.getLogger(__name__)


def parse_size(value: Any) -> int:
    """Accept integer bytes or sizes such as '500 MiB' and '10 GB'."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    if isinstance(value, str):
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(B|KB|MB|GB|TB|KIB|MIB|GIB|TIB)\s*", value.upper())
        if match:
            number, unit = match.groups()
            units = {
                "B": 1,
                "KB": 1000,
                "MB": 1000**2,
                "GB": 1000**3,
                "TB": 1000**4,
                "KIB": 1024,
                "MIB": 1024**2,
                "GIB": 1024**3,
                "TIB": 1024**4,
            }
            size = int(float(number) * units[unit])
            if size > 0:
                return size
    raise ValueError(f"Invalid size: {value!r}; use positive bytes or a size like '10 GiB'")


def _validate_seconds(value: Any, name: str, allow_zero: bool = False) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
        or (not allow_zero and value == 0)
    ):
        raise ValueError(f"{name} must be a {'nonnegative' if allow_zero else 'positive'} number")
    return float(value)


def prune_empty_directories(
    directories: list[Path],
    dry_run: bool = False,
    deleted_files: set[Path] | tuple[Path, ...] = (),
) -> None:
    """Remove empty nested directories bottom-up; the protected root folder is excluded."""
    projected_deleted = set(deleted_files)
    for path in reversed(directories):
        try:
            if path.is_symlink():
                continue
            if dry_run:
                if any(child not in projected_deleted for child in path.iterdir()):
                    continue
                projected_deleted.add(path)
            else:
                # rmdir atomically refuses folders populated by concurrent writers.
                path.rmdir()
            LOG.debug("%s empty directory %s", "Would remove" if dry_run else "Removed", path)
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                LOG.warning("Cannot remove directory %s: %s", path, error)


def clean_folder(folder: Path, max_size: int, target_size: int, min_age: float, dry_run: bool = False) -> None:
    """Delete oldest eligible files in folder until total size <= target_size."""
    folder = Path(folder)
    files: list[tuple[int, str, os.stat_result]] = []
    directories: list[Path] = []
    deleted_files: set[Path] = set()
    total = 0

    def scan_error(error: OSError) -> None:
        raise error

    try:
        # Never traverse directory symlinks or count symlink targets.
        for directory, _, names in os.walk(folder, followlinks=False, onerror=scan_error):
            current_dir = Path(directory)
            if current_dir != folder:
                directories.append(current_dir)
            for name in names:
                path = current_dir / name
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    total += info.st_size
                    files.append((info.st_mtime_ns, str(path), info))
    except OSError as error:
        LOG.warning("Skipping incomplete scan of %s: %s", folder, error)
        return

    if total <= max_size:
        prune_empty_directories(directories, dry_run)
        return

    LOG.info(
        "%s: %.2f GiB exceeds limit %.2f GiB; target %.2f GiB%s",
        folder,
        total / 1024**3,
        max_size / 1024**3,
        target_size / 1024**3,
        " (dry run)" if dry_run else "",
    )
    removed = 0
    for _, filename, original in sorted(files):
        if total <= target_size:
            break
        path = Path(filename)
        try:
            current = path.lstat()
            # Skip files replaced or changed since the scan, and recent files.
            if (
                not stat.S_ISREG(current.st_mode)
                or (
                    current.st_dev,
                    current.st_ino,
                    current.st_size,
                    current.st_mtime_ns,
                    current.st_ctime_ns,
                )
                != (
                    original.st_dev,
                    original.st_ino,
                    original.st_size,
                    original.st_mtime_ns,
                    original.st_ctime_ns,
                )
                or time.time() - current.st_mtime < min_age
            ):
                continue
            if not dry_run:
                path.unlink()
            deleted_files.add(path)
            total -= current.st_size
            removed += 1
            LOG.debug("%s %s", "Would delete" if dry_run else "Deleted", path)
        except FileNotFoundError:
            total -= original.st_size
        except OSError as error:
            LOG.warning("Cannot delete %s: %s", path, error)

    LOG.info(
        "%s: %s %d files; %s size %.2f GiB",
        folder,
        "would delete" if dry_run else "deleted",
        removed,
        "projected" if dry_run else "estimated remaining",
        total / 1024**3,
    )
    if total > target_size:
        LOG.warning(
            "%s: target not reached; remaining files are recent, changed, or could not be deleted",
            folder,
        )
    prune_empty_directories(directories, dry_run, deleted_files)


class RollingRetentionPlugin(Plugin):
    """Enforce oldest-first rolling folder size limits on any watched directory.

    Supports two layouts (decoupled from any hardcoded path):
    - Per child folder: configure ``rules`` with ``folder`` globs (e.g. ``"*"`` or ``"cam*"``).
      Only the immediate child directory containing the incoming file is scanned.
    - Flat watch root: configure top-level ``max_size`` and ``target_size`` (without ``rules``)
      to cap the watched directory itself.
    """

    name = "rolling_retention"

    @classmethod
    def validate_config(cls, config: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(config, dict):
            raise ValueError("rolling_retention config must be a JSON object")
        grace = _validate_seconds(config.get("min_age_seconds", 300), "min_age_seconds", allow_zero=True)
        has_rules = "rules" in config
        has_root_cap = "max_size" in config or "target_size" in config
        if has_rules and has_root_cap:
            raise ValueError("Specify either 'rules' (per child folder) or top-level 'max_size'/'target_size', not both")

        if has_root_cap:
            maximum = parse_size(config.get("max_size"))
            target = parse_size(config.get("target_size"))
            if target >= maximum:
                raise ValueError("target_size must be smaller than max_size")
            return {"min_age_seconds": grace, "max_size": maximum, "target_size": target, "rules": None}

        rules = config.get("rules")
        if not isinstance(rules, list) or not rules:
            raise ValueError("rolling_retention requires either a nonempty 'rules' list or 'max_size'/'target_size'")
        normalized = []
        for rule in rules:
            if not isinstance(rule, dict):
                raise ValueError("Each retention rule must be a JSON object")
            pattern = rule.get("folder")
            if not isinstance(pattern, str) or not pattern or "/" in pattern or pattern in (".", ".."):
                raise ValueError("Each folder must be a top-level name or glob, such as 'AMC*' or '*'")
            maximum = parse_size(rule.get("max_size"))
            target = parse_size(rule.get("target_size"))
            if target >= maximum:
                raise ValueError("target_size must be smaller than max_size")
            normalized.append({"folder": pattern, "max_size": maximum, "target_size": target})
        return {"min_age_seconds": grace, "rules": normalized, "max_size": None, "target_size": None}

    def handle(self, event: FileEvent) -> None:
        if event.is_directory:
            return
        relative = safe_relative_path(event.watch_root, event.path)
        if relative is None or not relative.parts:
            return

        min_age = self.config["min_age_seconds"]
        rules = self.config["rules"]
        if rules is None:
            clean_folder(
                event.watch_root,
                self.config["max_size"],
                self.config["target_size"],
                min_age,
                dry_run=event.dry_run,
            )
            return

        # Child-folder mode ignores top-level files directly inside watch_root.
        if len(relative.parts) < 2:
            return
        folder = event.watch_root / relative.parts[0]
        if not folder.is_dir():
            return
        for rule in rules:
            if fnmatch.fnmatchcase(folder.name, rule["folder"]):
                clean_folder(
                    folder,
                    rule["max_size"],
                    rule["target_size"],
                    min_age,
                    dry_run=event.dry_run,
                )
                break  # First matching rule wins per child folder.
