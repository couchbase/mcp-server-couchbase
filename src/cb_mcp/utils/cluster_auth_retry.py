"""Recover once when the cluster rejects the server's cached credential.

A cluster-JWT provider caches its token and renews it on its own expiry
estimate. The cluster can stop accepting a token before that estimate says so:
clock skew between hosts, the authorization server rotating its signing key
out of the JWKS, or the cluster's JWT settings changing. Without recovery,
every tool call then fails the same way until the cached token happens to
expire or the process restarts.

:func:`wrap_with_cluster_auth_retry` wraps a tool so that when a call fails
because the cluster *rejected the credential*, it tells the active provider
to discard its cached token and runs the call once more, which makes the
provider fetch a fresh one. A second rejection propagates unchanged.

A failure counts whether the tool raised it or reported it as data: many
tools catch the error and return ``tool_error(...)``. Those exceptions are
captured as they are passed to ``tool_error`` (see
``cb_mcp.utils.responses.capture_tool_failures``), so a rejection is
recognised either way. On a retry after a reported failure, the second
call's result (success or failure envelope) is what the caller gets.

Retrying is safe because an authentication rejection means the cluster
refused the request before acting on it: no partial write can be repeated.
Authorization failures — a valid identity lacking a role (HTTP 403, SQL++
13014) — are deliberately *not* retried: a fresh token for the same identity
would be refused the same way.

Opt-in per provider through the optional capability
:data:`CLUSTER_AUTH_REJECTED_CAPABILITY`. A provider without it (static
username/password, mTLS) gets no retry: there is nothing to refresh, and
re-sending a rejected password would only add a lockout attempt.

Shared module: it must not import the Couchbase SDK (see
``tests/unit/test_sdk_isolation.py``), so SDK errors are recognised by name
and by their error context's attributes.
"""

from __future__ import annotations

import functools
import inspect
import logging
from collections.abc import Callable, Iterable, Iterator
from typing import Any

import httpx
from fastmcp import Context

from .constants import LOGGER_NAMESPACE
from .context import get_cluster_provider
from .responses import capture_tool_failures

logger = logging.getLogger(f"{LOGGER_NAMESPACE}.utils.cluster_auth_retry")

#: Optional provider capability: ``on_cluster_auth_rejected() -> bool``.
#: Discards the cached credential for the current caller and returns True when
#: the next attempt will use a different one (so a retry is worth making).
CLUSTER_AUTH_REJECTED_CAPABILITY = "on_cluster_auth_rejected"

#: SDK exception raised when KV (OAUTHBEARER) authentication is refused.
_SDK_AUTHENTICATION_EXCEPTION = "AuthenticationException"
#: SQL++ "Error authorizing against cluster ... Failure to authenticate user":
#: the query service could not authenticate the credential it was given.
_QUERY_AUTHENTICATION_FAILURE = 2120
#: How a REST 401 reads once a tool has turned it into text. The REST tools
#: fail over across nodes and report the per-node errors as a message
#: (``Failed to reach any host ...: Client error '401 Unauthorized' for url
#: ...``), so the original ``httpx.HTTPStatusError`` is not always in the
#: chain. These are the two exact envelopes this codebase produces: httpx's
#: ``raise_for_status`` text and the tools' own ``<path> rejected the request
#: (401)``. Matched only when no structured error is in the chain, since SDK
#: error text embeds the SQL++ statement and its parameters.
_REST_401_MARKERS = (
    "Client error '401 Unauthorized' for url",
    "rejected the request (401)",
)


def _chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _is_sdk_error(exc: BaseException) -> bool:
    return (type(exc).__module__ or "").startswith("couchbase")


def _sdk_rejection(exc: BaseException) -> bool:
    if type(exc).__name__ == _SDK_AUTHENTICATION_EXCEPTION:
        return True
    context = getattr(exc, "context", None) or getattr(exc, "error_context", None)
    return getattr(context, "first_error_code", None) == _QUERY_AUTHENTICATION_FAILURE


def is_cluster_auth_rejection(exc: BaseException) -> bool:
    """True when ``exc`` (or anything it was raised from) means the cluster
    refused the credential itself, as opposed to refusing an operation.

    Structured evidence decides when there is any: an SDK exception in the
    chain is classified by its type and error code only, an HTTP status error
    by its status. Message text is consulted only for chains with neither,
    and only for the exact REST envelopes in ``_REST_401_MARKERS``.
    """
    chain = list(_chain(exc))
    sdk_errors = [e for e in chain if _is_sdk_error(e)]
    if sdk_errors:
        return any(_sdk_rejection(e) for e in sdk_errors)
    http_errors = [e for e in chain if isinstance(e, httpx.HTTPStatusError)]
    if http_errors:
        return any(
            e.response.status_code == httpx.codes.UNAUTHORIZED for e in http_errors
        )
    return any(marker in str(e) for e in chain for marker in _REST_401_MARKERS)


def _find_ctx(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Context | None:
    for value in (*args, *kwargs.values()):
        if isinstance(value, Context):
            return value
    return None


def _discard_rejected_credential(ctx: Context | None, tool_name: str) -> bool:
    """Ask the provider to drop its credential. True if a retry is worthwhile."""
    if ctx is None:
        return False
    try:
        provider = get_cluster_provider(ctx)
    except Exception:  # no lifespan context (e.g. a direct unit-test call)
        return False
    discard = getattr(provider, CLUSTER_AUTH_REJECTED_CAPABILITY, None)
    if discard is None or not discard():
        return False
    logger.warning(
        "Cluster rejected the cached credential during %s; discarded it and "
        "retrying once with a fresh token",
        tool_name,
    )
    return True


def wrap_with_cluster_auth_retry(func: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a tool to retry once after the cluster rejects its credential.

    ``functools.wraps`` keeps the name, docstring and signature, so FastMCP
    derives the same schema. Any other exception propagates unchanged.
    """
    name = func.__name__

    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            with capture_tool_failures() as reported:
                try:
                    result = await func(*args, **kwargs)
                except Exception as exc:
                    if not _should_retry(exc, (), args, kwargs, name):
                        raise
                else:
                    if not _should_retry(None, reported, args, kwargs, name):
                        return result
            return await func(*args, **kwargs)

        return async_wrapper

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with capture_tool_failures() as reported:
            try:
                result = func(*args, **kwargs)
            except Exception as exc:
                if not _should_retry(exc, (), args, kwargs, name):
                    raise
            else:
                if not _should_retry(None, reported, args, kwargs, name):
                    return result
        return func(*args, **kwargs)

    return wrapper


def _should_retry(
    raised: BaseException | None,
    reported: Iterable[BaseException],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    tool_name: str,
) -> bool:
    """True when the call failed on a rejected credential and the provider
    discarded it, so one more attempt will use a fresh one."""
    failures = [raised] if raised is not None else list(reported)
    if not any(is_cluster_auth_rejection(f) for f in failures):
        return False
    return _discard_rejected_credential(_find_ctx(args, kwargs), tool_name)
