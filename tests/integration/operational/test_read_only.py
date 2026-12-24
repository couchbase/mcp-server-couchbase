"""
Integration tests verifying the server's read-only-mode behavior end-to-end.
"""

from __future__ import annotations

import contextlib

import pytest
from conftest import (
    create_mcp_session,
    direct_cluster,
    extract_payload,
    get_test_collection,
    get_test_scope,
    is_error_response,
    require_test_bucket,
)

# Write tool names that must NOT be exposed when read-only mode is on.
WRITE_TOOL_NAMES = frozenset(
    {
        "upsert_document_by_id",
        "insert_document_by_id",
        "replace_document_by_id",
        "delete_document_by_id",
        "delete_active_query",
    }
)

# Names the write-blocking test would create if read-only enforcement regressed;
# its finally-block removes them again.
LEFTOVER_DOCUMENT_IDS = ("__read_only_test_insert__", "__read_only_test_upsert__")
LEFTOVER_INDEX = "__read_only_test_idx"

# Env var override that flips the server into read-only mode for one session.
READ_ONLY_ENV = {"CB_MCP_READ_ONLY_MODE": "true"}


@pytest.mark.asyncio
async def test_read_only_mode_filters_write_tools_from_listing() -> None:
    """In read-only mode, the KV write tools must not appear in list_tools.

    This is the strongest layer of the safety guarantee — the write tools
    aren't even registered with FastMCP, so there's nothing for an LLM to
    discover and call. Unit-tested via ``prepare_tools_for_registration``
    but only locked in at the wire level here.
    """
    async with create_mcp_session(extra_env=READ_ONLY_ENV) as session:
        response = await session.list_tools()
        names = {tool.name for tool in response.tools}

        leaked = WRITE_TOOL_NAMES & names
        assert not leaked, f"Write tools leaked into read-only mode: {sorted(leaked)}"

        # Sanity: read tools must still be present.
        assert "get_buckets_in_cluster" in names
        assert "get_document_by_id" in names


@pytest.mark.asyncio
async def test_read_only_mode_blocks_dml_query_at_runtime() -> None:
    """In read-only mode, run_sql_plus_plus_query must reject DML."""
    bucket = require_test_bucket()
    scope = get_test_scope()
    collection = get_test_collection()

    async with create_mcp_session(extra_env=READ_ONLY_ENV) as session:
        response = await session.call_tool(
            "run_sql_plus_plus_query",
            arguments={
                "bucket_name": bucket,
                "scope_name": scope,
                # Predicate matches no rows so the query would be a no-op
                # even if read-only protection failed — defense in depth.
                "query": f"DELETE FROM `{collection}` WHERE META().id = '__nonexistent_for_test__'",
            },
        )

        assert is_error_response(response), (
            "DML query must fail in read-only mode. "
            f"Got non-error response: {extract_payload(response)}"
        )


