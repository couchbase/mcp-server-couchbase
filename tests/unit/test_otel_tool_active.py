"""Tests for couchbase.mcp.tool.call.active (cb_mcp.otel.metrics.tool_active)."""

import asyncio

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from opentelemetry.metrics import NoOpMeter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from cb_mcp.otel.metrics.tool_active import register_tool_active
from cb_mcp.otel.metrics_catalog import TOOL_ACTIVE


def _server(meter=None):
    reader = InMemoryMetricReader()
    meter = meter or MeterProvider(metric_readers=[reader]).get_meter("t")
    mcp = FastMCP("t", middleware=[register_tool_active(TOOL_ACTIVE, meter, None)])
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
    raise AssertionError(
        f"couchbase.mcp.tool.call.active never reached {value}: {_value(reader)}"
    )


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
async def test_works_with_no_provider_installed():
    """Metrics off: the global meter is a no-op and the call is unaffected."""
    mcp, reader, release = _server(NoOpMeter("t"))
    release.set()
    async with Client(mcp) as client:
        result = await client.call_tool("hold", {})
    assert result.data == "ok"
    assert _value(reader) is None
