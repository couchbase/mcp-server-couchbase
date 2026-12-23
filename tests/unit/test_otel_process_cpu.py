"""Tests for mcp.process.cpu.percent (cb_mcp.otel.metrics.process_cpu)."""

import threading
import time
from unittest.mock import patch

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from cb_mcp.otel import provider
from cb_mcp.otel.metrics.process_cpu import register_process_cpu
from cb_mcp.otel.metrics_catalog import PROCESS_CPU_UTILIZATION


def _readings(reader):
    data = reader.get_metrics_data()
    return [
        point.value
        for rm in data.resource_metrics
        for sm in rm.scope_metrics
        for metric in sm.metrics
        if metric.name == PROCESS_CPU_UTILIZATION.name
        for point in metric.data.data_points
    ]


def test_reports_cpu_since_the_previous_reading():
    reader = InMemoryMetricReader()
    register_process_cpu(
        PROCESS_CPU_UTILIZATION,
        MeterProvider(metric_readers=[reader]).get_meter("t"),
        None,
    )
    end = time.perf_counter() + 0.3
    while time.perf_counter() < end:  # burn CPU on this thread
        pass
    (busy,) = _readings(reader)
    assert busy > 20  # most of one core, with slack for a loaded test machine
    time.sleep(0.3)
    (idle,) = _readings(reader)
    assert 0 <= idle < busy


def test_the_reading_does_not_depend_on_the_calling_thread():
    """The exporter's thread reads it, not the one that registered it."""
    reader = InMemoryMetricReader()
    register_process_cpu(
        PROCESS_CPU_UTILIZATION,
        MeterProvider(metric_readers=[reader]).get_meter("t"),
        None,
    )
    end = time.perf_counter() + 0.3
    while time.perf_counter() < end:
        pass
    seen = []
    thread = threading.Thread(target=lambda: seen.extend(_readings(reader)))
    thread.start()
    thread.join()
    assert seen and seen[0] > 20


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
    assert PROCESS_CPU_UTILIZATION.name in names
