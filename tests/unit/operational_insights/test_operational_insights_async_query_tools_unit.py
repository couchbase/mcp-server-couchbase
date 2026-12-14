"""Unit tests for the Server Async Request API tools (stateless handles).

The cluster and the SDK handles are mocked, except in ``TestRealSdkHandle``,
which round-trips a token through the real SDK's ``from_serialized`` on a
``Cluster`` that never connects (both calls are documented as making no
network request).

The point these tests pin, beyond the shared envelope shapes, is that nothing
is held between calls: every follow-up rebuilds its handle from the token
alone, on whatever cluster the request resolves.
"""

import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from _operational_insights_fakes import make_operational_insights_ctx
from couchbase_operational_insights.cluster import Cluster
from couchbase_operational_insights.credential import Credential
from couchbase_operational_insights.errors import QueryError, QueryNotFoundError
from couchbase_operational_insights.errors import (
    TimeoutError as OperationalInsightsTimeoutError,
)
from couchbase_operational_insights.options import QueryOptions, StartQueryOptions

from cb_mcp.tools.operational_insights import query
from cb_mcp.tools.operational_insights.query import (
    InvalidQueryHandleError,
    decode_query_handle,
    encode_query_handle,
    operational_insights_cancel_async_query,
    operational_insights_discard_async_query_results,
    operational_insights_get_async_query_results,
    operational_insights_run_query_async,
)
from cb_mcp.utils.constants import SCOPE_READ, SCOPE_WRITE

_MODULE = "cb_mcp.tools.operational_insights.query"
SDK_SERIALIZED = json.dumps(
    {"requestID": "req-1", "handle": "/api/v1/request/status/req-1/h"}
)


def _make_result(rows: list) -> MagicMock:
    result = MagicMock()
    result.rows.side_effect = lambda: iter(rows)
    meta = result.metadata.return_value
    meta.warnings.return_value = []
    metrics = meta.metrics.return_value
    metrics.elapsed_time.return_value = timedelta(milliseconds=12.5)
    metrics.execution_time.return_value = timedelta(milliseconds=3)
    metrics.result_count.return_value = len(rows)
    metrics.result_size.return_value = 42
    metrics.processed_objects.return_value = 7
    return result


def _start(ctx, cluster, statement="SELECT 1 AS one", **kwargs) -> str:
    started = MagicMock()
    started.to_serialized.return_value = SDK_SERIALIZED
    cluster.start_query.return_value = started
    with patch(f"{_MODULE}.get_access_token", return_value=None):
        result = operational_insights_run_query_async(ctx, statement, **kwargs)
    assert result["success"] is True, result
    return result["query_handle"]


def _restored(ready: bool, rows: list | None = None) -> MagicMock:
    """A handle as ``_restore_handle`` would rebuild it, with its status programmed."""
    handle = MagicMock()
    status = handle.fetch_status.return_value
    status.results_ready.return_value = ready
    if rows is not None:
        status.result_handle.return_value.fetch_results.return_value = _make_result(
            rows
        )
    return handle


# --------------------------------------------------------------------------
# Token
# --------------------------------------------------------------------------


class TestToken:
    def test_round_trip_without_destination(self) -> None:
        token = encode_query_handle(SDK_SERIALIZED)
        assert decode_query_handle(token) == (SDK_SERIALIZED, None)

    def test_round_trip_with_destination(self) -> None:
        dest = {"link": "s3", "bucket": "b", "path": "p", "format": "json"}
        token = encode_query_handle(SDK_SERIALIZED, dest)
        assert decode_query_handle(token) == (SDK_SERIALIZED, dest)

    def test_token_is_url_safe_and_unpadded(self) -> None:
        token = encode_query_handle(SDK_SERIALIZED)
        assert "=" not in token and "+" not in token and "/" not in token

    @pytest.mark.parametrize(
        "token",
        [
            "",
            "not base64 !!",
            "e30",  # {} — no version
            encode_query_handle("x").replace("eyJ2Ijox", "eyJ2Ijoy"),  # v: 2
            # A handle from before the tools were stateless: a bare uuid hex.
            "0f3b9c1e2d4a4b6c8e0f1a2b3c4d5e6f",
        ],
    )
    def test_rejects_malformed(self, token: str) -> None:
        with pytest.raises(InvalidQueryHandleError):
            decode_query_handle(token)


