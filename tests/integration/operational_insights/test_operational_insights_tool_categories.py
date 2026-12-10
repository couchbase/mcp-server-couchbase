"""Disabling Operational Insights tool categories end-to-end.

Always spawns over stdio (like the operational read-only tests), because the
env var has to be set on the server process itself.
"""

from __future__ import annotations

import pytest
from _test_env import build_operational_insights_env
from conftest import create_session_for_subcommand, ensure_list, extract_payload

from cb_mcp.tools.operational_insights import TOOL_SET

CATEGORIES = TOOL_SET.category_tool_names


async def _list_and_status(extra_env: dict[str, str]) -> tuple[set[str], dict]:
    env = build_operational_insights_env()
    env.update(extra_env)
    async with create_session_for_subcommand("operational-insights", env) as session:
        names = {t.name for t in ensure_list((await session.list_tools()).tools)}
        payload = extract_payload(
            await session.call_tool("get_server_configuration_status", {})
        )
    assert isinstance(payload, dict)
    return names, payload["configuration"]


@pytest.mark.asyncio
@pytest.mark.parametrize("category", ["data-model-and-schema", "query-and-index"])
async def test_disabling_a_category_hides_exactly_its_tools(category: str) -> None:
    names, status = await _list_and_status({"CB_MCP_DISABLED_TOOLS": category})

    assert not (names & CATEGORIES[category])
    assert names == TOOL_SET.all_tool_names - CATEGORIES[category]
    assert set(status["disabled_tools"]) == CATEGORIES[category]


@pytest.mark.asyncio
async def test_operational_only_category_is_ignored() -> None:
    """Each server only knows its own categories; document-kv is not an OI one."""
    names, status = await _list_and_status({"CB_MCP_DISABLED_TOOLS": "document-kv"})
    assert names == TOOL_SET.all_tool_names
    assert status["disabled_tools"] == []