@pytest.mark.asyncio
async def test_read_only_mode_blocks_dcl_grant_at_runtime() -> None:
    """In read-only mode, run_sql_plus_plus_query must reject DCL (GRANT/REVOKE).

    GRANT/REVOKE are neither DML nor DDL, so a client-side DML/DDL check would
    never flag them. The statement is sent with the Query Service ``readonly``
    option, which rejects every write class — regression guard for the reported
    read-only bypass.
    """
    bucket = require_test_bucket()
    scope = get_test_scope()

    async with create_mcp_session(extra_env=READ_ONLY_ENV) as session:
        response = await session.call_tool(
            "run_sql_plus_plus_query",
            arguments={
                "bucket_name": bucket,
                "scope_name": scope,
                # Targets a nonexistent user so the statement is harmless even if
                # the guard regressed. The message assertion below confirms the
                # server's read-only rejection was reported as a read-only block,
                # not as some other cluster-side error.
                "query": "GRANT query_select ON default TO __nonexistent_user_for_test__",
            },
        )

        assert is_error_response(response), (
            "DCL (GRANT) must fail in read-only mode. "
            f"Got non-error response: {extract_payload(response)}"
        )
        payload = str(extract_payload(response))
        assert "read-only mode" in payload, (
            "GRANT must be reported as a read-only block, not as some other "
            f"cluster-side error. Error payload: {payload}"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "statement_template",
    [
        pytest.param(
            "INSERT INTO `{collection}` (KEY, VALUE) "
            "VALUES ('__read_only_test_insert__', {{'x': 1}})",
            id="insert",
        ),
        pytest.param(
            "UPSERT INTO `{collection}` (KEY, VALUE) "
            "VALUES ('__read_only_test_upsert__', {{'x': 1}})",
            id="upsert",
        ),
        pytest.param(
            "UPDATE `{collection}` SET x = 1 "
            "WHERE META().id = '__nonexistent_for_test__'",
            id="update",
        ),
        pytest.param(
            "MERGE INTO `{collection}` AS t "
            "USING [{{'id': '__nonexistent_for_test__'}}] AS s "
            "ON META(t).id = s.id WHEN MATCHED THEN UPDATE SET t.x = 1",
            id="merge",
        ),
        pytest.param(
            "CREATE INDEX __read_only_test_idx ON `{collection}`(x)",
            id="create-index",
        ),
        pytest.param(
            "DROP INDEX `{collection}`.__nonexistent_index_for_test__",
            id="drop-index",
        ),
    ],
)
async def test_read_only_mode_blocks_write_statements_at_runtime(
    statement_template: str,
) -> None:
    """Every write class is rejected by the server and reported as a read-only block.

    Each statement targets nothing real, so it is harmless even if read-only
    enforcement regressed. The message assertion confirms the server's
    rejection (error 1000) was mapped, not that some unrelated error occurred.
    """
    bucket = require_test_bucket()
    scope = get_test_scope()
    collection = get_test_collection()

    try:
        async with create_mcp_session(extra_env=READ_ONLY_ENV) as session:
            response = await session.call_tool(
                "run_sql_plus_plus_query",
                arguments={
                    "bucket_name": bucket,
                    "scope_name": scope,
                    "query": statement_template.format(collection=collection),
                },
            )

            assert is_error_response(response), (
                f"Write must fail in read-only mode. Got: {extract_payload(response)}"
            )
            payload = str(extract_payload(response))
            assert "read-only mode" in payload, (
                f"Expected a read-only block, got: {payload}"
            )
    finally:
        # If read-only enforcement ever regressed, the INSERT, UPSERT and CREATE
        # INDEX cases would have written to the test collection and the
        # assertion above would fail before anything cleaned up. Remove those
        # leftovers through a write-capable connection (not the read-only
        # server under test), so a failure here does not poison later runs.
        with contextlib.suppress(Exception):
            cluster = direct_cluster()
            keyspace = f"`{bucket}`.`{scope}`.`{collection}`"
            cluster.query(
                f"DELETE FROM {keyspace} WHERE META().id IN "
                f"['{LEFTOVER_DOCUMENT_IDS[0]}', '{LEFTOVER_DOCUMENT_IDS[1]}']"
            ).execute()
            cluster.query(f"DROP INDEX `{LEFTOVER_INDEX}` ON {keyspace}").execute()


@pytest.mark.asyncio
async def test_read_only_mode_allows_explain_of_dml_query() -> None:
    """EXPLAIN of a DML query must pass through even in read-only mode."""
    bucket = require_test_bucket()
    scope = get_test_scope()
    collection = get_test_collection()

    async with create_mcp_session(extra_env=READ_ONLY_ENV) as session:
        response = await session.call_tool(
            "run_sql_plus_plus_query",
            arguments={
                "bucket_name": bucket,
                "scope_name": scope,
                "query": (
                    f"EXPLAIN UPDATE `{collection}` SET x = x "
                    f"WHERE META().id = '__nonexistent_for_test__'"
                ),
            },
        )

        assert not is_error_response(response), (
            "EXPLAIN should bypass the read-only check. "
            f"Error payload: {extract_payload(response)}"
        )


@pytest.mark.asyncio
async def test_read_only_mode_reflected_in_server_configuration_status() -> None:
    """The status tool must report read_only_mode=true when configured."""
    async with create_mcp_session(extra_env=READ_ONLY_ENV) as session:
        response = await session.call_tool(
            "get_server_configuration_status", arguments={}
        )
        payload = extract_payload(response)

        config = payload.get("configuration", {})
        assert config.get("read_only_mode") is True, (
            f"read_only_mode should be reported as True, got: {config}"
        )
