"""Tests for the OpenTelemetry metrics switch (cb_mcp.otel.provider).

The global meter provider can only be set once per process, so these tests
patch ``set_meter_provider`` and never touch the real global.
"""

import gzip
import logging
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner
from opentelemetry.sdk.metrics.export import (
    PeriodicExportingMetricReader,
)

from cb_mcp.core.cli.options import otel_options
from cb_mcp.otel import provider
from cb_mcp.otel.provider import stop_metrics

LOGGER = "couchbase.mcp.otel.provider"

#: Every standard variable the code reads, cleared before each test so that a
#: developer's own environment cannot change the outcome.
_STANDARD_VARIABLES = (
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_EXPORTER_OTLP_METRICS_HEADERS",
    "OTEL_SERVICE_NAME",
    "OTEL_RESOURCE_ATTRIBUTES",
    "OTEL_METRIC_EXPORT_INTERVAL",
    "OTEL_METRIC_EXPORT_TIMEOUT",
    "OTEL_SDK_DISABLED",
    "OTEL_EXPORTER_OTLP_COMPRESSION",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
)


def start_metrics(server_id="operational", **settings):
    """``start_metrics`` with the MCP settings given as keyword arguments.

    Metrics are enabled unless a test says otherwise.
    """
    settings.setdefault("otel_enabled", True)
    return provider.start_metrics(server_id, settings)


@pytest.fixture(autouse=True)
def otlp_requested():
    """Isolate the environment from the developer's own OTEL_* variables.

    ``start_metrics`` writes the MCP settings into ``os.environ``, so the whole
    environment is restored afterwards.
    """
    with patch.dict(os.environ):
        for name in _STANDARD_VARIABLES:
            os.environ.pop(name, None)
        yield


@pytest.fixture(autouse=True)
def no_registered_metrics():
    """These tests are about configuration. A real provider with a metric to
    export would try to send it to an unreachable collector when it shuts down."""
    with patch.object(provider, "METRICS", ()):
        yield


@pytest.fixture
def set_provider():
    with patch("opentelemetry.metrics.set_meter_provider") as mock:
        yield mock


def _resource_attributes(provider) -> dict:
    return dict(provider._sdk_config.resource.attributes)


class _Receiver:
    """A throwaway OTLP/HTTP endpoint that records what reaches the wire."""

    def __init__(self):
        self.requests = []
        received = self.requests

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                received.append((self.path, dict(self.headers), body))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def receiver():
    server = _Receiver()
    yield server
    server.close()


def _export_one_metric(provider) -> None:
    provider.get_meter("test").create_counter("test.counter").add(1)
    provider.force_flush()


def test_a_missing_sdk_is_logged_and_nothing_starts(set_provider, caplog):
    """Without the "observability" extra, enabling metrics logs how to fix it."""
    with (
        patch.dict(sys.modules, {"opentelemetry.sdk.metrics": None}),
        caplog.at_level(logging.ERROR, logger=LOGGER),
    ):
        assert start_metrics(otel_enabled=True) is None
    set_provider.assert_not_called()
    assert "couchbase-mcp-server[observability]" in caplog.text


@pytest.mark.parametrize("enabled", [None, False])
def test_not_enabled_installs_nothing(set_provider, enabled):
    assert start_metrics(otel_enabled=enabled) is None
    set_provider.assert_not_called()


def test_the_standard_exporter_variable_is_not_read(set_provider, monkeypatch):
    monkeypatch.setenv("OTEL_METRICS_EXPORTER", "otlp")
    assert start_metrics(otel_enabled=None) is None
    monkeypatch.setenv("OTEL_METRICS_EXPORTER", "none")
    provider = start_metrics(otel_enabled=True)
    provider.shutdown()
    assert provider is not None


def test_start_installs_provider_with_resource_attributes(set_provider, monkeypatch):
    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)
    provider = start_metrics()
    try:
        assert provider is not None
        set_provider.assert_called_once_with(provider)
        attrs = _resource_attributes(provider)
        assert attrs["service.name"] == "couchbase-mcp-server"
        assert attrs["mcp.server.id"] == "operational"
        assert attrs["service.version"]
        assert attrs["service.instance.id"]
    finally:
        provider.shutdown()


def test_instance_id_differs_per_start(set_provider):
    first = start_metrics()
    second = start_metrics()
    try:
        assert (
            _resource_attributes(first)["service.instance.id"]
            != _resource_attributes(second)["service.instance.id"]
        )
    finally:
        first.shutdown()
        second.shutdown()


