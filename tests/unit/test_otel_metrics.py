"""Tests for the OpenTelemetry metrics switch (cb_mcp.utils.otel_metrics).

The global meter provider can only be set once per process, so these tests
patch ``set_meter_provider`` and never touch the real global.
"""

import logging
from unittest.mock import MagicMock, patch

import pytest

from cb_mcp.utils.otel_metrics import start_metrics, stop_metrics

LOGGER = "couchbase.mcp.utils.otel_metrics"


@pytest.fixture(autouse=True)
def otlp_requested(monkeypatch):
    """Metrics are opt-in, so every test starts with OTLP asked for."""
    monkeypatch.setenv("OTEL_METRICS_EXPORTER", "otlp")


@pytest.fixture
def set_provider():
    with patch("opentelemetry.metrics.set_meter_provider") as mock:
        yield mock


def _resource_attributes(provider) -> dict:
    return dict(provider._sdk_config.resource.attributes)


@pytest.mark.parametrize("value", [None, "", "none", " NONE "])
def test_not_requested_installs_nothing(set_provider, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("OTEL_METRICS_EXPORTER")
    else:
        monkeypatch.setenv("OTEL_METRICS_EXPORTER", value)
    assert start_metrics("operational") is None
    set_provider.assert_not_called()


@pytest.mark.parametrize("value", ["otlp", "OTLP", "console,otlp", " otlp , none "])
def test_otlp_in_the_list_starts_metrics(set_provider, monkeypatch, value):
    monkeypatch.setenv("OTEL_METRICS_EXPORTER", value)
    provider = start_metrics("operational")
    try:
        assert provider is not None
    finally:
        provider.shutdown()


def test_unsupported_exporter_warns_and_installs_nothing(
    set_provider, monkeypatch, caplog
):
    monkeypatch.setenv("OTEL_METRICS_EXPORTER", "prometheus")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert start_metrics("operational") is None
    set_provider.assert_not_called()
    assert "prometheus" in caplog.text


def test_start_installs_provider_with_resource_attributes(set_provider, monkeypatch):
    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)
    provider = start_metrics("operational")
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
    first = start_metrics("operational")
    second = start_metrics("operational")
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
    provider = start_metrics("operational")
    try:
        assert _resource_attributes(provider)["service.name"] == "my-mcp"
    finally:
        provider.shutdown()


def test_setup_failure_returns_none_and_logs_error(set_provider, caplog):
    set_provider.side_effect = RuntimeError("boom")
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        assert start_metrics("operational") is None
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
