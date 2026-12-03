"""KV and sub-document failures reach the client as a short message (DA-2573)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from couchbase.exceptions import (
    DocumentNotFoundException,
    PathNotFoundException,
)

from cb_mcp.tools.operational.kv import lookup_subdocument, mutate_subdocument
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


def test_error_message_drops_kv_context_to_name_and_message() -> None:
    exc = _with_context(DocumentNotFoundException, "document not found")
    msg = error_message(exc)
    assert msg == "DocumentNotFoundException: document not found"


def test_error_message_without_context_is_unchanged() -> None:
    assert error_message(ValueError("bad value")) == "bad value"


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