def test_otel_service_name_env_overrides_default(set_provider, monkeypatch):
    monkeypatch.setenv("OTEL_SERVICE_NAME", "my-mcp")
    provider = start_metrics()
    try:
        assert _resource_attributes(provider)["service.name"] == "my-mcp"
    finally:
        provider.shutdown()


def test_setup_failure_returns_none_and_logs_error(set_provider, caplog):
    set_provider.side_effect = RuntimeError("boom")
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        assert start_metrics() is None
    assert "Failed to start OpenTelemetry metrics" in caplog.text


def test_stop_shuts_the_provider_down():
    provider = MagicMock()
    stop_metrics(provider)
    provider.shutdown.assert_called_once_with()


def test_stop_swallows_shutdown_errors(caplog):
    provider = MagicMock()
    provider.shutdown.side_effect = RuntimeError("boom")
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        stop_metrics(provider)
    assert "Failed to shut down" in caplog.text


# --- Enabling ----------------------------------------------------------------


def test_enabled_true_overrides_sdk_disabled(
    set_provider, receiver, monkeypatch, caplog
):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", receiver.url)
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        provider = start_metrics(otel_enabled=True)
    try:
        _export_one_metric(provider)
    finally:
        provider.shutdown()
    assert receiver.requests, "the MCP flag should have outranked OTEL_SDK_DISABLED"
    assert "CB_MCP_OTEL_ENABLED overrides OTEL_SDK_DISABLED=true" in caplog.text


# --- Standard variables ------------------------------------------------------


def test_standard_generic_endpoint_and_headers_reach_the_wire(
    set_provider, receiver, monkeypatch
):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", receiver.url)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "x-api-key=secret-1")
    provider = start_metrics()
    try:
        _export_one_metric(provider)
    finally:
        provider.shutdown()
    path, headers, _ = receiver.requests[0]
    assert path == "/v1/metrics"
    assert headers["x-api-key"] == "secret-1"


def test_standard_metrics_specific_variables_reach_the_wire(
    set_provider, receiver, monkeypatch
):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", f"{receiver.url}/m")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_HEADERS", "x-api-key=secret-2")
    provider = start_metrics()
    try:
        _export_one_metric(provider)
    finally:
        provider.shutdown()
    path, headers, _ = receiver.requests[0]
    assert path == "/m"
    assert headers["x-api-key"] == "secret-2"


def test_gzip_compression_reaches_the_wire(set_provider, receiver, monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", receiver.url)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_COMPRESSION", "gzip")
    provider = start_metrics()
    try:
        _export_one_metric(provider)
    finally:
        provider.shutdown()
    _, headers, body = receiver.requests[0]
    assert headers["Content-Encoding"] == "gzip"
    assert b"test.counter" in gzip.decompress(body)


def test_standard_service_name_and_resource_attributes_reach_the_wire(
    set_provider, receiver, monkeypatch
):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", receiver.url)
    monkeypatch.setenv("OTEL_SERVICE_NAME", "my-mcp")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "deployment.environment=qa")
    provider = start_metrics()
    try:
        _export_one_metric(provider)
    finally:
        provider.shutdown()
    body = receiver.requests[0][2]
    assert b"my-mcp" in body
    assert b"deployment.environment" in body


def test_protocol_variable_is_ignored(set_provider, receiver, monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", receiver.url)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")
    provider = start_metrics()
    try:
        _export_one_metric(provider)
    finally:
        provider.shutdown()
    assert receiver.requests[0][0] == "/v1/metrics"


def test_standard_export_interval_is_honoured(set_provider, receiver, monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", receiver.url)
    monkeypatch.setenv("OTEL_METRIC_EXPORT_INTERVAL", "200")
    provider = start_metrics()
    try:
        provider.get_meter("test").create_counter("test.counter").add(1)
        _wait_for(lambda: receiver.requests)  # no force_flush: periodic only
    finally:
        provider.shutdown()
    assert receiver.requests


def _wait_for(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.05)


def _reader_of(start):
    """Run ``start()`` and return (provider, the reader it built)."""
    created = []

    def capture(*args, **kwargs):
        reader = PeriodicExportingMetricReader(*args, **kwargs)
        created.append(reader)
        return reader

    with patch(
        "opentelemetry.sdk.metrics.export.PeriodicExportingMetricReader", capture
    ):
        provider = start()
    return provider, created[0]


def test_standard_export_interval_and_timeout_reach_the_reader(
    set_provider, monkeypatch
):
    monkeypatch.setenv("OTEL_METRIC_EXPORT_INTERVAL", "1234")
    monkeypatch.setenv("OTEL_METRIC_EXPORT_TIMEOUT", "567")
    provider, reader = _reader_of(start_metrics)
    provider.shutdown()
    assert reader._export_interval_millis == 1234
    assert reader._export_timeout_millis == 567


# --- MCP settings override the standard variables ---------------------------


def test_mcp_endpoint_and_headers_beat_the_standard_ones(
    set_provider, receiver, monkeypatch
):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "x-api-key=from-env")
    provider = start_metrics(
        otel_exporter_otlp_endpoint=f"{receiver.url}/",
        otel_exporter_otlp_headers="x-api-key=from-mcp, x-team = a%20b",
    )
    try:
        _export_one_metric(provider)
    finally:
        provider.shutdown()
    path, headers, _ = receiver.requests[0]
    assert path == "/v1/metrics"
    assert headers["x-api-key"] == "from-mcp"
    assert headers["x-team"] == "a b"


