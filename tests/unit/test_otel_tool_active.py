"""Tests for mcp.tool.active (cb_mcp.otel.tool_active)."""

import asyncio
from unittest.mock import patch

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from cb_mcp.otel.catalog import TOOL_ACTIVE
from cb_mcp.otel.tool_active import ToolActiveMiddleware


def _server(enabled=True):
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    with patch("cb_mcp.otel.tool_active.metrics.get_meter", provider.get_meter):
        middleware = ToolActiveMiddleware({"otel_enabled": enabled})
    mcp = FastMCP("t", middleware=[middleware])
    release = asyncio.Event()

    @mcp.tool
    async def hold() -> str:
        await release.wait()
        return "ok"

    @mcp.tool
    def broken() -> str:
        raise ValueError("boom")

    return mcp, reader, release


def _value(reader):
    data = reader.get_metrics_data()
    if data is None:
        return None
    points = [
        point
        for rm in data.resource_metrics
        for sm in rm.scope_metrics
        for metric in sm.metrics
        if metric.name == TOOL_ACTIVE.name
        for point in metric.data.data_points
    ]
    assert len(points) <= 1
    return points[0].value if points else None


async def _wait_for(reader, value):
    for _ in range(200):
        if _value(reader) == value:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"mcp.tool.active never reached {value}: {_value(reader)}")


@pytest.mark.asyncio
async def test_counts_calls_in_flight_and_returns_to_zero():
    mcp, reader, release = _server()
    async with Client(mcp) as client:
        calls = [asyncio.create_task(client.call_tool("hold", {})) for _ in range(3)]
        await _wait_for(reader, 3)
        release.set()
        await asyncio.gather(*calls)
    assert _value(reader) == 0


@pytest.mark.asyncio
async def test_an_error_gives_the_slot_back():
    mcp, reader, _ = _server()
    async with Client(mcp) as client:
        with pytest.raises(ToolError):
            await client.call_tool("broken", {})
    assert _value(reader) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, None])
async def test_records_nothing_when_metrics_are_off(enabled):
    mcp, reader, release = _server(enabled)
    release.set()
    async with Client(mcp) as client:
        await client.call_tool("hold", {})
    assert _value(reader) is None
