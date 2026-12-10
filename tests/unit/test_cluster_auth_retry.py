"""Retry-once when the cluster rejects the cached cluster credential.

Properties asserted:

* Only *authentication* rejections are retried (SDK AuthenticationException,
  SQL++ 2120, REST 401) — never authorization failures (403, SQL++ 13014),
  which a fresh token for the same identity would not change.
* At most one retry, and only when the provider discarded a credential.
* Providers without the capability (static credentials) get no retry.
* The JWT providers discard exactly the right token: the process token in
  client-credentials mode, only the calling user's JWT2 in exchange mode.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastmcp import Context

from cb_mcp.utils.cluster_auth_retry import (
    is_cluster_auth_rejection,
    wrap_with_cluster_auth_retry,
)
from providers.operational_jwt import (
    JwtOperationalClusterProvider,
    TokenExchangeOperationalClusterProvider,
)

# --- SDK exception look-alikes (the shared module must not import couchbase) --


class AuthenticationException(Exception):  # noqa: N818 - mirrors the SDK's name
    pass


class InternalServerFailureException(Exception):  # noqa: N818 - mirrors the SDK's name
    def __init__(self, code: int) -> None:
        super().__init__(f"query failed {code}")
        self.context = SimpleNamespace(first_error_code=code)


class UnAmbiguousTimeoutException(Exception):  # noqa: N818 - mirrors the SDK's name
    pass


for _cls in (
    AuthenticationException,
    InternalServerFailureException,
    UnAmbiguousTimeoutException,
):
    _cls.__module__ = "couchbase.exceptions"


#: Same class name as the SDK's, from another library: must not match.
_NOT_SDK_AUTH = type(
    "AuthenticationException", (Exception,), {"__module__": "otherlib"}
)


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://127.0.0.1:8091/pools/default")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError(f"{status}", request=request, response=response)


def _wrapped_by_tool(inner: Exception) -> RuntimeError:
    """How tools surface SDK errors: ``raise RuntimeError(msg) from e``."""
    try:
        raise RuntimeError("tool failed") from inner
    except RuntimeError as e:
        return e


class TestClassification:
    @pytest.mark.parametrize(
        "exc",
        [
            AuthenticationException("kv auth"),
            InternalServerFailureException(2120),
            _http_error(401),
            _wrapped_by_tool(AuthenticationException("kv auth")),
            _wrapped_by_tool(InternalServerFailureException(2120)),
            RuntimeError(
                "Failed to reach any host in ['127.0.0.1:8091']: Client error "
                "'401 Unauthorized' for url 'http://127.0.0.1:8091/pools/default'"
            ),
            ValueError("/pools/default/buckets rejected the request (401): "),
        ],
        ids=[
            "kv-auth",
            "query-2120",
            "rest-401",
            "kv-auth-chained",
            "query-2120-chained",
            "rest-401-failover-text",
            "rest-401-rejected-text",
        ],
    )
    def test_authentication_rejections_are_recognised(self, exc: Exception) -> None:
        assert is_cluster_auth_rejection(exc)

    @pytest.mark.parametrize(
        "exc",
        [
            _http_error(403),
            ValueError("/pools/default/buckets rejected the request (403): "),
            InternalServerFailureException(13014),  # missing query_select role
            UnAmbiguousTimeoutException("timed out"),
            RuntimeError("some unrelated failure"),
            _NOT_SDK_AUTH("same name, not from the SDK"),
        ],
        ids=[
            "rest-403",
            "rest-403-text",
            "query-13014",
            "timeout",
            "unrelated",
            "same-name-not-sdk",
        ],
    )
    def test_other_failures_are_not(self, exc: Exception) -> None:
        assert not is_cluster_auth_rejection(exc)


# --- the wrapper -----------------------------------------------------------


def _ctx(provider: Any) -> MagicMock:
    ctx = MagicMock(spec=Context)
    ctx.request_context.lifespan_context.cluster_provider = provider
    return ctx


class _Provider:
    def __init__(self, discard: bool = True) -> None:
        self.discards = 0
        self._discard = discard

    def on_cluster_auth_rejected(self) -> bool:
        self.discards += 1
        return self._discard


def _tool(outcomes: list[object]):
    calls: list[int] = []

    def tool(ctx: Context, bucket_name: str) -> object:
        calls.append(1)
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return tool, calls


class TestRetry:
    def test_rejection_discards_and_retries_once(self) -> None:
        provider = _Provider()
        tool, calls = _tool([AuthenticationException("stale"), "ok"])
        wrapped = wrap_with_cluster_auth_retry(tool)

        assert wrapped(_ctx(provider), bucket_name="b") == "ok"
        assert len(calls) == 2
        assert provider.discards == 1

    def test_second_rejection_propagates(self) -> None:
        provider = _Provider()
        tool, calls = _tool(
            [AuthenticationException("1"), AuthenticationException("2")]
        )

        with pytest.raises(AuthenticationException, match="2"):
            wrap_with_cluster_auth_retry(tool)(_ctx(provider), bucket_name="b")
        assert len(calls) == 2
        assert provider.discards == 1

    def test_authorization_failure_is_not_retried(self) -> None:
        provider = _Provider()
        tool, calls = _tool([_wrapped_by_tool(InternalServerFailureException(13014))])

        with pytest.raises(RuntimeError):
            wrap_with_cluster_auth_retry(tool)(_ctx(provider), bucket_name="b")
        assert len(calls) == 1
        assert provider.discards == 0

    def test_provider_without_capability_gets_no_retry(self) -> None:
        tool, calls = _tool([AuthenticationException("bad password")])

        with pytest.raises(AuthenticationException):
            wrap_with_cluster_auth_retry(tool)(_ctx(object()), bucket_name="b")
        assert len(calls) == 1

    def test_provider_declining_gets_no_retry(self) -> None:
        provider = _Provider(discard=False)
        tool, calls = _tool([AuthenticationException("x")])

        with pytest.raises(AuthenticationException):
            wrap_with_cluster_auth_retry(tool)(_ctx(provider), bucket_name="b")
        assert len(calls) == 1

    def test_call_without_ctx_gets_no_retry(self) -> None:
        calls: list[int] = []

        def tool(bucket_name: str) -> None:
            calls.append(1)
            raise AuthenticationException("x")

        with pytest.raises(AuthenticationException):
            wrap_with_cluster_auth_retry(tool)(bucket_name="b")
        assert len(calls) == 1

    def test_async_tool_is_retried(self) -> None:
        provider = _Provider()
        outcomes: list[object] = [_http_error(401), "ok"]

        async def tool(ctx: Context) -> object:
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        wrapped = wrap_with_cluster_auth_retry(tool)
        assert asyncio.run(wrapped(_ctx(provider))) == "ok"
        assert provider.discards == 1

    def test_signature_and_name_are_kept(self) -> None:
        tool, _ = _tool([])
        wrapped = wrap_with_cluster_auth_retry(tool)
        assert wrapped.__name__ == "tool"
        assert wrapped.__wrapped__ is tool  # type: ignore[attr-defined]


# --- provider hooks ----------------------------------------------------------


class TestProviderHooks:
    def test_client_credentials_drops_the_process_token(self) -> None:
        source = MagicMock()
        provider = JwtOperationalClusterProvider(settings={}, token_source=source)
        assert provider.on_cluster_auth_rejected() is True
        source.invalidate.assert_called_once_with()

    def test_token_exchange_drops_only_the_callers_token(self) -> None:
        exchanger = MagicMock()
        provider = TokenExchangeOperationalClusterProvider(
            settings={}, exchanger=exchanger
        )
        access = SimpleNamespace(token="jwt1", claims={"sub": "alice"}, expires_at=1)
        with patch("providers.operational_jwt.get_access_token", return_value=access):
            assert provider.on_cluster_auth_rejected() is True
        exchanger.invalidate.assert_called_once_with("alice", "jwt1")

    def test_token_exchange_without_caller_declines(self) -> None:
        exchanger = MagicMock()
        provider = TokenExchangeOperationalClusterProvider(
            settings={}, exchanger=exchanger
        )
        with patch("providers.operational_jwt.get_access_token", return_value=None):
            assert provider.on_cluster_auth_rejected() is False
        exchanger.invalidate.assert_not_called()


# --- failures reported as data (tool_error) ---------------------------------


class TestReportedFailures:
    """Regression (PR #389 review): many tools catch the SDK error and return
    ``tool_error(...)`` instead of raising, so the wrapper never saw the
    rejection, never discarded the token and never retried."""

    @staticmethod
    def _reporting_tool(outcomes: list[object]):
        from cb_mcp.utils.responses import tool_error, tool_success  # noqa: PLC0415

        calls: list[int] = []

        def tool(ctx: Context) -> dict:
            calls.append(1)
            outcome = outcomes.pop(0)
            if isinstance(outcome, tuple):  # (message, cause) as kv.py does
                return tool_error(outcome[0], cause=outcome[1])
            if isinstance(outcome, Exception):
                return tool_error(outcome)
            return tool_success(value=outcome)

        return tool, calls

    def test_reported_rejection_is_retried(self) -> None:
        provider = _Provider()
        tool, calls = self._reporting_tool([AuthenticationException("stale"), "ok"])
        result = wrap_with_cluster_auth_retry(tool)(_ctx(provider))
        assert result == {"success": True, "value": "ok"}
        assert len(calls) == 2
        assert provider.discards == 1

    def test_message_with_cause_is_recognised(self) -> None:
        provider = _Provider()
        tool, calls = self._reporting_tool(
            [("AuthenticationException: stale", AuthenticationException()), "ok"]
        )
        assert wrap_with_cluster_auth_retry(tool)(_ctx(provider))["success"]
        assert len(calls) == 2

    def test_reported_rest_401_is_retried(self) -> None:
        provider = _Provider()
        tool, calls = self._reporting_tool([_wrapped_by_tool(_http_error(401)), "ok"])
        assert wrap_with_cluster_auth_retry(tool)(_ctx(provider))["success"]
        assert len(calls) == 2

    def test_reported_authorization_failure_is_not_retried(self) -> None:
        provider = _Provider()
        tool, calls = self._reporting_tool([InternalServerFailureException(13014)])
        result = wrap_with_cluster_auth_retry(tool)(_ctx(provider))
        assert result["success"] is False
        assert len(calls) == 1
        assert provider.discards == 0

    def test_second_reported_rejection_is_returned(self) -> None:
        provider = _Provider()
        tool, calls = self._reporting_tool(
            [AuthenticationException("1"), AuthenticationException("2")]
        )
        result = wrap_with_cluster_auth_retry(tool)(_ctx(provider))
        assert result["success"] is False
        assert "2" in result["error"]
        assert len(calls) == 2
        assert provider.discards == 1

    def test_provider_declining_returns_the_failure(self) -> None:
        provider = _Provider(discard=False)
        tool, calls = self._reporting_tool([AuthenticationException("x")])
        assert wrap_with_cluster_auth_retry(tool)(_ctx(provider))["success"] is False
        assert len(calls) == 1

    def test_async_reported_rejection_is_retried(self) -> None:
        from cb_mcp.utils.responses import tool_error  # noqa: PLC0415

        provider = _Provider()
        outcomes: list[object] = [AuthenticationException("stale"), "ok"]

        async def tool(ctx: Context) -> object:
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                return tool_error(outcome)
            return outcome

        assert asyncio.run(wrap_with_cluster_auth_retry(tool)(_ctx(provider))) == "ok"
        assert provider.discards == 1

    def test_tool_error_outside_a_wrapped_call_is_unaffected(self) -> None:
        from cb_mcp.utils.responses import tool_error  # noqa: PLC0415

        assert tool_error(AuthenticationException("x"), code="c") == {
            "success": False,
            "error": "x",
            "code": "c",
        }

    def test_cause_is_not_added_to_the_envelope(self) -> None:
        from cb_mcp.utils.responses import tool_error  # noqa: PLC0415

        assert "cause" not in tool_error("msg", cause=AuthenticationException())


class TestRealKvToolReportsRejection:
    """End to end through a real KV tool: its except clause returns
    ``tool_error(kv_error_message(e), cause=e)``, and the wrapper retries."""

    def test_document_exists_rejection_is_retried(self) -> None:
        from couchbase.exceptions import (  # noqa: PLC0415
            AuthenticationException as SdkAuthenticationException,
        )

        from cb_mcp.tools.operational import kv  # noqa: PLC0415

        provider = _Provider()
        bucket = MagicMock()
        collection = bucket.scope.return_value.collection.return_value
        collection.exists.side_effect = [
            SdkAuthenticationException(),
            MagicMock(exists=False),
        ]
        with (
            patch.object(kv, "get_cluster_connection", return_value=MagicMock()),
            patch.object(kv, "connect_to_bucket", return_value=bucket),
        ):
            out = wrap_with_cluster_auth_retry(kv.document_exists_by_id)(
                _ctx(provider), "b", "s", "c", "doc"
            )
        assert out == {"exists": False}
        assert collection.exists.call_count == 2
        assert provider.discards == 1


class TestStructuredEvidenceWins:
    """Regression (PR #389 review): text matching ran before structured
    classification, and SDK error text embeds the SQL++ statement, so a query
    that merely *contained* "401 Unauthorized" was retried as an auth
    rejection."""

    QUERY = (
        "SELECT \"Client error '401 Unauthorized' for url\" AS s "
        "FROM `b` WHERE x = 'rejected the request (401)'"
    )

    def _sdk_query_error(self, code: int) -> Exception:
        err = InternalServerFailureException(code)
        err.args = (f"query failed {code}: statement={self.QUERY}",)
        return err

    def test_sdk_error_with_marker_in_query_text_is_not_a_rejection(self) -> None:
        assert not is_cluster_auth_rejection(self._sdk_query_error(13014))

    def test_tool_wrapped_sdk_error_with_marker_text_is_not_a_rejection(
        self,
    ) -> None:
        # Tools raise RuntimeError(str(e)) from e: the outer text carries the
        # query too, but the SDK error in the chain decides.
        inner = self._sdk_query_error(3000)
        try:
            raise RuntimeError(f"Query failed: {inner}") from inner
        except RuntimeError as outer:
            assert not is_cluster_auth_rejection(outer)

    def test_sdk_2120_is_still_a_rejection_whatever_the_text(self) -> None:
        assert is_cluster_auth_rejection(self._sdk_query_error(2120))

    def test_http_status_decides_over_text(self) -> None:
        err = _http_error(403)
        try:
            raise RuntimeError("Client error '401 Unauthorized' for url 'x'") from err
        except RuntimeError as outer:
            assert not is_cluster_auth_rejection(outer)

    def test_bare_401_phrase_is_not_enough(self) -> None:
        assert not is_cluster_auth_rejection(RuntimeError("401 Unauthorized"))

    def test_query_with_marker_is_not_retried(self) -> None:
        provider = _Provider()
        tool, calls = _tool([_wrapped_by_tool(self._sdk_query_error(13014))])
        with pytest.raises(RuntimeError):
            wrap_with_cluster_auth_retry(tool)(_ctx(provider), bucket_name="b")
        assert len(calls) == 1
        assert provider.discards == 0
