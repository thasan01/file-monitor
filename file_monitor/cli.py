"""Command-line entry point for the generic file monitor service."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading

from file_monitor.config import load_service_config
from file_monitor.service import FileMonitorService


LOG = logging.getLogger(__name__)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generic plugin-driven filesystem monitor service."
    )
    parser.add_argument(
        "--config",
        required=True,
        help="Path to JSON service configuration file",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Pass dry_run=True to plugins so actions are logged without side effects",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable DEBUG logging for filesystem events and plugin actions",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate configuration and plugins, then exit without watching",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    try:
        config = load_service_config(args.config)
    except Exception as error:
        LOG.error("Invalid service configuration: %s", error)
        return 2

    if args.validate_only:
        LOG.info(
            "Configuration valid: %d watch(es), %d worker(s)",
            len(config.watches),
            config.workers,
        )
        for watch in config.watches:
            LOG.info(
                "  - %s: %s -> %s (%s)",
                watch.name,
                watch.path,
                watch.plugin_name,
                ",".join(sorted(watch.events)),
            )
        return 0

    service = FileMonitorService(config, config_path=args.config, dry_run=args.dry_run)
    wake_event = threading.Event()
    stop_requested = threading.Event()
    reload_requested = threading.Event()

    def handle_stop(signum: int, _frame: object) -> None:
        LOG.info("Received signal %d; shutting down", signum)
        stop_requested.set()
        wake_event.set()

    def handle_reload(_signum: int, _frame: object) -> None:
        LOG.info("Received SIGHUP; reloading configuration")
        reload_requested.set()
        wake_event.set()

    signal.signal(signal.SIGINT, handle_stop)
    signal.signal(signal.SIGTERM, handle_stop)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, handle_reload)

    service.start()
    try:
        while not stop_requested.is_set():
            wake_event.wait()
            wake_event.clear()
            if reload_requested.is_set():
                reload_requested.clear()
                service.reload()
    finally:
        service.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
