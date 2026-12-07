"""Core FileMonitorService engine: event filtering, queued dispatch, and hot reload."""

from __future__ import annotations

from collections import defaultdict
import fnmatch
import logging
from pathlib import Path
import queue
import threading
from typing import Callable

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from file_monitor.config import ServiceConfig, WatchConfig, load_service_config
from file_monitor.events import FileEvent


LOG = logging.getLogger(__name__)


def _matches_any_pattern(target_path: Path, relative_path: Path, patterns: tuple[str, ...]) -> bool:
    rel_posix = relative_path.as_posix()
    name = target_path.name
    return any(
        fnmatch.fnmatchcase(name, pattern) or fnmatch.fnmatchcase(rel_posix, pattern)
        for pattern in patterns
    )


def matches_watch(
    watch: WatchConfig,
    event_type: str,
    target_path: Path,
    is_directory: bool,
) -> bool:
    """Return True if a filesystem event satisfies a watch's event and glob filters."""
    if event_type not in watch.events:
        return False
    if is_directory and not watch.include_directories:
        return False
    try:
        relative = target_path.relative_to(watch.path)
    except ValueError:
        return False
    if not relative.parts:
        return False
    if not watch.recursive and len(relative.parts) > 1:
        return False
    if not _matches_any_pattern(target_path, relative, watch.patterns):
        return False
    if watch.ignore_patterns and _matches_any_pattern(target_path, relative, watch.ignore_patterns):
        return False
    return True


class PathDispatcher(FileSystemEventHandler):
    """Watchdog handler for one (path, recursive) watch that fans out to matching WatchConfigs."""

    def __init__(
        self,
        watches: list[WatchConfig],
        enqueue: Callable[[WatchConfig, FileEvent], None],
        *,
        dry_run: bool = False,
    ) -> None:
        super().__init__()
        self.watches = tuple(watches)
        self._enqueue = enqueue
        self._dry_run = dry_run

    def _dispatch(
        self,
        event_type: str,
        target_path: str,
        is_directory: bool,
        src_path: str | None = None,
    ) -> None:
        resolved_target = Path(target_path)
        resolved_src = Path(src_path) if src_path is not None else None
        for watch in self.watches:
            if not matches_watch(watch, event_type, resolved_target, is_directory):
                continue
            file_event = FileEvent(
                event_type=event_type,
                path=resolved_target,
                watch_name=watch.name,
                watch_root=watch.path,
                is_directory=is_directory,
                src_path=resolved_src,
                dry_run=self._dry_run,
            )
            LOG.debug(
                "[%s] Queuing %s event for %s -> plugin %s",
                watch.name,
                event_type,
                resolved_target,
                watch.plugin_name,
            )
            self._enqueue(watch, file_event)

    def on_created(self, event: FileSystemEvent) -> None:
        self._dispatch("created", str(event.src_path), event.is_directory)

    def on_modified(self, event: FileSystemEvent) -> None:
        self._dispatch("modified", str(event.src_path), event.is_directory)

    def on_moved(self, event: FileSystemEvent) -> None:
        self._dispatch("moved", str(event.dest_path), event.is_directory, src_path=str(event.src_path))

    def on_deleted(self, event: FileSystemEvent) -> None:
        self._dispatch("deleted", str(event.src_path), event.is_directory)

    def on_closed(self, event: FileSystemEvent) -> None:
        self._dispatch("closed", str(event.src_path), event.is_directory)


