"""OpenTelemetry metrics for the Couchbase MCP Server.

Metrics are exported over OTLP and are off unless ``CB_MCP_OTEL_ENABLED`` is
true. Until a provider is installed, ``opentelemetry.metrics.get_meter`` hands
back a no-op meter, so code that records a metric needs no "is it enabled"
check.

Every metric is described once, in :mod:`~cb_mcp.otel.catalog`: its name, kind,
unit, labels, what it captures and which code records it. The implementation of
each metric lives in the module named there.

Layout:

* :mod:`~cb_mcp.otel.catalog` — the list of metrics, one :class:`MetricSpec` each
* :mod:`~cb_mcp.otel.provider` — starts and stops the OTLP ``MeterProvider``

Not to be confused with :mod:`cb_mcp.utils.telemetry`, which sends Reo.dev
usage pings.
"""

from .catalog import METRICS, MetricSpec
from .provider import start_metrics, stop_metrics

__all__ = ["METRICS", "MetricSpec", "start_metrics", "stop_metrics"]
