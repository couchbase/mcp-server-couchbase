"""Helpers that turn tool arguments into Couchbase SDK options for KV calls."""

from datetime import UTC, datetime, timedelta
from typing import Any

from couchbase.durability import ServerDurability
from couchbase.exceptions import (
    CasMismatchException,
    CouchbaseException,
    DurabilityImpossibleException,
    DurabilitySyncWriteAmbiguousException,
)

from ...utils.responses import error_message, tool_error
from .cas_utils import cas_error, result_cas, with_cas  # noqa: F401
from .constants import DURABILITY_LEVELS


class KvOptionError(ValueError):
    """An invalid KV write option, carrying the PRD error code for the caller."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


def kv_error_message(error: Exception | str) -> str:
    """Condense a KV or sub-document failure into ``ExceptionName: message``.

    ``str()`` of a Couchbase SDK key-value exception embeds its error context: the
    data node and MCP host addresses and the SDK build path (DA-2573). The KV
    tools report only the exception name and the SDK's message instead. Anything
    that is not an SDK exception (an argument error, a plain string) goes through
    the shared ``error_message`` unchanged.

    This is used only by the KV tools, so the error output of every other tool
    (query, search, index and collection management) is not affected.
    """
    if isinstance(error, CouchbaseException):
        name = type(error).__name__
        try:
            detail = error.message
        except Exception:
            detail = None
        return error_message(f"{name}: {detail}" if detail else name)
    return error_message(error)


def kv_error(error: Exception) -> dict[str, Any]:
    """Build a tool_error envelope, adding a stable ``code`` when one applies.

    The envelope is extended, not replaced: ``error`` still carries the message
    and ``code`` lets an agent pick the right recovery (fix an argument, lower
    the durability level, re-read to see whether an ambiguous write committed)
    instead of retrying blindly.
    """
    if isinstance(error, CasMismatchException):
        return cas_error(error)
    code = getattr(error, "code", None)
    if not isinstance(code, str):
        if isinstance(error, DurabilityImpossibleException):
            code = "durability_impossible"
        elif isinstance(error, DurabilitySyncWriteAmbiguousException):
            code = "sync_write_ambiguous"
        else:
            code = None
    message = kv_error_message(error)
    if code:
        return tool_error(message, cause=error, code=code)
    return tool_error(message, cause=error)


def sdk_kv_options(
    option_cls: Any,
    durability: str | None = None,
    expiry_seconds: int | None = None,
    preserve_expiry: bool = False,
) -> Any:
    """Build an SDK options object for a KV write, or None if nothing is set.

    Returning None when no option is requested keeps the call path identical
    to the one used before these parameters existed, so default behavior is
    unchanged.

    preserve_expiry keeps a document's existing TTL through a write that does
    not set one. It cannot be combined with expiry_seconds.

    Raises KvOptionError (a ValueError) for an unknown durability level, a
    negative expiry, or expiry_seconds together with preserve_expiry, so the
    calling tool can report an actionable message rather than handing an
    invalid value to the SDK.
    """
    kwargs: dict[str, Any] = {}

    if preserve_expiry and expiry_seconds is not None:
        raise KvOptionError(
            "expiry_seconds and preserve_expiry cannot be used together: "
            "set a new expiry, or keep the existing one",
            "invalid_expiry",
        )

    if durability is not None:
        level = DURABILITY_LEVELS.get(durability)
        if level is None:
            raise KvOptionError(
                f"durability must be one of {sorted(DURABILITY_LEVELS)}; "
                f"got {durability!r}",
                "invalid_durability_level",
            )
        # The SDK reads the ``durability`` option key and derives the
        # wire-level durability_level from it. ``durability_level`` is not a
        # supported option key: the Options classes are unvalidated dict
        # subclasses, so passing it is accepted and then silently dropped,
        # which would turn the guarantee into a no-op.
        kwargs["durability"] = ServerDurability(level=level)

    if expiry_seconds is not None:
        if expiry_seconds < 0:
            raise KvOptionError(
                f"expiry_seconds must be zero or positive; got {expiry_seconds}",
                "invalid_expiry",
            )
        # Couchbase treats an expiry of 0 as "no expiry", which is also how
        # the SDK interprets a zero timedelta, so 0 clears an existing TTL.
        kwargs["expiry"] = timedelta(seconds=expiry_seconds)

    if preserve_expiry:
        kwargs["preserve_expiry"] = True

    if not kwargs:
        return None
    return option_cls(**kwargs)


def expiry_info(expires_at: datetime | int | None) -> dict[str, Any] | None:
    """Describe a document's expiry for a tool response, or None if it has none.

    Accepts the datetime the SDK reports (``GetResult.expiry_time``, naive local time) or the raw
    epoch seconds of the ``$document.exptime`` virtual xattr, where 0 means "no
    expiry". Returns both the absolute time and the seconds remaining, because an
    agent reading a TTL needs the second and a caller comparing timestamps needs
    the first; ``seconds_remaining`` is computed from the server-reported expiry
    and this process's clock, so it is approximate if the clocks differ.
    """
    if expires_at is None or expires_at == 0:
        return None
    if isinstance(expires_at, int):
        expires_at = datetime.fromtimestamp(expires_at, tz=UTC)
    elif expires_at.tzinfo is None:
        # The SDK builds expiry_time with datetime.fromtimestamp(), a *naive*
        # datetime in the machine's local timezone - not UTC. astimezone() on a
        # naive value interprets it as local time, which is what it is.
        expires_at = expires_at.astimezone()
    remaining = int((expires_at - datetime.now(UTC)).total_seconds())
    return {
        "expires_at": expires_at.astimezone(UTC).isoformat(),
        "seconds_remaining": max(0, remaining),
    }