class FileMonitorService:
    """Manages filesystem observers, worker threads, plugin isolation, and graceful reload."""

    def __init__(
        self,
        config: ServiceConfig | None = None,
        *,
        config_path: str | Path | None = None,
        dry_run: bool = False,
        observer_factory: Callable[[], Observer] = Observer,
    ) -> None:
        if config is None and config_path is None:
            raise ValueError("Either 'config' or 'config_path' must be provided")
        self.config_path = Path(config_path).resolve() if config_path is not None else None
        self.config = config if config is not None else load_service_config(self.config_path)
        self.dry_run = dry_run
        self._observer_factory = observer_factory

        self._state_lock = threading.Lock()
        self._observer: Observer | None = None
        self._queue: queue.Queue[tuple[WatchConfig, FileEvent] | None] = queue.Queue()
        self._workers: list[threading.Thread] = []
        self._watch_locks: dict[str, threading.Lock] = {}
        self._running = False

    def _enqueue(self, watch: WatchConfig, event: FileEvent) -> None:
        self._queue.put((watch, event))

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                watch, event = item
                lock = self._watch_locks.get(watch.name)
                if lock is None:
                    self._invoke_plugin(watch, event)
                else:
                    with lock:
                        self._invoke_plugin(watch, event)
            finally:
                self._queue.task_done()

    def _invoke_plugin(self, watch: WatchConfig, event: FileEvent) -> None:
        try:
            watch.plugin.handle(event)
        except Exception:
            LOG.exception(
                "[%s] Plugin '%s' failed while handling %s on %s",
                watch.name,
                watch.plugin_name,
                event.event_type,
                event.path,
            )

    def _start_runtime(self, config: ServiceConfig) -> None:
        self._queue = queue.Queue()
        self._watch_locks = {watch.name: threading.Lock() for watch in config.watches}
        self._workers = []
        for idx in range(config.workers):
            worker = threading.Thread(
                target=self._worker_loop,
                name=f"file-monitor-worker-{idx + 1}",
                daemon=True,
            )
            worker.start()
            self._workers.append(worker)

        grouped: dict[tuple[Path, bool], list[WatchConfig]] = defaultdict(list)
        for watch in config.watches:
            grouped[(watch.path, watch.recursive)].append(watch)

        observer = self._observer_factory()
        for (watch_path, recursive), watches in grouped.items():
            dispatcher = PathDispatcher(watches, self._enqueue, dry_run=self.dry_run)
            observer.schedule(dispatcher, str(watch_path), recursive=recursive)
        observer.start()
        self._observer = observer

        for watch in config.watches:
            LOG.info(
                "Watching %s [%s] -> plugin '%s' on %s%s",
                watch.path,
                watch.name,
                watch.plugin_name,
                ",".join(sorted(watch.events)),
                " (dry run)" if self.dry_run else "",
            )

    def _stop_runtime(self, config: ServiceConfig) -> None:
        if self._observer is not None:
            self._observer.stop()
            self._observer.join()
            self._observer = None
        for _ in self._workers:
            self._queue.put(None)
        for worker in self._workers:
            worker.join()
        self._workers = []
        for watch in config.watches:
            try:
                watch.plugin.close()
            except Exception:
                LOG.exception("[%s] Error closing plugin '%s'", watch.name, watch.plugin_name)

    def start(self) -> None:
        with self._state_lock:
            if self._running:
                return
            self._start_runtime(self.config)
            self._running = True

    def stop(self) -> None:
        with self._state_lock:
            if not self._running:
                return
            self._stop_runtime(self.config)
            self._running = False

    def reload(self) -> bool:
        """Reload configuration and plugins from config_path; keep old state on failure."""
        if self.config_path is None:
            LOG.warning("Cannot reload: service was not initialized with a config_path")
            return False
        try:
            new_config = load_service_config(self.config_path)
        except Exception as error:
            LOG.error("Reload aborted; invalid config %s: %s", self.config_path, error)
            return False

        with self._state_lock:
            old_config = self.config
            if self._running:
                self._stop_runtime(old_config)
                self.config = new_config
                self._start_runtime(new_config)
            else:
                self.config = new_config
        LOG.info("Reloaded configuration from %s (%d watches)", self.config_path, len(new_config.watches))
        return True

    def wait_until_idle(self) -> None:
        """Block until all currently queued events have been processed."""
        self._queue.join()
