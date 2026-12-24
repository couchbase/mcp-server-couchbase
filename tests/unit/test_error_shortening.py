"""Tests for the error-shortening wrapper and the parser-list trimming."""

import inspect
from unittest.mock import patch

import pytest
from fastmcp import Client, FastMCP

from cb_mcp.servers.operational.spec import SPEC
from cb_mcp.tool_registration import prepare_tools_for_registration
from cb_mcp.utils.constants import MAX_ERROR_MESSAGE_LENGTH
from cb_mcp.utils.error_handling import wrap_with_error_shortening


class TestWrapper:
    def test_long_error_shortened_and_chained(self):
        original = ValueError("x" * 5000)

        def tool():
            raise original

        with pytest.raises(RuntimeError) as info:
            wrap_with_error_shortening(tool)()
        assert len(str(info.value)) <= MAX_ERROR_MESSAGE_LENGTH
        assert info.value.__cause__ is original

    def test_multiline_error_capped(self):
        """A parser-style message listing hundreds of expected tokens is capped."""

        def tool(query: str):
            raise ValueError(
                "Unexpected token at line 1, column 1.\nExpected one of:\n"
                + "\n".join(f"\t* TOKEN_{n}" for n in range(500))
            )

        with pytest.raises(RuntimeError) as info:
            wrap_with_error_shortening(tool)("")
        assert len(str(info.value)) <= MAX_ERROR_MESSAGE_LENGTH

    def test_short_error_reraised_unchanged(self):
        original = KeyError("missing")

        def tool():
            raise original

        with pytest.raises(KeyError) as info:
            wrap_with_error_shortening(tool)()
        assert info.value is original

    def test_success_passthrough_and_signature(self):
        def tool(a: int, b: int = 2) -> int:
            return a + b

        wrapped = wrap_with_error_shortening(tool)
        assert wrapped(1) == 3
        assert inspect.signature(wrapped) == inspect.signature(tool)

    @pytest.mark.asyncio
    async def test_async_tool(self):
        async def tool():
            raise ValueError("y" * 5000)

        wrapped = wrap_with_error_shortening(tool)
        assert inspect.iscoroutinefunction(wrapped)
        with pytest.raises(RuntimeError) as info:
            await wrapped()
        assert len(str(info.value)) <= MAX_ERROR_MESSAGE_LENGTH


class _FakeContext:
    """Stands in for an SDK error context so no couchbase import is needed."""

    first_error_code = 3000
    first_error_message = "syntax error"


class _DumpError(Exception):
    """An exception whose ``str()`` must never be called."""

    error_context = _FakeContext()

    def __str__(self):
        raise AssertionError("str() called on an SDK-style error")


def test_sdk_error_is_not_stringified():
    def tool():
        raise _DumpError()

    with pytest.raises(RuntimeError, match="3000: syntax error"):
        wrap_with_error_shortening(tool)()


class TestFormatter:
    """A tool's own formatter (``ServerSpec.error_formatters``) decides its message."""

    def test_formatter_text_replaces_the_message_and_chains(self):
        original = ValueError("raw text with build path")

        def tool():
            raise original

        with pytest.raises(RuntimeError) as info:
            wrap_with_error_shortening(tool, formatter=lambda e: "short")()
        assert str(info.value) == "short"
        assert info.value.__cause__ is original

    def test_unchanged_text_keeps_the_original_exception(self):
        original = PermissionError("denied")

        def tool():
            raise original

        with pytest.raises(PermissionError) as info:
            wrap_with_error_shortening(tool, formatter=str)()
        assert info.value is original

    @pytest.mark.asyncio
    async def test_async_tool_uses_the_formatter(self):
        async def tool():
            raise ValueError("raw")

        with pytest.raises(RuntimeError, match=r"^short$"):
            await wrap_with_error_shortening(tool, formatter=lambda e: "short")()


@pytest.mark.asyncio
async def test_registered_tool_error_is_capped_for_the_client():
    """The wrapper is installed by registration and reaches a real MCP client."""
    tools, _, _ = prepare_tools_for_registration(
        SPEC,
        read_only_mode=True,
        disabled_tools=None,
        confirmation_required_tools=None,
    )
    tool = next(t for t in tools if t.__name__ == "get_buckets_in_cluster")
    server = FastMCP("t")
    server.tool(tool)

    with patch(
        "cb_mcp.tools.operational.server.get_cluster_connection",
        side_effect=ValueError("x" * 5000),
    ):
        async with Client(server) as client:
            result = await client.call_tool(
                "get_buckets_in_cluster", {}, raise_on_error=False
            )

    assert result.is_error
    text = result.content[0].text
    assert len(text) < MAX_ERROR_MESSAGE_LENGTH + 100
    assert "[truncated]" in text
