"""cas combined with store_semantics on mutate_subdocument."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from couchbase.durability import ServerDurability
from couchbase.subdocument import StoreSemantics

from cb_mcp.tools.operational.kv import mutate_subdocument

SPEC = [{"path": "a", "value": 1}]


def _ctx() -> tuple[SimpleNamespace, MagicMock, MagicMock]:
    cluster = MagicMock()
    collection = MagicMock()
    cluster.bucket.return_value.scope.return_value.collection.return_value = collection
    collection.mutate_in.return_value = SimpleNamespace(cas=99, content_as={})
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context=SimpleNamespace(
                cluster_provider=SimpleNamespace(get_cluster=lambda c: cluster),
            )
        )
    )
    return ctx, cluster, collection


def _call(**kwargs):
    ctx, cluster, collection = _ctx()
    with patch(
        "cb_mcp.tools.operational.kv.get_cluster_connection", return_value=cluster
    ):
        result = mutate_subdocument(
            ctx, "b", "s", "c", "doc1", upsert_specs=SPEC, **kwargs
        )
    return result, collection


def test_cas_with_insert_is_rejected_before_the_cluster_is_touched() -> None:
    result, collection = _call(cas="7", store_semantics="INSERT")

    assert "cas cannot be combined" in result["error"]
    collection.mutate_in.assert_not_called()


@pytest.mark.parametrize("semantics", [None, "REPLACE", "UPSERT"])
def test_cas_with_the_other_semantics_is_allowed(semantics) -> None:
    result, collection = _call(cas="7", store_semantics=semantics)

    assert "error" not in result
    options = collection.mutate_in.call_args.args[2]
    assert options["cas"] == 7


def test_both_reach_the_sdk_together() -> None:
    _, collection = _call(cas="7", store_semantics="UPSERT")

    options = collection.mutate_in.call_args.args[2]
    assert options["cas"] == 7
    assert options["store_semantics"] == StoreSemantics.UPSERT


def test_insert_without_a_cas_is_unchanged() -> None:
    result, collection = _call(store_semantics="INSERT")

    assert "error" not in result
    options = collection.mutate_in.call_args.args[2]
    assert options["store_semantics"] == StoreSemantics.INSERT
    assert "cas" not in options


def test_cas_durability_expiry_and_semantics_reach_the_sdk_together() -> None:
    _, collection = _call(
        cas="7",
        store_semantics="UPSERT",
        durability="MAJORITY",
        expiry_seconds=60,
    )

    options = collection.mutate_in.call_args.args[2]
    assert options["cas"] == 7
    assert options["store_semantics"] == StoreSemantics.UPSERT
    assert isinstance(options["durability"], ServerDurability)
    assert options["expiry"] == timedelta(seconds=60)
    # The silent-drop trap: the wrong key must never be sent.
    assert "durability_level" not in options


def test_invalid_durability_still_reports_its_code_alongside_cas() -> None:
    result, collection = _call(cas="7", durability="LOTS")

    assert result["code"] == "invalid_durability_level"
    collection.mutate_in.assert_not_called()
