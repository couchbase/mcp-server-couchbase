"""KV and sub-document failures reach the client as a short message (DA-2573)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from couchbase.exceptions import (
    DocumentNotFoundException,
    InvalidArgumentException,
    PathNotFoundException,
)

from cb_mcp.tools.operational.kv import (
    get_document_by_id,
    lookup_subdocument,
    mutate_subdocument,
)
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


def _with_context(exc_cls, message):
    exc = exc_cls(message=message)
    exc._context = SimpleNamespace(first_error_index=None, key="d")
    return exc


def test_kv_error_message_drops_context_to_name_and_message() -> None:
    exc = _with_context(DocumentNotFoundException, "document not found")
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
    assert "10." not in result["error"]
