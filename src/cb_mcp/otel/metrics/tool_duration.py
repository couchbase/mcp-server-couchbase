"""``couchbase.mcp.tool.call.duration``: how long each tool call takes.

The middleware runs on the event loop before a sync tool is handed to a worker
thread, so what it measures includes the wait for a thread slot, which is what
the client experiences.

The meter is the global one, a no-op until ``start_metrics`` installs a
provider in the lifespan, so the histogram is created at build time and starts
recording once metrics are switched on.
"""

import time
from typing import TYPE_CHECKING

from fastmcp.server.middleware import Middleware
from opentelemetry.metrics import Meter

if TYPE_CHECKING:
    from ...core.spec import ServerSpec
    from ..metrics_catalog import MetricSpec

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


class ToolDurationMiddleware(Middleware):
    """Records ``couchbase.mcp.tool.call.duration`` for every tool call."""

    def __init__(self, spec: "MetricSpec", meter: Meter, server: "ServerSpec") -> None:
        # Every tool is in exactly one category.
        self._categories = {
            tool: category
            for category, names in server.tools.category_tool_names.items()
            for tool in names
        }
        self._duration = meter.create_histogram(
            spec.name,
            unit=spec.unit,
            description=spec.description,
            explicit_bucket_boundaries_advisory=TOOL_DURATION_BUCKETS,
        )

    async def on_call_tool(self, context, call_next):  # type: ignore[no-untyped-def]
        tool_name = context.message.name
        category = self._categories.get(tool_name)
        if category is None:
            # Not a tool of this server. Recording it would let a caller create
            # a new series with every made-up name.
            return await call_next(context)
        status = "error"
        start = time.perf_counter()
        try:
            result = await call_next(context)
            status = "error" if self._is_error(result) else "success"
            return result
        finally:
            self._duration.record(
                time.perf_counter() - start,
                {"tool_name": tool_name, "status": status, "category": category},
            )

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


def register_tool_duration(
    spec: "MetricSpec", meter: Meter, server: "ServerSpec | None"
) -> ToolDurationMiddleware:
    return ToolDurationMiddleware(spec, meter, server)  # type: ignore[arg-type]
