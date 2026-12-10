"""
Integration tests for disabling / confirming whole tool categories end-to-end.

The unit tests (tests/unit/test_tool_categories.py) cover the parser and
``prepare_tools_for_registration``. These spawn a real server with
``CB_MCP_DISABLED_TOOLS`` / ``CB_MCP_CONFIRMATION_REQUIRED_TOOLS`` set and check
what an MCP client actually sees: the tools/list response and the status tool.

Expected sets are computed against a baseline session with nothing disabled,
not against the spec, so tools the server withholds for other reasons (e.g. the
self-managed-only tools on a Capella connection) don't make these fail.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest
from conftest import create_mcp_session, ensure_list, extract_payload

from cb_mcp.tools.operational import TOOL_SET

from ._deployment import expected_on_target

CATEGORIES = TOOL_SET.category_tool_names
STATUS_TOOL = "get_server_configuration_status"


async def _list_and_status(extra_env: dict[str, str]) -> tuple[set[str], dict | None]:
    """Tool names listed by a fresh server, and its status payload if listed."""
    async with create_mcp_session(extra_env=extra_env) as session:
        response = await session.list_tools()
        names = {tool.name for tool in ensure_list(response.tools)}
        status = None
        if STATUS_TOOL in names:
            payload = extract_payload(await session.call_tool(STATUS_TOOL, {}))
            assert isinstance(payload, dict)
            status = payload["configuration"]
    return names, status


@pytest.fixture(scope="module")
def baseline_tools() -> set[str]:
    # Sync + asyncio.run so one baseline server serves the whole module
    # (asyncio_mode is strict with function-scoped loops).
    names, _ = asyncio.run(_list_and_status({"CB_MCP_DISABLED_TOOLS": ""}))
    return names


@pytest.mark.asyncio
@pytest.mark.parametrize("category", sorted(CATEGORIES))
async def test_disabling_a_category_hides_exactly_its_tools(
    category: str, baseline_tools: set[str]
) -> None:
    # On Capella the self-managed-only tools are never registered, so only the
    # category's tools that load on this deployment can be removed.
    on_target = expected_on_target(CATEGORIES[category])
    if not on_target:
        pytest.skip(f"{category} has no tools on this deployment")

    names, status = await _list_and_status({"CB_MCP_DISABLED_TOOLS": category})
    expected_removed = CATEGORIES[category] & baseline_tools
    assert expected_removed == on_target
    assert not (names & CATEGORIES[category]), (
        f"Tools from {category} still listed: {sorted(names & CATEGORIES[category])}"
    )
    assert names == baseline_tools - expected_removed

    # The status tool lives in cluster-setup-and-health, so it is gone too
    # when that category is disabled; otherwise it must report the category.
    if status is not None:
        assert expected_removed <= set(status["disabled_tools"])


@pytest.mark.asyncio
async def test_categories_and_tool_names_mix(baseline_tools: set[str]) -> None:
    names, status = await _list_and_status(
        {"CB_MCP_DISABLED_TOOLS": "document-kv,search,list_indexes"}
    )
    removed = (CATEGORIES["document-kv"] | CATEGORIES["search"]) | {"list_indexes"}
    assert names == baseline_tools - removed
    assert status is not None
    assert set(status["disabled_tools"]) >= removed & baseline_tools


@pytest.mark.asyncio
async def test_category_in_a_file(baseline_tools: set[str]) -> None:
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
        f.write(
            "# KV is out of scope for this agent\ndocument-kv\n\nquery-performance\n"
        )
    try:
        names, _ = await _list_and_status({"CB_MCP_DISABLED_TOOLS": f.name})
    finally:
        Path(f.name).unlink()

    removed = CATEGORIES["document-kv"] | CATEGORIES["query-performance"]
    assert names == baseline_tools - removed


@pytest.mark.asyncio
async def test_misspelled_category_disables_nothing_and_server_still_starts(
    baseline_tools: set[str],
) -> None:
    names, status = await _list_and_status({"CB_MCP_DISABLED_TOOLS": "document-kvv"})
    assert names == baseline_tools
    assert status is not None
    # Only deployment-withheld tools (if any) may appear; nothing from the typo.
    assert not (set(status["disabled_tools"]) & CATEGORIES["document-kv"])


@pytest.mark.asyncio
async def test_category_in_read_only_mode_drops_only_loaded_tools() -> None:
    names, status = await _list_and_status(
        {"CB_MCP_READ_ONLY_MODE": "true", "CB_MCP_DISABLED_TOOLS": "document-kv"}
    )
    assert not (names & CATEGORIES["document-kv"])
    assert status is not None
    # Write tools were never loaded, so only the KV read tools are reported.
    reported = set(status["disabled_tools"]) & CATEGORIES["document-kv"]
    assert reported == CATEGORIES["document-kv"] - TOOL_SET.write_tool_names


@pytest.mark.asyncio
async def test_confirmation_accepts_a_category(baseline_tools: set[str]) -> None:
    names, status = await _list_and_status(
        {"CB_MCP_CONFIRMATION_REQUIRED_TOOLS": "document-kv"}
    )
    # Confirmation never hides tools.
    assert names == baseline_tools
    assert status is not None
    assert set(status["confirmation_required_tools"]) == CATEGORIES["document-kv"]
