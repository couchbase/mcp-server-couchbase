"""CAS in tool outputs and the stable cas_mismatch code (PRD Feature 1)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from couchbase.exceptions import CasMismatchException
from couchbase.options import MutateInOptions

from cb_mcp.tools.operational.kv import (
    delete_document_by_id,
    insert_document_by_id,
    lookup_subdocument,
    mutate_subdocument,
    replace_document_by_id,
    upsert_document_by_id,
)

_BIG_CAS = 18446744073709551000  # above 2**53: must survive as a string


def _run(fn, *args, configure=None, **kwargs):
    cluster, bucket, collection = MagicMock(), MagicMock(), MagicMock()
    bucket.scope.return_value.collection.return_value = collection
    cluster.bucket.return_value = bucket
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context=SimpleNamespace(
                cluster_provider=SimpleNamespace(get_cluster=lambda c: cluster),
            )
        )
    )
    if configure:
        configure(collection)
    with patch(
        "cb_mcp.tools.operational.kv.get_cluster_connection", return_value=cluster
    ):
        return fn(ctx, "b", "s", "c", "doc1", *args, **kwargs), collection


class TestWritesReturnCas:
    @pytest.mark.parametrize(
        ("fn", "op", "args"),
        [
            (upsert_document_by_id, "upsert", ({"a": 1},)),
            (insert_document_by_id, "insert", ({"a": 1},)),
            (replace_document_by_id, "replace", ({"a": 1},)),
            (delete_document_by_id, "remove", ()),
        ],
    )
    def test_new_cas_as_a_decimal_string(self, fn, op, args) -> None:
        result, _ = _run(
            fn,
            *args,
            configure=lambda c: setattr(
                getattr(c, op), "return_value", SimpleNamespace(cas=_BIG_CAS)
            ),
        )
        assert result == {"success": True, "cas": str(_BIG_CAS)}

    def test_omitted_when_the_server_gives_none(self) -> None:
        result, _ = _run(
            upsert_document_by_id,
            {"a": 1},
            configure=lambda c: setattr(
                c.upsert, "return_value", SimpleNamespace(cas=0)
            ),
        )
        assert result == {"success": True}


class TestStaleCasHasAStableCode:
    @pytest.mark.parametrize(
        ("fn", "op", "args", "kwargs"),
        [
            (replace_document_by_id, "replace", ({"a": 1},), {"cas": "7"}),
            (delete_document_by_id, "remove", (), {"cas": "7"}),
        ],
    )
    def test_cas_mismatch(self, fn, op, args, kwargs) -> None:
        result, _ = _run(
            fn,
            *args,
            configure=lambda c: setattr(
                getattr(c, op), "side_effect", CasMismatchException()
            ),
            **kwargs,
        )
        assert result["success"] is False
        assert result["code"] == "cas_mismatch"
        assert "re-read" in result["error"]

    def test_other_failures_have_no_code(self) -> None:
        result, _ = _run(
            replace_document_by_id,
            {"a": 1},
            configure=lambda c: setattr(c.replace, "side_effect", RuntimeError("x")),
        )
        assert "code" not in result


class TestLookupSubdocumentCas:
    @staticmethod
    def _lookup_result(cas: int) -> SimpleNamespace:
        # lookup_subdocument reads values through .content_as[<transform>](index)
        class _Proxy:
            def __getitem__(self, _transform):
                return lambda index: "v"

        return SimpleNamespace(cas=cas, content_as=_Proxy())

    def test_default_response_is_unchanged(self) -> None:
        result, _ = _run(
            lookup_subdocument,
            get_paths=["a"],
            configure=lambda c: setattr(
                c.lookup_in, "return_value", self._lookup_result(_BIG_CAS)
            ),
        )
        assert "cas" not in result

    def test_with_cas_adds_the_revision(self) -> None:
        result, _ = _run(
            lookup_subdocument,
            get_paths=["a"],
            with_cas=True,
            configure=lambda c: setattr(
                c.lookup_in, "return_value", self._lookup_result(_BIG_CAS)
            ),
        )
        assert result["cas"] == str(_BIG_CAS)


class TestMutateSubdocumentCas:
    def test_cas_reaches_the_sdk_and_comes_back(self) -> None:
        result, collection = _run(
            mutate_subdocument,
            upsert_specs=[{"path": "a", "value": 1}],
            cas="42",
            configure=lambda c: setattr(
                c.mutate_in, "return_value", SimpleNamespace(cas=_BIG_CAS)
            ),
        )
        options = collection.mutate_in.call_args.args[-1]
        assert isinstance(options, MutateInOptions)
        assert dict(options)["cas"] == 42
        assert result["cas"] == str(_BIG_CAS)

    def test_no_cas_keeps_the_original_call_shape(self) -> None:
        _, collection = _run(
            mutate_subdocument, upsert_specs=[{"path": "a", "value": 1}]
        )
        assert len(collection.mutate_in.call_args.args) == 2

    def test_zero_cas_is_rejected_before_any_call(self) -> None:
        result, collection = _run(
            mutate_subdocument, upsert_specs=[{"path": "a", "value": 1}], cas="0"
        )
        assert "error" in result
        collection.mutate_in.assert_not_called()

    def test_stale_cas_is_cas_mismatch(self) -> None:
        result, _ = _run(
            mutate_subdocument,
            upsert_specs=[{"path": "a", "value": 1}],
            cas="42",
            configure=lambda c: setattr(
                c.mutate_in, "side_effect", CasMismatchException()
            ),
        )
        assert result["code"] == "cas_mismatch"
