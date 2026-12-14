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
``tests/unit/test_sdk_isolation.py``), so SDK errors are recognised by
class name and module rather than by ``isinstance``.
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

#: SDK exception raised when the cluster refuses the credential, for KV
#: (OAUTHBEARER) and SQL++ alike.
_SDK_AUTHENTICATION_EXCEPTION = "AuthenticationException"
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


def _error_chain(exc: BaseException) -> Iterator[BaseException]:
    """Yield ``exc`` and each exception it was raised from, outermost first.

    Tools often wrap the original failure (``raise RuntimeError(...) from e``),
    so the error that shows the credential was rejected may be several links
    down. Follows ``__cause__`` then ``__context__`` and stops on a cycle.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _is_couchbase_sdk_error(exc: BaseException) -> bool:
    """True when ``exc``'s class comes from the ``couchbase`` SDK package."""
    return (type(exc).__module__ or "").startswith("couchbase")


def _is_sdk_auth_failure(exc: BaseException) -> bool:
    """True when ``exc`` is the SDK's ``AuthenticationException``."""
    return type(exc).__name__ == _SDK_AUTHENTICATION_EXCEPTION


def is_cluster_auth_rejection(exc: BaseException) -> bool:
    """True when ``exc`` (or anything it was raised from) means the cluster
    refused the credential itself, as opposed to refusing an operation.

    Structured evidence decides when there is any: an SDK exception in the
    chain is classified by its type only, an HTTP status error by its status.
    Message text is consulted only for chains with neither, and only for the
    exact REST envelopes in ``_REST_401_MARKERS``.
    """
    chain = list(_error_chain(exc))
    sdk_errors = [e for e in chain if _is_couchbase_sdk_error(e)]
    if sdk_errors:
        return any(_is_sdk_auth_failure(e) for e in sdk_errors)
    http_errors = [e for e in chain if isinstance(e, httpx.HTTPStatusError)]
    if http_errors:
        return any(
            e.response.status_code == httpx.codes.UNAUTHORIZED for e in http_errors
        )
    return any(marker in str(e) for e in chain for marker in _REST_401_MARKERS)


def _tool_context(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Context | None:
    """Return the FastMCP ``Context`` among a tool call's arguments, if any."""
    for value in (*args, *kwargs.values()):
        if isinstance(value, Context):
            return value
    return None


def _discard_cached_token(ctx: Context | None, tool_name: str) -> bool:
    """Ask the active provider to drop its cached cluster token.

    Returns True when it did, so the next attempt will use a fresh token.
    False when there is no context, or the provider has no
    :data:`CLUSTER_AUTH_REJECTED_CAPABILITY` (static credentials: nothing to
    refresh), or it had nothing to drop.
    """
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
    """Wrap a tool so a rejected cluster credential is refreshed and the call
    retried once.

    The wrapped tool runs normally. If it fails, whether it raised or returned
    a ``tool_error`` envelope, and the failure is an authentication rejection
    (:func:`is_cluster_auth_rejection`), the provider is asked to discard its
    cached token. If it did, the tool runs a second time and that result or
    exception is returned as is. Otherwise, including every non-auth failure
    and providers without the capability, the first outcome is returned
    unchanged. Never more than one retry.

    Works for sync and async tools. ``functools.wraps`` keeps the name,
    docstring and signature, so FastMCP derives the same schema.
    """
    name = func.__name__

    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            with capture_tool_failures() as reported:
                try:
                    result = await func(*args, **kwargs)
                except Exception as exc:
                    if not _discard_token_if_rejected(exc, (), args, kwargs, name):
                        raise
                else:
                    if not _discard_token_if_rejected(
                        None, reported, args, kwargs, name
                    ):
                        return result
            return await func(*args, **kwargs)

        return async_wrapper

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with capture_tool_failures() as reported:
            try:
                result = func(*args, **kwargs)
            except Exception as exc:
                if not _discard_token_if_rejected(exc, (), args, kwargs, name):
                    raise
            else:
                if not _discard_token_if_rejected(None, reported, args, kwargs, name):
                    return result
        return func(*args, **kwargs)

    return wrapper


def _discard_token_if_rejected(
    raised: BaseException | None,
    reported: Iterable[BaseException],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    tool_name: str,
) -> bool:
    """Discard the cached token if the call failed on a rejected credential.

    ``raised`` is the exception the tool raised, or None when it returned;
    ``reported`` holds the exceptions it passed to ``tool_error``. Returns True
    when a token was discarded, meaning a retry will use a fresh one.
    """
    failures = [raised] if raised is not None else list(reported)
    if not any(is_cluster_auth_rejection(f) for f in failures):
        return False
    return _discard_cached_token(_tool_context(args, kwargs), tool_name)
