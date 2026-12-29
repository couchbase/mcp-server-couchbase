"""Tests for couchbase.mcp.thread_pool.thread.active (cb_mcp.otel.metrics.threadpool)."""

import threading
from functools import partial
from unittest.mock import patch

import anyio
import pytest
from anyio import to_thread
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from cb_mcp.otel import provider
from cb_mcp.otel.metrics.threadpool import register_threadpool
from cb_mcp.otel.metrics_catalog import THREADPOOL_ACTIVE


def _readings(reader):
    data = reader.get_metrics_data()
    return [
        point.value
        for rm in data.resource_metrics
        for sm in rm.scope_metrics
        for metric in sm.metrics
        if metric.name == THREADPOOL_ACTIVE.name
        for point in metric.data.data_points
    ]


def _registered():
    reader = InMemoryMetricReader()
    register_threadpool(
        THREADPOOL_ACTIVE, MeterProvider(metric_readers=[reader]).get_meter("t"), None
    )
    return reader


async def _wait_for(reader, value):
    for _ in range(200):
        if _readings(reader) == [value]:
            return
        await anyio.sleep(0.01)
    raise AssertionError(f"never reached {value}: {_readings(reader)}")


@pytest.mark.asyncio
async def test_counts_threads_held_by_running_calls():
    reader = _registered()
    assert _readings(reader) == [0]
    release = threading.Event()
    try:
        async with anyio.create_task_group() as group:
            for _ in range(3):
                group.start_soon(partial(to_thread.run_sync, release.wait))
            await _wait_for(reader, 3)
            release.set()
    finally:
        release.set()  # a failed wait must not leave the workers blocked
    assert _readings(reader) == [0]


@pytest.mark.asyncio
async def test_calls_waiting_for_a_thread_are_not_counted():
    reader = _registered()
    to_thread.current_default_thread_limiter().total_tokens = 2
    release = threading.Event()
    try:
        async with anyio.create_task_group() as group:
            for _ in range(5):  # three of these wait for a free thread
                group.start_soon(partial(to_thread.run_sync, release.wait))
            await _wait_for(reader, 2)
            release.set()
    finally:
        release.set()  # a failed wait must not leave the workers blocked
        to_thread.current_default_thread_limiter().total_tokens = 40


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
    assert THREADPOOL_ACTIVE.name in names
