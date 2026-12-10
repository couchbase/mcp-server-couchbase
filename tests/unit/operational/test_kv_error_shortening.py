"""KV and sub-document failures reach the client as a short message (DA-2573)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from couchbase.exceptions import (
    BucketNotFoundException,
    DocumentNotFoundException,
    InvalidArgumentException,
    PathNotFoundException,
    SubdocumentErrorContext,
)

from cb_mcp.servers.operational.spec import SPEC
from cb_mcp.tool_registration import prepare_tools_for_registration
from cb_mcp.tools.operational.kv import (
    get_document_by_id,
    lookup_subdocument,
    mutate_subdocument,
)
from cb_mcp.utils.constants import MAX_ERROR_MESSAGE_LENGTH
from cb_mcp.utils.operational.kv_utils import kv_error, kv_error_message
from cb_mcp.utils.responses import error_message


def _ctx(collection):
    cluster = MagicMock()
    cluster.bucket.return_value.scope.return_value.collection.return_value = collection
    return SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context=SimpleNamespace(
                cluster_provider=SimpleNamespace(get_cluster=lambda c: cluster)
            )
        )
    ), cluster


_NODE = "10.0.0.1:11210"
_CLIENT = "10.0.0.2:54321"


def _with_context(exc_cls, message):
    """An SDK exception carrying a real sub-document error context whose str()
    includes the node and client addresses, as a live failure's does."""
    return exc_cls(
        message=message,
        context=SubdocumentErrorContext(
            key="d",
            status_code=1,
            last_dispatched_to=_NODE,
            last_dispatched_from=_CLIENT,
        ),
    )


def _assert_no_addresses(text: str) -> None:
    assert _NODE not in text
    assert _CLIENT not in text


def test_kv_error_message_drops_context_to_name_and_message() -> None:
    exc = _with_context(DocumentNotFoundException, "document not found")
    assert _NODE in str(exc)  # the raw SDK text does leak the address
    msg = kv_error_message(exc)
    assert msg == "DocumentNotFoundException: document not found"


def test_kv_error_message_non_sdk_errors_are_unchanged() -> None:
    assert kv_error_message(ValueError("bad value")) == "bad value"
    assert kv_error_message("plain text") == "plain text"


def test_kv_error_uses_short_message() -> None:
    exc = _with_context(DocumentNotFoundException, "document not found")
    assert kv_error(exc) == {
        "success": False,
        "error": "DocumentNotFoundException: document not found",
    }


def test_shared_error_message_is_not_changed_for_non_kv_tools() -> None:
    """The shortening is KV-only: the shared helper still returns str() (capped),
    so search, index and management errors keep the server's reason."""
    exc = InvalidArgumentException(message="mapping: unknown analyzer: foo")
    assert error_message(exc) == str(exc)


def test_get_document_by_id_raises_short_message() -> None:
    collection = MagicMock()
    collection.get.side_effect = _with_context(
        DocumentNotFoundException, "document not found"
    )
    ctx, cluster = _ctx(collection)
    with (
        patch(
            "cb_mcp.tools.operational.kv.get_cluster_connection",
            return_value=cluster,
        ),
        pytest.raises(RuntimeError) as raised,
    ):
        get_document_by_id(ctx, "b", "s", "c", "d")
    assert str(raised.value) == "DocumentNotFoundException: document not found"
    _assert_no_addresses(str(raised.value))
    assert isinstance(raised.value.__cause__, DocumentNotFoundException)


def test_lookup_subdocument_error_is_short() -> None:
    collection = MagicMock()
    collection.lookup_in.side_effect = _with_context(
        DocumentNotFoundException, "document not found"
    )
    ctx, cluster = _ctx(collection)
    with patch(
        "cb_mcp.tools.operational.kv.get_cluster_connection", return_value=cluster
    ):
        result = lookup_subdocument(ctx, "b", "s", "c", "d", get_paths=["a"])
    assert result["error"] == "DocumentNotFoundException: document not found"
    _assert_no_addresses(result["error"])


def test_mutate_subdocument_error_is_short_and_flagged_failed() -> None:
    collection = MagicMock()
    collection.mutate_in.side_effect = _with_context(
        PathNotFoundException, "path not found"
    )
    ctx, cluster = _ctx(collection)
    with patch(
        "cb_mcp.tools.operational.kv.get_cluster_connection", return_value=cluster
    ):
        result = mutate_subdocument(
            ctx, "b", "s", "c", "d", replace_specs=[{"path": "a", "value": 1}]
        )
    assert result["success"] is False
    assert result["error"].startswith("PathNotFoundException: path not found")
    _assert_no_addresses(result["error"])


