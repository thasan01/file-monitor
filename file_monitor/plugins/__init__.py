"""Built-in plugins shipped with the file monitor service."""

from file_monitor.plugins.python_script import PythonScriptPlugin
from file_monitor.plugins.rolling_retention import RollingRetentionPlugin
from file_monitor.plugins.webhook import WebhookPlugin

BUILTIN_PLUGINS = (
    RollingRetentionPlugin,
    WebhookPlugin,
    PythonScriptPlugin,
)

__all__ = [
    "BUILTIN_PLUGINS",
    "PythonScriptPlugin",
    "RollingRetentionPlugin",
    "WebhookPlugin",
]
