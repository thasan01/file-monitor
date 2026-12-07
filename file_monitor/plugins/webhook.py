"""Built-in webhook trigger plugin using Python's standard library HTTP client."""

from __future__ import annotations

import json
import logging
import math
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from file_monitor.events import FileEvent
from file_monitor.plugin import Plugin


LOG = logging.getLogger(__name__)
_ALLOWED_METHODS = frozenset({"POST", "PUT", "PATCH"})


class WebhookPlugin(Plugin):
    """Send normalized file events as JSON payloads to an HTTP/HTTPS endpoint."""

    name = "webhook"

    @classmethod
    def validate_config(cls, config: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(config, dict):
            raise ValueError("webhook config must be a JSON object")

        url = config.get("url")
        if not isinstance(url, str) or not url.strip():
            raise ValueError("webhook requires a non-empty 'url'")
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"webhook 'url' must be a valid http(s) URL: {url!r}")

        method = config.get("method", "POST")
        if not isinstance(method, str) or method.upper() not in _ALLOWED_METHODS:
            raise ValueError(f"webhook 'method' must be one of {sorted(_ALLOWED_METHODS)}")

        headers = config.get("headers", {})
        if not isinstance(headers, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in headers.items()
        ):
            raise ValueError("webhook 'headers' must be an object mapping strings to strings")

        timeout = config.get("timeout_seconds", 10)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("webhook 'timeout_seconds' must be a positive number")

        retries = config.get("retries", 2)
        if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
            raise ValueError("webhook 'retries' must be a non-negative integer")

        backoff = config.get("retry_backoff_seconds", 1.0)
        if isinstance(backoff, bool) or not isinstance(backoff, (int, float)) or not math.isfinite(backoff) or backoff < 0:
            raise ValueError("webhook 'retry_backoff_seconds' must be a non-negative number")

        extra_payload = config.get("extra_payload", {})
        if not isinstance(extra_payload, dict):
            raise ValueError("webhook 'extra_payload' must be a JSON object")

        return {
            "url": url,
            "method": method.upper(),
            "headers": dict(headers),
            "timeout_seconds": float(timeout),
            "retries": retries,
            "retry_backoff_seconds": float(backoff),
            "extra_payload": dict(extra_payload),
        }

    def handle(self, event: FileEvent) -> None:
        payload = {**self.config["extra_payload"], **event.to_dict()}
        if event.dry_run:
            LOG.info(
                "[%s] Dry run: would %s %s with %s",
                event.watch_name,
                self.config["method"],
                self.config["url"],
                json.dumps(payload),
            )
            return

        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json", **self.config["headers"]}
        attempts = self.config["retries"] + 1

        for attempt in range(1, attempts + 1):
            request = Request(
                self.config["url"],
                data=body,
                headers=headers,
                method=self.config["method"],
            )
            try:
                with urlopen(request, timeout=self.config["timeout_seconds"]) as response:
                    LOG.info(
                        "[%s] Webhook %s %s -> HTTP %s",
                        event.watch_name,
                        self.config["method"],
                        self.config["url"],
                        response.status,
                    )
                    return
            except HTTPError as error:
                code = error.code
                reason = error.reason
                error.close()
                retryable = code == 429 or 500 <= code < 600
                if attempt < attempts and retryable:
                    delay = self.config["retry_backoff_seconds"] * attempt
                    LOG.warning(
                        "[%s] Webhook HTTP %s (attempt %d/%d); retrying in %.1fs",
                        event.watch_name,
                        code,
                        attempt,
                        attempts,
                        delay,
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                LOG.error(
                    "[%s] Webhook %s failed with HTTP %s: %s",
                    event.watch_name,
                    self.config["url"],
                    code,
                    reason,
                )
                return
            except (URLError, TimeoutError, OSError) as error:
                if attempt < attempts:
                    delay = self.config["retry_backoff_seconds"] * attempt
                    LOG.warning(
                        "[%s] Webhook error on attempt %d/%d (%s); retrying in %.1fs",
                        event.watch_name,
                        attempt,
                        attempts,
                        error,
                        delay,
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                LOG.error("[%s] Webhook %s failed: %s", event.watch_name, self.config["url"], error)
                return
