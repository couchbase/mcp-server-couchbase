"""Tests for the error-shortening wrapper and the parser-list trimming."""

import inspect

import pytest
from lark_sqlpp import parse_sqlpp

from cb_mcp.utils.constants import MAX_ERROR_MESSAGE_LENGTH
from cb_mcp.utils.error_handling import wrap_with_error_shortening


def _parse_error(query: str) -> Exception:
    with pytest.raises(Exception) as info:
        parse_sqlpp(query)
    return info.value


class TestWrapper:
    def test_long_error_shortened_and_chained(self):
        original = ValueError("x" * 5000)

        def tool():
            raise original

        with pytest.raises(RuntimeError) as info:
            wrap_with_error_shortening(tool)()
        assert len(str(info.value)) <= MAX_ERROR_MESSAGE_LENGTH
        assert info.value.__cause__ is original

    def test_parse_error_capped(self):
        def tool(query: str):
            parse_sqlpp(query)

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
