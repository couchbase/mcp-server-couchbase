"""Tests for couchbase.mcp.caller.active (cb_mcp.otel.metrics.caller_active)."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastmcp import Client, FastMCP
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from cb_mcp.otel.metrics import caller_active
from cb_mcp.otel.metrics_catalog import CALLER_ACTIVE


def _server():
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("t")
    mcp = FastMCP(
        "t",
        middleware=[caller_active.register_caller_active(CALLER_ACTIVE, meter, None)],
    )

    @mcp.tool
    def ping() -> str:
        return "ok"

    return mcp, reader


def _value(reader):
    data = reader.get_metrics_data()
    points = [
        point
        for rm in (data.resource_metrics if data else [])
        for sm in rm.scope_metrics
        for metric in sm.metrics
        if metric.name == CALLER_ACTIVE.name
        for point in metric.data.data_points
    ]
    assert len(points) <= 1
    return points[0].value if points else None


async def _call_as(mcp, subject):
    token = None if subject is None else SimpleNamespace(subject=subject)
    with patch("cb_mcp.audit.identity._current_token", return_value=token):
        async with Client(mcp) as client:
            await client.call_tool("ping", {})


@pytest.mark.asyncio
async def test_counts_distinct_callers():
    mcp, reader = _server()
    await _call_as(mcp, "alice")
    await _call_as(mcp, "bob")
    await _call_as(mcp, "alice")
    assert _value(reader) == 2


@pytest.mark.asyncio
async def test_reports_nothing_without_oauth():
    mcp, reader = _server()
    await _call_as(mcp, None)
    assert _value(reader) is None


@pytest.mark.asyncio
async def test_each_export_reports_only_the_callers_since_the_last_one():
    mcp, reader = _server()
    await _call_as(mcp, "alice")
    await _call_as(mcp, "bob")
    assert _value(reader) == 2
    await _call_as(mcp, "bob")
    assert _value(reader) == 1  # alice was quiet this interval
    assert _value(reader) == 0  # nobody this interval: 0, not missing
