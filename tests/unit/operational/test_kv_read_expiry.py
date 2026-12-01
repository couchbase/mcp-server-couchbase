"""Expiry on reads: with_expiry on get_document_by_id and lookup_subdocument."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from couchbase.options import GetOptions

from cb_mcp.tools.operational.kv import get_document_by_id, lookup_subdocument
from cb_mcp.utils.operational.kv_utils import expiry_info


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


class TestExpiryInfo:
    def test_none_means_no_expiry(self) -> None:
        assert expiry_info(None) is None

    def test_zero_epoch_means_no_expiry(self) -> None:
        assert expiry_info(0) is None

    def test_datetime_gives_time_and_seconds_remaining(self) -> None:
        info = expiry_info(datetime.now(UTC) + timedelta(seconds=120))
        assert 100 <= info["seconds_remaining"] <= 120
        assert info["expires_at"].endswith("+00:00")

    def test_epoch_seconds_are_accepted(self) -> None:
        epoch = int((datetime.now(UTC) + timedelta(seconds=60)).timestamp())
        assert 40 <= expiry_info(epoch)["seconds_remaining"] <= 60

    def test_naive_datetime_is_local_time_as_the_sdk_returns_it(self) -> None:
        # GetResult.expiry_time is datetime.fromtimestamp(): naive, local time.
        naive_local = datetime.now() + timedelta(seconds=90)
        info = expiry_info(naive_local)
        assert 70 <= info["seconds_remaining"] <= 90
        assert info["expires_at"].endswith("+00:00")

    @pytest.mark.skipif(
        not hasattr(time, "tzset"), reason="time.tzset is not available on Windows"
    )
    def test_naive_local_time_is_correct_in_a_non_utc_timezone(self) -> None:
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        try:
            naive_local = datetime.now() + timedelta(seconds=120)
            assert 100 <= expiry_info(naive_local)["seconds_remaining"] <= 120
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

    def test_an_already_passed_expiry_reports_zero_not_negative(self) -> None:
        assert (
            expiry_info(datetime.now(UTC) - timedelta(seconds=5))["seconds_remaining"]
            == 0
        )


class TestGetDocumentExpiry:
    def test_default_read_is_unchanged(self) -> None:
        result, collection = _run(
            get_document_by_id,
            configure=lambda c: setattr(
                c.get, "return_value", SimpleNamespace(content_as={dict: {"a": 1}})
            ),
        )
        assert result == {"a": 1}
        collection.get.assert_called_once_with("doc1")

    def test_with_expiry_wraps_content_and_expiry(self) -> None:
        when = datetime.now(UTC) + timedelta(seconds=300)
        result, collection = _run(
            get_document_by_id,
            with_expiry=True,
            configure=lambda c: setattr(
                c.get,
                "return_value",
                SimpleNamespace(content_as={dict: {"a": 1}}, expiry_time=when),
            ),
        )
        assert result["content"] == {"a": 1}
        assert 280 <= result["expiry"]["seconds_remaining"] <= 300
        options = collection.get.call_args.args[-1]
        assert isinstance(options, GetOptions)
        assert dict(options)["with_expiry"] is True

    def test_no_ttl_reports_null_expiry(self) -> None:
        result, _ = _run(
            get_document_by_id,
            with_expiry=True,
            configure=lambda c: setattr(
                c.get,
                "return_value",
                SimpleNamespace(content_as={dict: {"a": 1}}, expiry_time=None),
            ),
        )
        assert result == {"content": {"a": 1}, "expiry": None}


class _Proxy:
    def __init__(self, values):
        self._values = values

    def __getitem__(self, _transform):
        return lambda index: self._values[index]


class TestLookupSubdocumentExpiry:
    def test_default_adds_no_spec_and_no_key(self) -> None:
        result, collection = _run(
            lookup_subdocument,
            get_paths=["a"],
            configure=lambda c: setattr(
                c.lookup_in,
                "return_value",
                SimpleNamespace(content_as=_Proxy({0: "v"})),
            ),
        )
        assert len(collection.lookup_in.call_args.args[1]) == 1
        assert "expiry" not in result

    def test_with_expiry_reads_the_exptime_xattr_last(self) -> None:
        epoch = int((datetime.now(UTC) + timedelta(seconds=200)).timestamp())
        result, collection = _run(
            lookup_subdocument,
            get_paths=["a"],
            with_expiry=True,
            configure=lambda c: setattr(
                c.lookup_in,
                "return_value",
                SimpleNamespace(content_as=_Proxy({0: "v", 1: epoch})),
            ),
        )
        assert len(collection.lookup_in.call_args.args[1]) == 2
        assert result["get"] == {"a": {"value": "v"}}
        assert 180 <= result["expiry"]["seconds_remaining"] <= 200

    def test_no_ttl_reports_null(self) -> None:
        result, _ = _run(
            lookup_subdocument,
            get_paths=["a"],
            with_expiry=True,
            configure=lambda c: setattr(
                c.lookup_in,
                "return_value",
                SimpleNamespace(content_as=_Proxy({0: "v", 1: 0})),
            ),
        )
        assert result["expiry"] is None
