"""Tests for process.memory.usage (cb_mcp.otel.metrics.process_memory)."""

import threading
from unittest.mock import patch

import psutil
import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from cb_mcp.otel import provider
from cb_mcp.otel.metrics.process_memory import register_process_memory
from cb_mcp.otel.metrics_catalog import PROCESS_MEMORY_USAGE


def _readings(reader):
    data = reader.get_metrics_data()
    return [
        point.value
        for rm in data.resource_metrics
        for sm in rm.scope_metrics
        for metric in sm.metrics
        if metric.name == PROCESS_MEMORY_USAGE.name
        for point in metric.data.data_points
    ]


def _registered():
    reader = InMemoryMetricReader()
    register_process_memory(
        PROCESS_MEMORY_USAGE,
        MeterProvider(metric_readers=[reader]).get_meter("t"),
        None,
    )
    return reader


def test_reports_the_resident_set_size_in_bytes():
    (value,) = _readings(_registered())
    actual = psutil.Process().memory_info().rss
    assert 0.5 * actual < value < 2 * actual


def test_follows_the_process_as_it_grows():
    reader = _registered()
    (before,) = _readings(reader)
    block = bytearray(50 * 1024 * 1024)
    for i in range(0, len(block), 4096):  # touch every page so it is resident
        block[i] = 1
    (after,) = _readings(reader)
    assert after - before > 25 * 1024 * 1024
    del block


def test_the_reading_does_not_depend_on_the_calling_thread():
    reader = _registered()
    seen = []
    thread = threading.Thread(target=lambda: seen.extend(_readings(reader)))
    thread.start()
    thread.join()
    assert seen and seen[0] > 0


@pytest.mark.asyncio
async def test_start_metrics_registers_it():
    """``start_metrics`` is the one place metrics are registered."""
    reader = InMemoryMetricReader()
    with (
        patch(
            "opentelemetry.sdk.metrics.export.PeriodicExportingMetricReader",
            return_value=reader,
        ),
        patch("opentelemetry.metrics.set_meter_provider"),
    ):
        started = provider.start_metrics("operational", {"otel_enabled": True})
    names = {
        metric.name
        for rm in reader.get_metrics_data().resource_metrics
        for sm in rm.scope_metrics
        for metric in sm.metrics
    }
    provider.stop_metrics(started)
    assert PROCESS_MEMORY_USAGE.name in names
