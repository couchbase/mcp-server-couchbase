"""``couchbase.mcp.caller.active``: distinct OAuth callers seen in the last export interval.

Needs OAuth: without it no call carries an identity, so nothing is counted and
nothing is reported. Counts callers that made a tool call, not ones that only
listed tools or connected. Each export reports the callers seen since the
previous export and starts the next interval empty, so the window is the export
interval (``CB_MCP_OTEL_METRIC_EXPORT_INTERVAL``, 60 s by default). The count is
per process: the same user talking to two workers is counted once in each, so do
not add the workers together.
"""

import threading
from collections.abc import Iterable
from typing import TYPE_CHECKING

from fastmcp.server.middleware import Middleware
from opentelemetry.metrics import CallbackOptions, Meter, Observation

from ...audit.identity import _current_token, _token_subject

if TYPE_CHECKING:
    from ...core.spec import ServerSpec
    from ..metrics_catalog import MetricSpec


class CallerActiveMiddleware(Middleware):
    """Collects the callers seen since the last export and reports how many."""

    def __init__(self, spec: "MetricSpec", meter: Meter) -> None:
        self._callers: set[str] = set()
        self._seen_any = False
        # The exporter thread reads this while the event loop writes it.
        self._lock = threading.Lock()
        meter.create_observable_gauge(
            spec.name,
            callbacks=[self._observe],
            unit=spec.unit,
            description=spec.description,
        )

    async def on_call_tool(self, context, call_next):  # type: ignore[no-untyped-def]
        token = _current_token()
        caller = _token_subject(token) if token is not None else None
        if caller is not None:
            # Only adds; _observe clears the set at each export.
            with self._lock:
                self._callers.add(caller)
                self._seen_any = True
        return await call_next(context)

    def _observe(self, options: CallbackOptions) -> Iterable[Observation]:
        # Runs once per export, when the exporter collects. The set is cleared
        # here and nowhere else, which is what makes the window one export interval.
        with self._lock:
            if not self._seen_any:
                return
            count = len(self._callers)
            self._callers = set()
        yield Observation(count)


def register_caller_active(
    spec: "MetricSpec", meter: Meter, server: "ServerSpec | None"
) -> CallerActiveMiddleware:
    return CallerActiveMiddleware(spec, meter)
