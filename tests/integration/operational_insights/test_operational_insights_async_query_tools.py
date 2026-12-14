"""Integration tests for the Server Async Request API tools, against a live
Operational Insights cluster (see conftest.py in this directory for
connection details).

Ported from the ``analytics-mcp`` prototype (branch
``DA-2027/Add-enterprise-tools``).

Each test opens its own MCP session. A query_handle carries the query itself
(the SDK's serialized handle), so it stays valid in a later session too:
``test_handle_works_in_a_new_session`` pins that.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager

import pytest
from _test_env import build_operational_insights_env
from conftest import create_session_for_subcommand, extract_payload

from .conftest import create_operational_insights_mcp_session

# Runs for several seconds on a small cluster, so it is still running when the
# next call cancels it, without the memory a single huge ARRAY_RANGE needs
# (ARRAY_RANGE(0, 12000000) runs the analytics JVM out of heap).
LONG_RUNNING_QUERY = (
    "SELECT COUNT(*) AS n "
    "FROM ARRAY_RANGE(0, 12000) AS a, ARRAY_RANGE(0, 12000) AS b "
    "WHERE (a * b) % 7 = 3"
)

# A trivial query can finish before the first poll, so readiness is polled
# rather than assumed.
POLL_ATTEMPTS = 30
POLL_INTERVAL_SECONDS = 0.5


async def _poll_until_ready(session, query_handle: str) -> dict | None:
    """Call operational_insights_get_async_query_results until it reports ready, or attempts run out.

    That tool doubles as the readiness check, so polling it IS the status
    check. Returns the ready payload (rows included) or None on timeout.
    """
    for _ in range(POLL_ATTEMPTS):
        response = await session.call_tool(
            "operational_insights_get_async_query_results",
            arguments={"query_handle": query_handle},
        )
        payload = extract_payload(response)
        assert payload["success"] is True, payload
        if payload["ready"]:
            return payload
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
    return None


async def _start_query(session, statement: str) -> str:
    """Start an async query and return its query_handle token."""
    response = await session.call_tool(
        "operational_insights_run_query_async", arguments={"statement": statement}
    )
    payload = extract_payload(response)
    assert payload["success"] is True, payload
    assert payload["query_handle"]
    return payload["query_handle"]


@pytest.mark.asyncio
async def test_async_query_full_lifecycle() -> None:
    """Start -> call results until ready, which returns the rows in one step."""
    async with create_operational_insights_mcp_session() as session:
        handle = await _start_query(session, "SELECT 1 AS one")

        payload = await _poll_until_ready(session, handle)
        assert payload is not None, "query never became ready"

        assert payload["success"] is True
        assert payload["ready"] is True
        assert payload["rows"] == [{"one": 1}]
        assert payload["row_count"] == 1
        assert payload["metadata"]["metrics"]["result_count"] == 1


@pytest.mark.asyncio
async def test_results_can_be_fetched_twice() -> None:
    """Fetching is a read, not a consume: the server keeps the buffers, so
    the same handle can be fetched again and returns identical rows."""
    async with create_operational_insights_mcp_session() as session:
        handle = await _start_query(session, "SELECT 1 AS one")
        assert await _poll_until_ready(session, handle)

        first = extract_payload(
            await session.call_tool(
                "operational_insights_get_async_query_results",
                arguments={"query_handle": handle},
            )
        )
        second = extract_payload(
            await session.call_tool(
                "operational_insights_get_async_query_results",
                arguments={"query_handle": handle},
            )
        )

        assert first["success"] is True
        assert second["success"] is True
        assert first["rows"] == second["rows"] == [{"one": 1}]


@pytest.mark.asyncio
async def test_discard_after_fetch_ends_the_lifecycle() -> None:
    """Discard is the cleanup step even after a successful fetch."""
    async with create_operational_insights_mcp_session() as session:
        handle = await _start_query(session, "SELECT 1 AS one")
        assert await _poll_until_ready(session, handle)

        await session.call_tool(
            "operational_insights_get_async_query_results",
            arguments={"query_handle": handle},
        )
        discarded = extract_payload(
            await session.call_tool(
                "operational_insights_discard_async_query_results",
                arguments={"query_handle": handle},
            )
        )
        assert discarded["success"] is True
        assert discarded["discarded"] is True

        # Only now is the query gone: the server answers 404 for it.
        after = extract_payload(
            await session.call_tool(
                "operational_insights_get_async_query_results",
                arguments={"query_handle": handle},
            )
        )
        assert after["success"] is False
        assert "no longer has this query" in after["error"]


@pytest.mark.asyncio
async def test_discard_async_query_results() -> None:
    """Ready results can be released without fetching them."""
    async with create_operational_insights_mcp_session() as session:
        handle = await _start_query(session, "SELECT 1 AS one")
        assert await _poll_until_ready(session, handle)

        response = await session.call_tool(
            "operational_insights_discard_async_query_results",
            arguments={"query_handle": handle},
        )
        payload = extract_payload(response)

        assert payload["success"] is True
        assert payload["discarded"] is True

        # Discarded: the server no longer has the query.
        response = await session.call_tool(
            "operational_insights_get_async_query_results",
            arguments={"query_handle": handle},
        )
        assert extract_payload(response)["success"] is False


@pytest.mark.asyncio
async def test_cancel_refused_for_completed_query() -> None:
    """A finished query cannot be cancelled, and saying so must not strand its
    result buffers: the token stays usable so the results can be discarded.

    The server answers a cancel for a completed query with a bare 404 and the
    SDK treats 404 as success, so without the tool's own status check this
    would report cancelled: true while the results stay allocated.
    """
    async with create_operational_insights_mcp_session() as session:
        handle = await _start_query(session, "SELECT 1 AS one")
        assert await _poll_until_ready(session, handle), "query never became ready"

        payload = extract_payload(
            await session.call_tool(
                "operational_insights_cancel_async_query",
                arguments={"query_handle": handle},
            )
        )
        assert payload["success"] is True
        assert payload["cancelled"] is False
        assert "operational_insights_discard_async_query_results" in payload["message"]

        # The token survived, so the recommended cleanup actually works.
        discarded = extract_payload(
            await session.call_tool(
                "operational_insights_discard_async_query_results",
                arguments={"query_handle": handle},
            )
        )
        assert discarded["success"] is True
        assert discarded["discarded"] is True


@pytest.mark.asyncio
async def test_cancel_running_query() -> None:
    """A query still running can be cancelled, after which its handle is unusable."""
    async with create_operational_insights_mcp_session() as session:
        handle = await _start_query(session, LONG_RUNNING_QUERY)

        payload = extract_payload(
            await session.call_tool(
                "operational_insights_cancel_async_query",
                arguments={"query_handle": handle},
            )
        )
        assert payload["success"] is True

        if payload["cancelled"]:
            # Cancelled: once the server has processed it (not necessarily by
            # the very next request), it reports the query as cancelled.
            after = None
            for _ in range(POLL_ATTEMPTS):
                after = extract_payload(
                    await session.call_tool(
                        "operational_insights_get_async_query_results",
                        arguments={"query_handle": handle},
                    )
                )
                if not after["success"]:
                    break
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
            assert after is not None
            assert after["success"] is False, after
            assert "was cancelled" in after["error"]
        else:
            # It finished before the cancel landed; clean up its buffers.
            await session.call_tool(
                "operational_insights_discard_async_query_results",
                arguments={"query_handle": handle},
            )


@pytest.mark.asyncio
async def test_unknown_handle_returns_error_envelope() -> None:
    async with create_operational_insights_mcp_session() as session:
        for tool in (
            "operational_insights_get_async_query_results",
            "operational_insights_discard_async_query_results",
            "operational_insights_cancel_async_query",
        ):
            response = await session.call_tool(
                tool, arguments={"query_handle": "not-a-real-handle"}
            )
            payload = extract_payload(response)

            assert payload["success"] is False, tool
            assert "not-a-real-handle" in payload["error"], tool


@pytest.mark.asyncio
async def test_invalid_statement_returns_error_envelope() -> None:
    async with create_operational_insights_mcp_session() as session:
        response = await session.call_tool(
            "operational_insights_run_query_async",
            arguments={"statement": "SELECT bad("},
        )
        payload = extract_payload(response)

        assert payload["success"] is False
        assert "error" in payload


@pytest.mark.asyncio
async def test_handle_works_in_a_new_session() -> None:
    """Nothing is held by the server between calls: a handle from one session
    (over stdio, a separate server process) works in the next."""
    async with create_operational_insights_mcp_session() as session:
        handle = await _start_query(session, "SELECT 1 AS one")

    async with create_operational_insights_mcp_session() as session:
        payload = await _poll_until_ready(session, handle)
        assert payload is not None, "query never became ready"
        assert payload["rows"] == [{"one": 1}]
        discarded = extract_payload(
            await session.call_tool(
                "operational_insights_discard_async_query_results",
                arguments={"query_handle": handle},
            )
        )
        assert discarded["discarded"] is True


@asynccontextmanager
async def _read_only_session():
    env = build_operational_insights_env()
    env["CB_MCP_READ_ONLY_MODE"] = "true"
    async with create_session_for_subcommand("operational-insights", env) as session:
        yield session


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.getenv("CB_MCP_TRANSPORT", "stdio").lower() != "stdio",
    reason="needs its own server process started in read-only mode",
)
async def test_read_only_mode_is_enforced_by_the_server() -> None:
    """The server, not just the client, must refuse DDL started in read-only mode.

    Guards the StartQueryOptions fix: a QueryOptions(readonly=True) passed to
    start_query reached the server as a positional parameter and the
    statement ran.
    """
    async with _read_only_session() as session:
        payload = extract_payload(
            await session.call_tool(
                "operational_insights_run_query_async",
                arguments={
                    "statement": "CREATE SCOPE Default.mcp_read_only_probe IF NOT EXISTS"
                },
            )
        )
    assert payload["success"] is False, payload
    assert "read-only" in payload["error"]