def _token_with_handle(handle) -> str:
    return encode_query_handle(json.dumps({"requestID": "r1", "handle": handle}))


class TestHandlePathIsConfinedToTheStatusEndpoint:
    """The SDK sends status requests to the token's handle path, with this
    server's credentials, so a crafted token must not reach other endpoints."""

    @pytest.mark.parametrize(
        "handle",
        [
            "/api/v1/request/status/b6734360-15e7-4e9d-ba6d-28e304925975/5-0",
            "/api/v1/request/status/req-1/h",
        ],
    )
    def test_real_handles_are_accepted(self, handle) -> None:
        sdk_part, _ = decode_query_handle(_token_with_handle(handle))
        assert json.loads(sdk_part)["handle"] == handle

    @pytest.mark.parametrize(
        "handle",
        [
            "/pools/default",  # another endpoint on the same host
            "/api/v1/request/result/r1/h",  # right prefix, not the status path
            "/api/v1/request/status",  # no id
            "/api/v1/request/status/",  # empty segment
            "/api/v1/request/status//r1",  # empty segment
            # The HTTP client resolves dot segments, escaping the prefix.
            "/api/v1/request/status/../../../pools/default",
            "/api/v1/request/status/./r1",
            "/api/v1/request/status/%2e%2e/%2e%2e/pools",  # encoded dots
            "/api/v1/request/status/r1?x=1",
            "/api/v1/request/status/r1#frag",
            "http://evil.example/api/v1/request/status/r1",
            "api/v1/request/status/r1",  # relative
            "",
            None,
            42,
        ],
    )
    def test_other_paths_are_rejected(self, handle) -> None:
        with pytest.raises(InvalidQueryHandleError):
            decode_query_handle(_token_with_handle(handle))

    def test_sdk_part_that_is_not_an_object_is_rejected(self) -> None:
        with pytest.raises(InvalidQueryHandleError):
            decode_query_handle(encode_query_handle('["/api/v1/request/status/r1"]'))

    def test_rejected_before_any_request_is_sent(self) -> None:
        ctx, _ = make_operational_insights_ctx(read_only_mode=False)
        token = _token_with_handle("/pools/default")
        with patch(f"{_MODULE}._restore_handle") as restore:
            result = operational_insights_get_async_query_results(ctx, token)
        restore.assert_not_called()
        assert result["error"].startswith("Invalid query_handle")


class TestRealSdkHandle:
    """The real SDK, no network: serialize -> our token -> rebuild."""

    @pytest.fixture
    def cluster(self):
        # Never connects: create_instance and from_serialized make no request.
        cluster = Cluster.create_instance(
            "http://127.0.0.1:1", Credential.from_username_and_password("u", "p")
        )
        yield cluster
        cluster.shutdown()

    def test_restored_handle_reserializes_identically(self, cluster) -> None:
        sdk_part, _ = decode_query_handle(encode_query_handle(SDK_SERIALIZED))
        handle = query._restore_handle(cluster, sdk_part)
        assert json.loads(handle.to_serialized()) == json.loads(SDK_SERIALIZED)

    def test_sdk_rejection_becomes_invalid_handle(self, cluster) -> None:
        with pytest.raises(InvalidQueryHandleError):
            query._restore_handle(cluster, '{"requestID": ""}')


# --------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------