def test_mcp_endpoint_beats_the_metrics_specific_standard_endpoint(
    set_provider, receiver, monkeypatch
):
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "http://127.0.0.1:1/elsewhere"
    )
    provider = start_metrics(otel_exporter_otlp_endpoint=receiver.url)
    try:
        _export_one_metric(provider)
    finally:
        provider.shutdown()
    assert receiver.requests[0][0] == "/v1/metrics"


def test_mcp_settings_alone_work_without_any_standard_variable(
    set_provider, receiver, monkeypatch
):
    provider = start_metrics(
        otel_enabled=True,
        otel_exporter_otlp_endpoint=receiver.url,
        otel_exporter_otlp_headers="x-api-key=k",
    )
    try:
        _export_one_metric(provider)
    finally:
        provider.shutdown()
    assert receiver.requests[0][1]["x-api-key"] == "k"


def test_mcp_service_name_beats_the_standard_one(set_provider, receiver, monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", receiver.url)
    monkeypatch.setenv("OTEL_SERVICE_NAME", "from-env")
    provider = start_metrics(otel_service_name="from-mcp")
    try:
        assert _resource_attributes(provider)["service.name"] == "from-mcp"
    finally:
        provider.shutdown()


def test_mcp_interval_and_timeout_beat_the_standard_ones(set_provider, monkeypatch):
    monkeypatch.setenv("OTEL_METRIC_EXPORT_INTERVAL", "1234")
    monkeypatch.setenv("OTEL_METRIC_EXPORT_TIMEOUT", "567")
    provider, reader = _reader_of(
        lambda: start_metrics(
            otel_metric_export_interval=2000, otel_metric_export_timeout=1500
        )
    )
    provider.shutdown()
    assert reader._export_interval_millis == 2000
    assert reader._export_timeout_millis == 1500


def test_unset_mcp_settings_leave_the_standard_variables_alone(
    set_provider, monkeypatch, caplog
):
    monkeypatch.setenv("OTEL_METRIC_EXPORT_INTERVAL", "1234")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "from-env")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        provider, reader = _reader_of(
            lambda: start_metrics(
                otel_service_name=None,
                otel_metric_export_interval=None,
            )
        )
    try:
        assert reader._export_interval_millis == 1234
        assert _resource_attributes(provider)["service.name"] == "from-env"
    finally:
        provider.shutdown()
    assert caplog.text == ""


# --- Warnings ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("setting", "mcp_value", "variable", "env_value", "mcp_name"),
    [
        (
            "otel_exporter_otlp_endpoint",
            "http://mcp:4318",
            "OTEL_EXPORTER_OTLP_ENDPOINT",
            "http://env:4318",
            "CB_MCP_OTEL_EXPORTER_OTLP_ENDPOINT",
        ),
        (
            "otel_service_name",
            "mcp-name",
            "OTEL_SERVICE_NAME",
            "env-name",
            "CB_MCP_OTEL_SERVICE_NAME",
        ),
        (
            "otel_metric_export_interval",
            2000,
            "OTEL_METRIC_EXPORT_INTERVAL",
            "3000",
            "CB_MCP_OTEL_METRIC_EXPORT_INTERVAL",
        ),
        (
            "otel_metric_export_timeout",
            2000,
            "OTEL_METRIC_EXPORT_TIMEOUT",
            "3000",
            "CB_MCP_OTEL_METRIC_EXPORT_TIMEOUT",
        ),
    ],
)
def test_clash_warns_naming_both_variables(
    set_provider, monkeypatch, caplog, setting, mcp_value, variable, env_value, mcp_name
):
    monkeypatch.setenv(variable, env_value)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        provider = start_metrics(**{setting: mcp_value})
    provider.shutdown()
    assert f"{mcp_name} is set, so {variable} is ignored" in caplog.text


