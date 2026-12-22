"""``mcp.tool.active``: how many tool calls are running right now.

Counted in a middleware, so a call waiting for a worker thread counts as running,
which is how load looks to a client.
"""

from collections.abc import Mapping
from typing import Any

from fastmcp.server.middleware import Middleware
from opentelemetry import metrics

from .catalog import TOOL_ACTIVE


class ToolActiveMiddleware(Middleware):
    """Keeps ``mcp.tool.active`` equal to the number of calls in flight."""

    def __init__(self, settings: Mapping[str, Any]) -> None:
        """Do nothing on a call unless ``otel_enabled`` is set in ``settings``."""
        self._enabled = bool(settings.get("otel_enabled"))
        if not self._enabled:
            return
        self._active = metrics.get_meter("cb_mcp").create_up_down_counter(
            TOOL_ACTIVE.name,
            unit=TOOL_ACTIVE.unit,
            description=TOOL_ACTIVE.description,
        )

    async def on_call_tool(self, context, call_next):  # type: ignore[no-untyped-def]
        if not self._enabled:
            return await call_next(context)
        self._active.add(1)
        try:
            return await call_next(context)
        finally:
            self._active.add(-1)
