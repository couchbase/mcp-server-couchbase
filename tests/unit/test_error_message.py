"""SDK exceptions must reach the client as a short message, never a driver dump.

``str()`` of a Couchbase SDK exception embeds the statement, the bound
parameters (the whole embedding for vector tools) and node addresses. See
DA-2333 / DA-2337.
"""

from unittest.mock import MagicMock, patch

import pytest
from couchbase.exceptions import (
    AuthenticationException,
    HTTPErrorContext,
    InternalServerFailureException,
    QueryErrorContext,
    UnAmbiguousTimeoutException,
)

from cb_mcp.tools.operational.query import run_cluster_query, run_sql_plus_plus_query
from cb_mcp.tools.operational.server import get_scopes_and_collections_in_bucket
from cb_mcp.utils.constants import MAX_ERROR_MESSAGE_LENGTH
from cb_mcp.utils.error_handling import wrap_with_error_shortening
from cb_mcp.utils.responses import error_message, tool_error

VECTOR = str([0.0123456789] * 1536)
SERVER_MSG = (
    "Invalid parameter (query vector) specified for vector search function: "
    "number of dimension (3072) does not match index vector dimension (1536)"
)


def _query_error(exc_cls=InternalServerFailureException, code=5430, msg=SERVER_MSG):
    context = QueryErrorContext(
        context_type="QueryErrorContext",
        first_error_code=code,
        first_error_message=msg,
        statement="SELECT APPROX_VECTOR_DISTANCE(embedding, $query_vector) ...",
        parameters='{"$query_vector":' + VECTOR + "}",
        last_dispatched_to="10.0.0.1:8093",
    )
    return exc_cls(message="Streaming operation failed", context=context)


class TestErrorMessage:
    def test_sdk_error_reduced_to_server_code_and_message(self) -> None:
        assert error_message(_query_error()) == f"5430: {SERVER_MSG}"

    def test_auth_error_keeps_role_hint(self) -> None:
        msg = "User does not have credentials. Add role query_system_catalog"
        result = error_message(_query_error(AuthenticationException, 13014, msg))
        assert result == f"13014: {msg}"

    def test_dump_details_never_leak(self) -> None:
        result = error_message(_query_error())
        for leaked in ("0.0123456789", "$query_vector", "10.0.0.1", "SELECT"):
            assert leaked not in result
        assert len(result) < 300

    def test_sdk_error_without_server_detail_is_str_capped(self) -> None:
        err = UnAmbiguousTimeoutException(message="timed out")
        assert error_message(err) == str(err)[:MAX_ERROR_MESSAGE_LENGTH]

    def test_plain_exceptions_and_strings_unchanged(self) -> None:
        assert error_message(ValueError("bad input")) == "bad input"
        assert error_message("plain text") == "plain text"

    def test_oversized_non_sdk_error_is_truncated(self) -> None:
        result = error_message(RuntimeError("x" * 50_000))
        assert result.startswith("x" * 100)
        assert result.endswith("... [truncated]")
        assert len(result) == MAX_ERROR_MESSAGE_LENGTH

    def test_oversized_server_message_is_truncated(self) -> None:
        result = error_message(_query_error(msg="y" * 5_000))
        assert len(result) == MAX_ERROR_MESSAGE_LENGTH

    def test_tool_error_envelope_is_condensed(self) -> None:
        envelope = tool_error(_query_error(), index_name="idx")
        assert envelope == {
            "success": False,
            "error": f"5430: {SERVER_MSG}",
            "index_name": "idx",
        }


SCOPES_PATH = "/pools/default/buckets/travel-sample/scopes"
MISSING_PERMISSION = "cluster.collection[travel-sample:.:.].collections!read"
FORBIDDEN_BODY = (
    '{"message":"Forbidden. User needs the following permissions",'
    f'"permissions":["{MISSING_PERMISSION}"]}}'
)


def _http_error(status=403, body=FORBIDDEN_BODY, path=SCOPES_PATH):
    """The SDK's error for a refused management request, as Couchbase 8.5 returns it."""
    context = HTTPErrorContext(
        client_context_id="92e45c-fcd7",
        method="GET",
        path=path,
        http_status=status,
        http_body=body,
    )
    return InternalServerFailureException(message="Operation failed", context=context)