class TestRunQueryAsync:
    def test_token_wraps_the_sdk_serialization(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)

        cluster.start_query.assert_called_once_with("SELECT 1 AS one")
        assert decode_query_handle(token) == (SDK_SERIALIZED, None)

    def test_read_only_mode_sends_start_query_options(self) -> None:
        """start_query only honours StartQueryOptions; a QueryOptions is sent as a positional arg."""
        ctx, cluster = make_operational_insights_ctx(read_only_mode=True)
        _start(ctx, cluster)

        args, _ = cluster.start_query.call_args
        assert isinstance(args[1], StartQueryOptions)
        assert not isinstance(args[1], QueryOptions)
        assert args[1]["readonly"] is True

    def test_token_without_write_scope_sends_readonly(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        cluster.start_query.return_value.to_serialized.return_value = SDK_SERIALIZED
        token = MagicMock(scopes=[SCOPE_READ])
        with patch(f"{_MODULE}.get_access_token", return_value=token):
            operational_insights_run_query_async(ctx, "SELECT 1")

        args, _ = cluster.start_query.call_args
        assert isinstance(args[1], StartQueryOptions)

    def test_write_scope_and_mode_off_sends_no_options(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        cluster.start_query.return_value.to_serialized.return_value = SDK_SERIALIZED
        token = MagicMock(scopes=[SCOPE_READ, SCOPE_WRITE])
        with patch(f"{_MODULE}.get_access_token", return_value=token):
            operational_insights_run_query_async(ctx, "SELECT 1")

        cluster.start_query.assert_called_once_with("SELECT 1")

    def test_copy_to_blocked_in_read_only_mode(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=True)
        with patch(f"{_MODULE}.get_access_token", return_value=None):
            result = operational_insights_run_query_async(
                ctx,
                "SELECT 1",
                copy_to_link="s3",
                copy_to_bucket="b",
                copy_to_path="p",
            )
        assert result["success"] is False
        assert "COPY ... TO is blocked" in result["error"]
        cluster.start_query.assert_not_called()

    def test_export_destination_travels_in_the_token(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(
            ctx,
            cluster,
            "SELECT 1",
            copy_to_link="s3",
            copy_to_bucket="b",
            copy_to_path="p",
        )
        _, dest = decode_query_handle(token)
        assert dest == {"link": "s3", "bucket": "b", "path": "p", "format": "json"}

    def test_sdk_error_is_an_envelope(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        cluster.start_query.side_effect = Exception("syntax error")
        with patch(f"{_MODULE}.get_access_token", return_value=None):
            result = operational_insights_run_query_async(ctx, "SELECT bad(")
        assert result == {
            "success": False,
            "error": "syntax error",
            "statement": "SELECT bad(",
        }

    def test_start_timeout_is_reported_as_timed_out(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        cluster.start_query.side_effect = OperationalInsightsTimeoutError()
        with patch(f"{_MODULE}.get_access_token", return_value=None):
            result = operational_insights_run_query_async(ctx, "SELECT 1")
        assert result["success"] is False
        assert result["timed_out"] is True


# --------------------------------------------------------------------------
# get results
# --------------------------------------------------------------------------


class TestGetResults:
    def test_not_ready(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        with patch(f"{_MODULE}._restore_handle", return_value=_restored(False)):
            result = operational_insights_get_async_query_results(ctx, token)
        assert result["success"] is True
        assert result["ready"] is False

    def test_rebuilds_from_token_on_the_requests_cluster(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        with patch(
            f"{_MODULE}._restore_handle", return_value=_restored(False)
        ) as restore:
            operational_insights_get_async_query_results(ctx, token)
        restore.assert_called_once_with(cluster, SDK_SERIALIZED)

    def test_works_on_a_fresh_context(self) -> None:
        """A token from one provider works on another: no state is carried over."""
        ctx_a, cluster_a = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx_a, cluster_a)
        ctx_b, cluster_b = make_operational_insights_ctx(read_only_mode=False)
        with patch(
            f"{_MODULE}._restore_handle", return_value=_restored(True, [{"a": 1}])
        ) as restore:
            result = operational_insights_get_async_query_results(ctx_b, token)
        restore.assert_called_once_with(cluster_b, SDK_SERIALIZED)
        assert result["rows"] == [{"a": 1}]

    def test_ready_returns_rows_and_metadata(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        with patch(
            f"{_MODULE}._restore_handle",
            return_value=_restored(True, [{"one": 1}]),
        ):
            result = operational_insights_get_async_query_results(ctx, token)
        assert result["success"] is True
        assert result["ready"] is True
        assert result["rows"] == [{"one": 1}]
        assert result["row_count"] == 1
        assert result["metadata"]["metrics"]["elapsed_time_ms"] == 12.5

    def test_export_reports_destination(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(
            ctx,
            cluster,
            "SELECT 1",
            copy_to_link="s3",
            copy_to_bucket="b",
            copy_to_path="p",
        )
        with patch(f"{_MODULE}._restore_handle", return_value=_restored(True, [])):
            result = operational_insights_get_async_query_results(ctx, token)
        assert result["exported"] is True
        assert result["destination"]["bucket"] == "b"
        assert result["row_count"] == 0

    def test_malformed_token(self) -> None:
        ctx, _ = make_operational_insights_ctx(read_only_mode=False)
        result = operational_insights_get_async_query_results(ctx, "nope")
        assert result["success"] is False
        assert result["error"].startswith("Invalid query_handle 'nope'")

    def test_query_gone_on_server(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        handle = MagicMock()
        handle.fetch_status.side_effect = QueryNotFoundError()
        with patch(f"{_MODULE}._restore_handle", return_value=handle):
            result = operational_insights_get_async_query_results(ctx, token)
        assert result["success"] is False
        assert "no longer has this query" in result["error"]

    def test_status_timeout(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        handle = MagicMock()
        handle.fetch_status.side_effect = OperationalInsightsTimeoutError()
        with patch(f"{_MODULE}._restore_handle", return_value=handle):
            result = operational_insights_get_async_query_results(ctx, token)
        assert result["timed_out"] is True
        assert "ready" not in result
        assert "check the query status" in result["error"]

    def test_fetch_uses_the_sdk_default_read_timeout(self) -> None:
        """No options: the SDK's own read timeout applies."""
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        handle = _restored(True, [{"a": 1}])
        with patch(f"{_MODULE}._restore_handle", return_value=handle):
            operational_insights_get_async_query_results(ctx, token)
        fetch = (
            handle.fetch_status.return_value.result_handle.return_value.fetch_results
        )
        fetch.assert_called_once_with()

    def test_timeout_messages_name_no_setting(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        stalled = _restored(True)
        fetched = stalled.fetch_status.return_value.result_handle.return_value
        fetched.fetch_results.side_effect = OperationalInsightsTimeoutError()
        slow_status = MagicMock()
        slow_status.fetch_status.side_effect = OperationalInsightsTimeoutError()
        for handle in (stalled, slow_status):
            with patch(f"{_MODULE}._restore_handle", return_value=handle):
                result = operational_insights_get_async_query_results(ctx, token)
            text = result["error"] + result["suggestion"]
            assert "CB_MCP_" not in text
            assert "seconds" not in text

    def test_read_timeout_before_the_response_starts(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        handle = _restored(True)
        fetched = handle.fetch_status.return_value.result_handle.return_value
        fetched.fetch_results.side_effect = OperationalInsightsTimeoutError()
        with patch(f"{_MODULE}._restore_handle", return_value=handle):
            result = operational_insights_get_async_query_results(ctx, token)
        assert result["ready"] is True
        assert result["timed_out"] is True
        assert "stopped sending" in result["error"]

    def test_read_timeout_mid_stream(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        handle = _restored(True)

        def stalling_rows():
            yield {"a": 1}
            raise OperationalInsightsTimeoutError()

        fetched = handle.fetch_status.return_value.result_handle.return_value
        fetched.fetch_results.return_value.rows.side_effect = stalling_rows
        with patch(f"{_MODULE}._restore_handle", return_value=handle):
            result = operational_insights_get_async_query_results(ctx, token)
        assert result["ready"] is True
        assert result["timed_out"] is True
        assert "stopped sending" in result["error"]


class TestGetResultsEdgeCases:
    """Envelope behaviour unchanged from the earlier in-memory handle tools."""

    def test_partial_metadata_does_not_fail_the_fetch(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        handle = _restored(True, [{"one": 1}])
        fetched = handle.fetch_status.return_value.result_handle.return_value
        fetched.fetch_results.return_value.metadata.side_effect = Exception("none")
        with patch(f"{_MODULE}._restore_handle", return_value=handle):
            result = operational_insights_get_async_query_results(ctx, token)
        assert result["success"] is True
        assert result["rows"] == [{"one": 1}]
        assert result["metadata"] == {}

    def test_one_bad_metrics_field_does_not_lose_the_others(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        handle = _restored(True, [{"one": 1}])
        fetched = handle.fetch_status.return_value.result_handle.return_value
        metrics = fetched.fetch_results.return_value.metadata.return_value.metrics
        metrics.return_value.result_size.side_effect = Exception("not reported")
        with patch(f"{_MODULE}._restore_handle", return_value=handle):
            result = operational_insights_get_async_query_results(ctx, token)
        got = result["metadata"]["metrics"]
        assert got["result_size"] is None
        assert got["result_count"] == 1
        assert got["elapsed_time_ms"] == 12.5

    def test_can_be_fetched_twice(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        with patch(
            f"{_MODULE}._restore_handle", return_value=_restored(True, [{"a": 1}])
        ):
            first = operational_insights_get_async_query_results(ctx, token)
            second = operational_insights_get_async_query_results(ctx, token)
        assert first["rows"] == second["rows"] == [{"a": 1}]

    def test_fetch_error_is_an_envelope(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        handle = _restored(True)
        fetched = handle.fetch_status.return_value.result_handle.return_value
        fetched.fetch_results.side_effect = Exception("boom")
        with patch(f"{_MODULE}._restore_handle", return_value=handle):
            result = operational_insights_get_async_query_results(ctx, token)
        assert result == {"success": False, "error": "boom", "query_handle": token}

    def test_read_timeout_error_fits_under_the_length_cap(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        handle = _restored(True)
        fetched = handle.fetch_status.return_value.result_handle.return_value
        fetched.fetch_results.side_effect = OperationalInsightsTimeoutError()
        with patch(f"{_MODULE}._restore_handle", return_value=handle):
            result = operational_insights_get_async_query_results(ctx, token)
        assert not result["error"].endswith("[truncated]")


@pytest.mark.parametrize(
    "tool",
    [
        operational_insights_get_async_query_results,
        operational_insights_discard_async_query_results,
        operational_insights_cancel_async_query,
    ],
)
def test_cancelled_query_is_reported_plainly(tool) -> None:
    """After a cancel the server reports error 23010 rather than a 404."""
    ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
    token = _start(ctx, cluster)
    handle = MagicMock()
    handle.fetch_status.side_effect = QueryError(
        23010, "Job JID:0.5 has been cancelled", "{'path': '/api/v1/...'}"
    )
    with patch(f"{_MODULE}._restore_handle", return_value=handle):
        result = tool(ctx, token)
    assert result == {
        "success": False,
        "error": "The query was cancelled, so this query_handle can no longer be used.",
        "query_handle": token,
    }


def test_other_server_errors_report_code_and_message_only() -> None:
    """Not the QueryError repr, which carries the request path and addresses."""
    ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
    cluster.start_query.side_effect = QueryError(
        24045, "Cannot find dataset nope", "{'last_dispatched_to': '10.0.0.1'}"
    )
    with patch(f"{_MODULE}.get_access_token", return_value=None):
        result = operational_insights_run_query_async(ctx, "SELECT * FROM nope")
    assert result["error"] == "24045: Cannot find dataset nope"


@pytest.mark.parametrize(
    ("tool", "action"),
    [
        (operational_insights_discard_async_query_results, "discard the results"),
        (operational_insights_cancel_async_query, "check the query status"),
    ],
)
def test_status_timeout_in_discard_and_cancel(tool, action) -> None:
    """Both check the status first, so a slow server times out there."""
    ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
    token = _start(ctx, cluster)
    handle = MagicMock()
    handle.fetch_status.side_effect = OperationalInsightsTimeoutError()
    with patch(f"{_MODULE}._restore_handle", return_value=handle):
        result = tool(ctx, token)
    assert result["success"] is False
    assert result["timed_out"] is True


def test_discard_request_timeout() -> None:
    ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
    token = _start(ctx, cluster)
    handle = _restored(True)
    rh = handle.fetch_status.return_value.result_handle.return_value
    rh.discard_results.side_effect = OperationalInsightsTimeoutError()
    with patch(f"{_MODULE}._restore_handle", return_value=handle):
        result = operational_insights_discard_async_query_results(ctx, token)
    assert result["timed_out"] is True
    assert "discard the results" in result["error"]


def test_cancel_request_timeout() -> None:
    ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
    token = _start(ctx, cluster)
    handle = _restored(False)
    handle.cancel.side_effect = OperationalInsightsTimeoutError()
    with patch(f"{_MODULE}._restore_handle", return_value=handle):
        result = operational_insights_cancel_async_query(ctx, token)
    assert result["timed_out"] is True
    assert "cancel the query" in result["error"]


@pytest.mark.parametrize(
    "tool",
    [
        operational_insights_get_async_query_results,
        operational_insights_discard_async_query_results,
        operational_insights_cancel_async_query,
    ],
)
def test_malformed_token_is_rejected_by_every_follow_up_tool(tool) -> None:
    ctx, _ = make_operational_insights_ctx(read_only_mode=False)
    result = tool(ctx, "nope")
    assert result == {
        "success": False,
        "error": (
            "Invalid query_handle 'nope'. Pass the query_handle returned by "
            "operational_insights_run_query_async unchanged."
        ),
        "query_handle": "nope",
    }
    # Rejected while decoding, before any cluster is resolved.
    provider = ctx.request_context.lifespan_context.cluster_provider
    provider.get_cluster.assert_not_called()


# --------------------------------------------------------------------------
# discard / cancel
# --------------------------------------------------------------------------


class TestDiscard:
    def test_discards_when_ready(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        handle = _restored(True)
        with patch(f"{_MODULE}._restore_handle", return_value=handle):
            result = operational_insights_discard_async_query_results(ctx, token)
        assert result == {"success": True, "query_handle": token, "discarded": True}
        handle.fetch_status.return_value.result_handle.return_value.discard_results.assert_called_once()

    def test_not_ready(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        with patch(f"{_MODULE}._restore_handle", return_value=_restored(False)):
            result = operational_insights_discard_async_query_results(ctx, token)
        assert result["discarded"] is False
        assert result["ready"] is False

    def test_reuse_after_discard_is_reported_by_the_server(self) -> None:
        """Discard cannot invalidate the token: a second use gets the server's 404."""
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        gone = MagicMock()
        gone.fetch_status.side_effect = QueryNotFoundError()
        with patch(f"{_MODULE}._restore_handle", return_value=gone):
            result = operational_insights_discard_async_query_results(ctx, token)
        assert result["success"] is False
        assert "no longer has this query" in result["error"]


class TestCancel:
    def test_cancels_running_query(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        handle = _restored(False)
        with patch(f"{_MODULE}._restore_handle", return_value=handle):
            result = operational_insights_cancel_async_query(ctx, token)
        assert result == {"success": True, "query_handle": token, "cancelled": True}
        handle.cancel.assert_called_once()

    def test_completed_query_is_not_cancelled(self) -> None:
        ctx, cluster = make_operational_insights_ctx(read_only_mode=False)
        token = _start(ctx, cluster)
        handle = _restored(True)
        with patch(f"{_MODULE}._restore_handle", return_value=handle):
            result = operational_insights_cancel_async_query(ctx, token)
        assert result["cancelled"] is False
        handle.cancel.assert_not_called()

    def test_malformed_token(self) -> None:
        ctx, _ = make_operational_insights_ctx(read_only_mode=False)
        result = operational_insights_cancel_async_query(ctx, "nope")
        assert result["success"] is False
        assert result["error"].startswith("Invalid query_handle")
