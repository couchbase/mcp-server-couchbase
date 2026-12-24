"""``couchbase.mcp.tool.call.active``: how many tool calls are running right now.

Counted in a middleware, so a call waiting for a worker thread counts as running,
which is how load looks to a client.
"""

from typing import TYPE_CHECKING

from fastmcp.server.middleware import Middleware
from opentelemetry.metrics import Meter

if TYPE_CHECKING:
    from ...core.spec import ServerSpec
    from ..metrics_catalog import MetricSpec


class ToolActiveMiddleware(Middleware):
    """Keeps ``couchbase.mcp.tool.call.active`` equal to the number of calls in flight."""

    def __init__(self, spec: "MetricSpec", meter: Meter) -> None:
        self._active = meter.create_up_down_counter(
            spec.name, unit=spec.unit, description=spec.description
        )

    async def on_call_tool(self, context, call_next):  # type: ignore[no-untyped-def]
        self._active.add(1)
        try:
            return await call_next(context)
        finally:
            self._active.add(-1)


def register_tool_active(
    spec: "MetricSpec", meter: Meter, server: "ServerSpec | None"
) -> ToolActiveMiddleware:
    return ToolActiveMiddleware(spec, meter)
