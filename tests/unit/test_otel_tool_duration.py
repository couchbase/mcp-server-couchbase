"""Tests for mcp.tool.duration (cb_mcp.otel.tool_duration)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from _all_specs import ALL_SPECS
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from cb_mcp.core.app import build_app
from cb_mcp.otel.catalog import TOOL_DURATION
from cb_mcp.otel.tool_active import ToolActiveMiddleware
from cb_mcp.otel.tool_duration import TOOL_DURATION_BUCKETS, ToolDurationMiddleware

SPEC = SimpleNamespace(
    tools=SimpleNamespace(category_tool_names={"document-kv": frozenset({"fast"})})
)


def _server(enabled=True):
    """A server with the middleware, and a reader for what it records."""
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    with patch("cb_mcp.otel.tool_duration.metrics.get_meter", provider.get_meter):
        middleware = ToolDurationMiddleware(SPEC, {"otel_enabled": enabled})
    mcp = FastMCP("t", middleware=[middleware])

    @mcp.tool
    def fast() -> str:
        return "ok"

    @mcp.tool
    def uncategorised() -> str:
        return "ok"

    @mcp.tool
    async def slow() -> str:
        await asyncio.sleep(0.05)
        return "ok"

    @mcp.tool
    def broken() -> str:
        raise ValueError("boom")

    @mcp.tool
    def error_status() -> dict:
        return {"status": "error", "error": "no query node"}

    @mcp.tool
    def success_false() -> dict:
        return {"success": False, "error": "bad statement"}

    @mcp.tool
    def success_true() -> dict:
        return {"success": True, "rows": []}

    @mcp.tool
    def status_ok() -> dict:
        return {"status": "ok"}

    return mcp, reader


def _points(reader):
    data = reader.get_metrics_data()
    if data is None:
        return []
    return [
        point
        for rm in data.resource_metrics
        for sm in rm.scope_metrics
        for metric in sm.metrics
        if metric.name == TOOL_DURATION.name
        for point in metric.data.data_points
    ]


@pytest.mark.asyncio
async def test_success_is_recorded_with_category():
    mcp, reader = _server()
    async with Client(mcp) as client:
        await client.call_tool("fast", {})
    (point,) = _points(reader)
    assert dict(point.attributes) == {
        "tool_name": "fast",
        "status": "success",
        "category": "document-kv",
    }
    assert point.count == 1
    assert tuple(point.explicit_bounds) == TOOL_DURATION_BUCKETS


@pytest.mark.asyncio
async def test_error_is_recorded_and_still_raised():
    mcp, reader = _server()
    async with Client(mcp) as client:
        with pytest.raises(ToolError):
            await client.call_tool("broken", {})
    (point,) = _points(reader)
    assert point.attributes["status"] == "error"
    assert point.attributes["tool_name"] == "broken"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "status"),
    [
        ("error_status", "error"),
        ("success_false", "error"),
        ("success_true", "success"),
        ("status_ok", "success"),
        ("fast", "success"),
    ],
)
async def test_status_follows_the_returned_result(tool, status):
    mcp, reader = _server()
    async with Client(mcp) as client:
        await client.call_tool(tool, {})
    (point,) = _points(reader)
    assert point.attributes["status"] == status


@pytest.mark.asyncio
async def test_tool_outside_every_category_has_no_category_label():
    mcp, reader = _server()
    async with Client(mcp) as client:
        await client.call_tool("uncategorised", {})
    (point,) = _points(reader)
    assert "category" not in point.attributes


@pytest.mark.asyncio
async def test_duration_covers_the_whole_call():
    mcp, reader = _server()
    async with Client(mcp) as client:
        await client.call_tool("slow", {})
    (point,) = _points(reader)
    assert point.sum >= 0.05


@pytest.mark.asyncio
async def test_calls_accumulate_per_label_set():
    mcp, reader = _server()
    async with Client(mcp) as client:
        for _ in range(3):
            await client.call_tool("fast", {})
    (point,) = _points(reader)
    assert point.count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, None])
async def test_records_nothing_when_metrics_are_off(enabled):
    mcp, reader = _server(enabled)
    async with Client(mcp) as client:
        result = await client.call_tool("fast", {})
    assert result.data == "ok"
    assert _points(reader) == []


@pytest.mark.parametrize("spec", ALL_SPECS, ids=lambda s: s.id)
def test_every_server_registers_the_metrics_middleware_once(spec):
    mcp = build_app(
        spec,
        tools=[],
        settings={"transport": "http"},
        provider_factory=MagicMock,
    )
    for cls in (ToolDurationMiddleware, ToolActiveMiddleware):
        assert len([m for m in mcp.middleware if isinstance(m, cls)]) == 1