def test_same_value_in_both_places_still_warns(set_provider, monkeypatch, caplog):
    monkeypatch.setenv("OTEL_SERVICE_NAME", "same")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        provider = start_metrics(otel_service_name="same")
    provider.shutdown()
    assert "CB_MCP_OTEL_SERVICE_NAME is set, so OTEL_SERVICE_NAME is ignored" in (
        caplog.text
    )


def test_headers_clash_warns_without_printing_any_value(
    set_provider, monkeypatch, caplog
):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "authorization=Bearer env-secret")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        provider = start_metrics(
            otel_exporter_otlp_headers="authorization=Bearer mcp-secret"
        )
    provider.shutdown()
    assert "CB_MCP_OTEL_EXPORTER_OTLP_HEADERS is set" in caplog.text
    assert "env-secret" not in caplog.text
    assert "mcp-secret" not in caplog.text
    assert "authorization" not in caplog.text


# --- Startup log -------------------------------------------------------------


def test_startup_log_reports_the_settings_without_header_values(set_provider, caplog):
    with caplog.at_level(logging.INFO, logger=LOGGER):
        provider = start_metrics(
            otel_metric_export_timeout=2000,
            otel_exporter_otlp_headers="authorization=Bearer s3cr3t",
        )
    provider.shutdown()
    assert "'otel_metric_export_timeout': 2000" in caplog.text
    assert "'otel_exporter_otlp_headers_configured': True" in caplog.text
    assert "s3cr3t" not in caplog.text


def test_startup_log_does_not_report_environment_values(
    set_provider, monkeypatch, caplog
):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        provider = start_metrics()
    provider.shutdown()
    assert "metrics enabled" in caplog.text
    assert "collector" not in caplog.text


def test_the_environment_is_left_untouched(set_provider, monkeypatch):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "from-env")
    before = dict(os.environ)
    provider = start_metrics(
        otel_exporter_otlp_endpoint="http://mcp:4318",
        otel_exporter_otlp_headers="x-api-key=k",
        otel_service_name="from-mcp",
        otel_metric_export_interval=2000,
        otel_metric_export_timeout=1000,
    )
    provider.shutdown()
    assert dict(os.environ) == before


def test_metrics_are_off_by_default():
    """The CLI default for ``--otel-enabled`` is off, with nothing set."""
    seen = {}

    @otel_options
    @click.command()
    def probe(**params):
        seen.update(params)

    result = CliRunner().invoke(probe, [], env={"CB_MCP_OTEL_ENABLED": ""})
    assert result.exit_code == 0, result.output
    assert seen["otel_enabled"] is False
    assert all(v is None for k, v in seen.items() if k != "otel_enabled")


@pytest.mark.parametrize(
    ("setting", "value", "variable"),
    [
        (
            "otel_exporter_otlp_endpoint",
            "http://collector:4318",
            "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        ),
        (
            "otel_exporter_otlp_headers",
            "x-api-key=k",
            "OTEL_EXPORTER_OTLP_METRICS_HEADERS",
        ),
    ],
)
def test_metrics_only_variable_clash_warns(
    set_provider, monkeypatch, caplog, setting, value, variable
):
    monkeypatch.setenv(variable, "something-else")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        provider = start_metrics(**{setting: value})
    provider.shutdown()
    assert f"{setting.upper()} is set, so {variable} is ignored" in caplog.text


def test_only_otel_sdk_disabled_is_touched_and_it_is_put_back(
    set_provider, monkeypatch
):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("UNRELATED_SETTING", "kept")
    provider = start_metrics()
    provider.shutdown()
    assert os.environ["OTEL_SDK_DISABLED"] == "true"
    assert os.environ["UNRELATED_SETTING"] == "kept"


def test_a_failed_start_shuts_the_reader_down(set_provider, caplog):
    """A reader that was built keeps an export thread running until it is shut down."""
    built = []

    def capture(*args, **kwargs):
        reader = PeriodicExportingMetricReader(*args, **kwargs)
        built.append(reader)
        return reader

    with (
        patch(
            "opentelemetry.sdk.metrics.export.PeriodicExportingMetricReader", capture
        ),
        patch(
            "opentelemetry.sdk.metrics.MeterProvider.get_meter",
            side_effect=RuntimeError,
        ),
        caplog.at_level(logging.ERROR, logger=LOGGER),
    ):
        assert start_metrics() is None
    (reader,) = built
    assert reader._shutdown
    set_provider.assert_not_called()