def test_mutate_subdocument_error_with_a_long_path_stays_within_the_cap() -> None:
    collection = MagicMock()
    # A real context, not a stand-in: mutate_subdocument logs str(e), and the
    # SDK's __str__ calls methods a SimpleNamespace does not have.
    exc = PathNotFoundException(
        message="path not found",
        context=SubdocumentErrorContext(key="d", status_code=1, first_error_index=0),
    )
    collection.mutate_in.side_effect = exc
    ctx, cluster = _ctx(collection)
    long_path = "a" * 600
    with patch(
        "cb_mcp.tools.operational.kv.get_cluster_connection", return_value=cluster
    ):
        result = mutate_subdocument(
            ctx, "b", "s", "c", "d", replace_specs=[{"path": long_path, "value": 1}]
        )
    assert result["success"] is False
    assert len(result["error"]) <= MAX_ERROR_MESSAGE_LENGTH
    # The spec detail was appended before capping, so the cap is what kept it short.
    assert result["error"].startswith(
        "PathNotFoundException: path not found (spec 0: aaa"
    )
    assert result["error"].endswith("... [truncated]")


_BUCKET_ERROR = "BucketNotFoundException: Failed to open bucket"

_KV_TOOLS = {
    "get_document_by_id": {},
    "upsert_document_by_id": {"document_content": {}},
    "insert_document_by_id": {"document_content": {}},
    "replace_document_by_id": {"document_content": {}},
    "delete_document_by_id": {},
    "document_exists_by_id": {},
    "touch_document_by_id": {"expiry_seconds": 60},
    "get_and_touch_document_by_id": {"expiry_seconds": 60},
    "lookup_subdocument": {"get_paths": ["a"]},
    "mutate_subdocument": {"upsert_specs": [{"path": "a", "value": 1}]},
}


def _registered_tools() -> dict:
    """The operational tools as registration wraps them, by name."""
    tools, _, _ = prepare_tools_for_registration(
        SPEC,
        read_only_mode=False,
        disabled_tools=None,
        confirmation_required_tools=None,
    )
    return {tool.__name__: tool for tool in tools}


def test_error_formatters_cover_exactly_the_kv_tools() -> None:
    """Only the KV tools get the KV formatter; every other tool keeps the
    shared error_message, so search, index and management errors keep the
    server's reason."""
    assert set(SPEC.error_formatters) == set(_KV_TOOLS)
    assert set(SPEC.error_formatters.values()) == {kv_error_message}


@pytest.mark.parametrize(("name", "extra"), list(_KV_TOOLS.items()))
def test_missing_bucket_raises_short_message(name, extra) -> None:
    """Opening the bucket fails before any document call, outside the tool's
    own try. The registered tool still raises, so the client gets an error
    result rather than ``success: false``, but the wrapper rewrites the text to
    the short form instead of the raw SDK text and its build path (DA-2573,
    retest on 1.1.1rc4)."""
    tool = _registered_tools()[name]
    ctx, cluster = _ctx(MagicMock())
    cluster.bucket.side_effect = BucketNotFoundException(
        message="Failed to open bucket"
    )
    with (
        patch(
            "cb_mcp.tools.operational.kv.get_cluster_connection",
            return_value=cluster,
        ),
        pytest.raises(RuntimeError) as raised,
    ):
        tool(ctx, "no_such_bucket", "s", "c", "d", **extra)
    assert str(raised.value) == _BUCKET_ERROR
    assert isinstance(raised.value.__cause__, BucketNotFoundException)


def test_non_kv_tool_error_text_is_unchanged() -> None:
    """The same SDK error from a tool without a formatter keeps the shared
    behaviour exactly: its str(), not the KV short form."""
    tool = _registered_tools()["get_scopes_in_bucket"]
    error = BucketNotFoundException(message="Failed to open bucket")
    cluster = MagicMock()
    cluster.bucket.side_effect = error
    with (
        patch(
            "cb_mcp.tools.operational.server.get_cluster_connection",
            return_value=cluster,
        ),
        pytest.raises(Exception) as raised,
    ):
        tool(MagicMock(), "no_such_bucket")
    assert str(raised.value) == error_message(error) == str(error)
