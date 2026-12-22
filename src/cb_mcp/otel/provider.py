"""OpenTelemetry metrics export.

Installs a global ``MeterProvider`` that pushes metrics over OTLP. Until then
nothing is installed and ``opentelemetry.metrics.get_meter`` hands back a no-op
meter, so code that records a metric needs no "is it enabled" check.

The SDK reads its configuration from the standard ``OTEL_*`` environment
variables. Each ``CB_MCP_OTEL_*`` setting is one of those variables with a
``CB_MCP_`` prefix (the on/off switch ``CB_MCP_OTEL_ENABLED`` is the exception),
so a setting that is set is handed to the SDK explicitly (which beats the
environment), with a warning if the standard variable holds something else.

Metrics are off unless ``CB_MCP_OTEL_ENABLED`` is true. ``OTEL_METRICS_EXPORTER``
is not read: it belongs to the SDK's auto-configuration, which this does not use.

Not to be confused with :mod:`cb_mcp.utils.telemetry`, which sends Reo.dev
usage pings.

Failures here are logged and never raised: observability must not stop a
server from starting.
"""

import logging
import os
import uuid
from collections.abc import Mapping
from typing import Any
from unittest.mock import patch

from opentelemetry import metrics
from opentelemetry.util.re import parse_env_headers

from ..utils.constants import LOGGER_NAMESPACE
from ..version import server_version
from .metrics_catalog import METRICS

# The SDK and the exporter come with the "observability" extra. Without it the
# server still runs and the metric code stays a no-op.
try:
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
        OTLPMetricExporter,
    )
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import SERVICE_NAME, Resource
except ImportError:
    SDK_INSTALLED = False
else:
    SDK_INSTALLED = True

logger = logging.getLogger(f"{LOGGER_NAMESPACE}.otel.provider")

DEFAULT_SERVICE_NAME = "couchbase-mcp-server"


def _warn_on_clashes(settings: Mapping[str, Any]) -> None:
    """Warn for each ``otel_*`` setting whose standard variable is also set.

    ``CB_MCP_OTEL_X_Y`` is the standard ``OTEL_X_Y``, so the setting ``otel_x_y``
    names the variable once upper-cased. Values are not compared: being set in
    both places is the clash. The setting wins, because it is passed to the SDK
    explicitly, which beats the environment.
    """
    for key, value in settings.items():
        if key.startswith("otel_") and key != "otel_enabled" and value is not None:
            name = key.upper()
            if name in os.environ:
                logger.warning("CB_MCP_%s is set, so %s is ignored.", name, name)


def start_metrics(server_id: str, settings: Mapping[str, Any]):  # type: ignore[no-untyped-def]
    """Install the OTLP ``MeterProvider`` and return it.

    Returns ``None`` when ``CB_MCP_OTEL_ENABLED`` is not true or setup failed.
    Problems are logged, not raised.
    """
    if not settings.get("otel_enabled"):
        return None
    if not SDK_INSTALLED:
        logger.error(
            "CB_MCP_OTEL_ENABLED is true but the OpenTelemetry SDK is not "
            "installed, so no metrics are exported. Install the extra: "
            "pip install 'couchbase-mcp-server[observability]'"
        )
        return None
    _warn_on_clashes(settings)

    endpoint = settings.get("otel_exporter_otlp_endpoint")
    headers = settings.get("otel_exporter_otlp_headers")
    attributes = {
        "service.version": server_version(),
        # Per process, so the workers of a --workers deployment do not export
        # colliding series.
        "service.instance.id": str(uuid.uuid4()),
        "mcp.server.id": server_id,
    }
    if settings.get("otel_service_name"):
        attributes[SERVICE_NAME] = settings["otel_service_name"]

    try:
        # A None argument leaves that value to the SDK's own OTEL_* variable.
        reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(
                endpoint=f"{endpoint.rstrip('/')}/v1/metrics" if endpoint else None,
                headers=parse_env_headers(headers, liberal=True) if headers else None,
            ),
            export_interval_millis=settings.get("otel_metric_export_interval"),
            export_timeout_millis=settings.get("otel_metric_export_timeout"),
        )
        resource = Resource.create(attributes)
        # Resource.create() reads OTEL_SERVICE_NAME and OTEL_RESOURCE_ATTRIBUTES.
        # Only when nothing names the service does it fall back to
        # "unknown_service", which is replaced with our own default.
        if str(resource.attributes.get(SERVICE_NAME, "")).startswith("unknown_service"):
            resource = resource.merge(Resource({SERVICE_NAME: DEFAULT_SERVICE_NAME}))
        # The MeterProvider reads OTEL_SDK_DISABLED in its constructor and takes
        # no argument for it, so an explicit CB_MCP_OTEL_ENABLED=true hides the
        # variable for that one call. patch.dict restores the environment after,
        # even if the constructor raises.
        if os.environ.get("OTEL_SDK_DISABLED", "").strip().lower() == "true":
            logger.warning("CB_MCP_OTEL_ENABLED overrides OTEL_SDK_DISABLED=true.")
        with patch.dict(os.environ):
            os.environ.pop("OTEL_SDK_DISABLED", None)
            provider = MeterProvider(resource=resource, metric_readers=[reader])
        meter = provider.get_meter("cb_mcp")
        for metric in METRICS:
            if metric.location == "provider":
                metric.register(metric, meter, None)
        metrics.set_meter_provider(provider)
    except Exception:
        logger.error("Failed to start OpenTelemetry metrics", exc_info=True)
        return None

    # Only what the CB_MCP_OTEL_* settings gave is reported here. The rest comes
    # from the standard OTEL_* variables or the SDK's defaults.
    configured = {
        key: value
        for key, value in settings.items()
        if key.startswith("otel_") and value is not None
    }
    if headers:
        configured["otel_exporter_otlp_headers"] = "<set>"  # never the value
    logger.info(
        "OpenTelemetry metrics enabled for server '%s'; set by CB_MCP_OTEL_*: %s",
        server_id,
        configured,
    )
    return provider


def stop_metrics(provider) -> None:  # type: ignore[no-untyped-def]
    """Flush the last export and shut the provider down."""
    try:
        provider.shutdown()
    except Exception:
        logger.error("Failed to shut down OpenTelemetry metrics", exc_info=True)
