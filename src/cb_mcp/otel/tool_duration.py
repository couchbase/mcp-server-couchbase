"""``mcp.tool.duration``: how long each tool call takes.

The middleware runs on the event loop before a sync tool is handed to a worker
thread, so what it measures includes the wait for a thread slot, which is what
the client experiences.

Instruments come from the global meter, a no-op until ``start_metrics``
installs a provider in the lifespan, so they are created at build time and start
recording once metrics are switched on.
"""

import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from fastmcp.server.middleware import Middleware
from opentelemetry import metrics

from .catalog import TOOL_DURATION

#: Bucket upper bounds in seconds, one list for every category. Edges follow the
#: 1.0 performance results: an uncontended call is ~8.5 ms p50 and ~47 ms p95,
#: and loaded calls reach 50-110 ms p50 and 150-300 ms p95. Seconds above that
#: are admin and query calls, up to the 30 s default tool timeout.
TOOL_DURATION_BUCKETS = (
    0.002,
    0.005,
    0.01,
    0.02,
    0.035,
    0.05,
    0.1,
    0.15,
    0.25,
    0.5,
    1,
    2.5,
    10,
    30,
    60,
)

if TYPE_CHECKING:
    from ..core.spec import ServerSpec


class ToolDurationMiddleware(Middleware):
    """Records ``mcp.tool.duration`` for every tool call."""

    def __init__(self, spec: "ServerSpec", settings: Mapping[str, Any]) -> None:
        """Do nothing on a call unless ``otel_enabled`` is set in ``settings``."""
        self._enabled = bool(settings.get("otel_enabled"))
        if not self._enabled:
            return
        # Every tool is in exactly one category.
        self._categories = {
            tool: category
            for category, names in spec.tools.category_tool_names.items()
            for tool in names
        }
        meter = metrics.get_meter("cb_mcp")
        self._duration = meter.create_histogram(
            TOOL_DURATION.name,
            unit=TOOL_DURATION.unit,
            description=TOOL_DURATION.description,
            explicit_bucket_boundaries_advisory=TOOL_DURATION_BUCKETS,
        )

    async def on_call_tool(self, context, call_next):  # type: ignore[no-untyped-def]
        if not self._enabled:
            return await call_next(context)
        tool_name = context.message.name
        status = "error"
        start = time.perf_counter()
        try:
            result = await call_next(context)
            status = "error" if self._is_error(result) else "success"
            return result
        finally:
            attributes = {"tool_name": tool_name, "status": status}
            category = self._categories.get(tool_name)
            if category:
                attributes["category"] = category
            self._duration.record(time.perf_counter() - start, attributes)

    @staticmethod
    def _is_error(result) -> bool:  # type: ignore[no-untyped-def]
        """Whether a returned result reports a failure.

        A tool can fail by raising, which never reaches here, or by returning
        ``{"status": "error", ...}`` or ``{"success": False, ...}``.
        """
        content = getattr(result, "structured_content", None)
        return isinstance(content, dict) and (
            content.get("status") == "error" or content.get("success") is False
        )
