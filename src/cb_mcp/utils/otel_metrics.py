"""OpenTelemetry metrics export.

Installs a global ``MeterProvider`` that pushes metrics over OTLP, when the
operator asks for it with the standard ``OTEL_METRICS_EXPORTER=otlp``. Until
then nothing is installed and ``opentelemetry.metrics.get_meter`` hands back a
no-op meter, so code that records a metric needs no "is it enabled" check:
instruments created before (or without) a provider are inert, and start
recording once one is set.

There are no settings of our own. The exporter is configured through the SDK's
standard environment variables (``OTEL_EXPORTER_OTLP_ENDPOINT``,
``OTEL_EXPORTER_OTLP_HEADERS``, ``OTEL_SERVICE_NAME``,
``OTEL_METRIC_EXPORT_INTERVAL``, ...), which it reads itself.

Not to be confused with :mod:`cb_mcp.utils.telemetry`, which sends Reo.dev
usage pings.

Failures here are logged and never raised: observability must not stop a
server from starting.
"""

import logging
import os
import uuid

from opentelemetry import metrics
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import SERVICE_NAME, Resource

from ..version import server_version
from .constants import LOGGER_NAMESPACE

logger = logging.getLogger(f"{LOGGER_NAMESPACE}.utils.otel_metrics")

DEFAULT_SERVICE_NAME = "couchbase-mcp-server"

#: The standard variable that selects metric exporters. Unlike the OpenTelemetry
#: specification, whose default is ``otlp``, an unset value means *off* here:
#: metrics are opt-in.
_EXPORTER_ENV = "OTEL_METRICS_EXPORTER"


def _metrics_requested() -> bool:
    """Whether ``OTEL_METRICS_EXPORTER`` asks for OTLP metrics.

    A comma-separated list, as in the specification. Only ``otlp`` is
    supported; any other exporter in the list is reported and ignored.
    """
    exporters = [
        name.strip().lower()
        for name in os.environ.get(_EXPORTER_ENV, "").split(",")
        if name.strip()
    ]
    unsupported = [name for name in exporters if name not in ("otlp", "none")]
    if unsupported:
        logger.warning(
            "%s lists %s, which this server does not support; only 'otlp' is.",
            _EXPORTER_ENV,
            ", ".join(unsupported),
        )
    return "otlp" in exporters


def start_metrics(server_id: str):  # type: ignore[no-untyped-def]
    """Install the OTLP ``MeterProvider`` and return it.

    Returns ``None`` when metrics were not asked for (see
    :func:`_metrics_requested`) or when setup failed. Setup problems are
    logged, not raised.
    """
    if not _metrics_requested():
        return None

    try:
        resource = Resource.create(
            {
                "service.version": server_version(),
                # Per process, so the workers of a --workers deployment do not
                # export colliding series.
                "service.instance.id": str(uuid.uuid4()),
                "mcp.server.id": server_id,
            }
        )
        # Resource.create() reads OTEL_SERVICE_NAME and OTEL_RESOURCE_ATTRIBUTES.
        # Only when neither names the service does it fall back to
        # "unknown_service", which is replaced with our own default.
        if str(resource.attributes.get(SERVICE_NAME, "")).startswith("unknown_service"):
            resource = resource.merge(Resource({SERVICE_NAME: DEFAULT_SERVICE_NAME}))
        provider = MeterProvider(
            resource=resource,
            metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())],
        )
        metrics.set_meter_provider(provider)
    except Exception:
        logger.error("Failed to start OpenTelemetry metrics", exc_info=True)
        return None

    logger.info("OpenTelemetry metrics enabled for server '%s'", server_id)
    return provider


def stop_metrics(provider) -> None:  # type: ignore[no-untyped-def]
    """Flush the last export and shut the provider down."""
    try:
        provider.shutdown()
    except Exception:
        logger.error("Failed to shut down OpenTelemetry metrics", exc_info=True)