class TestForbiddenNamesTheMissingPermission:
    """A 403 from a management endpoint must say which permission is missing,
    not ``InternalServerFailureException: Operation failed`` plus a driver dump."""

    def test_names_the_missing_permission(self) -> None:
        result = error_message(_http_error())
        assert result.startswith("Permission denied (HTTP 403).")
        assert MISSING_PERMISSION in result
        assert "Forbidden. User needs the following permissions" in result

    def test_dump_details_never_leak(self) -> None:
        result = error_message(_http_error())
        for leaked in ("InternalServerFailureException", "92e45c", "C Source"):
            assert leaked not in result

    def test_several_permissions_are_all_listed(self) -> None:
        body = '{"message":"Forbidden","permissions":["a!read","b!write"]}'
        assert error_message(_http_error(body=body)).endswith(
            "Forbidden: a!read, b!write"
        )

    def test_non_json_body_is_passed_through(self) -> None:
        result = error_message(_http_error(body="Forbidden"))
        assert result.endswith("this tool needs. Forbidden")

    def test_empty_body_names_the_path(self) -> None:
        result = error_message(_http_error(body=""))
        assert SCOPES_PATH in result

    def test_other_http_statuses_are_unchanged(self) -> None:
        err = _http_error(status=500, body='{"message":"boom"}')
        assert error_message(err) == str(err)[:MAX_ERROR_MESSAGE_LENGTH]

    def test_query_error_code_still_wins(self) -> None:
        msg = "User does not have credentials. Add role query_select"
        result = error_message(_query_error(AuthenticationException, 13014, msg))
        assert result == f"13014: {msg}"

    def test_tool_error_envelope(self) -> None:
        envelope = tool_error(_http_error(), scope_name="s")
        assert envelope["success"] is False
        assert MISSING_PERMISSION in envelope["error"]

    def test_scope_listing_tool_reports_the_permission(self) -> None:
        """The path the user hit: get_scopes_and_collections_in_bucket raises the
        SDK error and the registration wrapper turns it into the readable one."""
        bucket = MagicMock()
        bucket.collections.return_value.get_all_scopes.side_effect = _http_error()
        tool = wrap_with_error_shortening(get_scopes_and_collections_in_bucket)
        with (
            patch(
                "cb_mcp.tools.operational.server.get_cluster_connection",
                return_value=MagicMock(),
            ),
            patch(
                "cb_mcp.tools.operational.server.connect_to_bucket",
                return_value=bucket,
            ),
            pytest.raises(RuntimeError) as exc_info,
        ):
            tool(MagicMock(), "travel-sample")
        assert MISSING_PERMISSION in str(exc_info.value)
        assert isinstance(exc_info.value.__cause__, InternalServerFailureException)


class TestQueryHelpersRaiseShortError:
    """Raising paths (query health tools) are stringified by the framework."""

    def test_run_cluster_query_raises_short_message(self) -> None:
        cluster = MagicMock()
        cluster.query.side_effect = _query_error()
        with (
            patch(
                "cb_mcp.tools.operational.query.get_cluster_connection",
                return_value=cluster,
            ),
            pytest.raises(RuntimeError) as exc_info,
        ):
            run_cluster_query(MagicMock(), "SELECT 1")
        assert str(exc_info.value) == f"5430: {SERVER_MSG}"
        assert isinstance(exc_info.value.__cause__, InternalServerFailureException)

    def test_run_sql_plus_plus_query_raises_short_message(self) -> None:
        scope = MagicMock()
        scope.query.side_effect = _query_error()
        bucket = MagicMock()
        bucket.scope.return_value = scope
        with (
            patch(
                "cb_mcp.tools.operational.query.get_cluster_connection",
                return_value=MagicMock(),
            ),
            patch(
                "cb_mcp.tools.operational.query.connect_to_bucket",
                return_value=bucket,
            ),
            pytest.raises(RuntimeError) as exc_info,
        ):
            run_sql_plus_plus_query(MagicMock(), "b", "s", "SELECT 1")
        assert str(exc_info.value) == f"5430: {SERVER_MSG}"
