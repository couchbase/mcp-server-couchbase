"""Helpers that turn a CAS argument into Couchbase SDK options for KV calls."""

from typing import Any

from couchbase.exceptions import CasMismatchException

from ...utils.responses import tool_error


def parse_cas(cas: str) -> int:
    """Parse a CAS value supplied as a decimal string into an int.

    CAS crosses the tool boundary as a *string* because it is an unsigned
    64-bit value: above 2**53 a JSON number round-trip silently alters it, and
    a concurrency guard built on an altered CAS is worse than none at all - it
    would fail against the very revision it was meant to match.

    Validation is strict rather than relying on int(), which would accept
    "1_0", " 10 " and "+10". Tool parameters are LLM-generated, so a value
    that looks plausible but means something else is exactly the failure mode
    worth closing here.
    """
    if not isinstance(cas, str) or not cas.isdigit():
        raise ValueError(
            "cas must be a decimal string of an unsigned 64-bit integer "
            f"(digits only); got {cas!r}"
        )
    parsed = int(cas)
    if parsed == 0:
        # The SDK treats a CAS of 0 as the sentinel for "no CAS check", so a
        # zero here would turn a guarded write into an unconditional one while
        # still looking guarded to the caller. Zero is never a CAS returned for
        # an existing document, so no legitimate caller reaches this.
        raise ValueError(
            "cas must be a CAS value read from an existing document; 0 means "
            '"no CAS check" to the SDK and would make this write unconditional'
        )
    if parsed >= 2**64:
        raise ValueError(f"cas must fit in an unsigned 64-bit integer; got {parsed}")
    return parsed


def cas_options(option_cls: Any, cas: str | None) -> Any:
    """Build an SDK options object carrying a CAS, or None if none is given.

    Returning None when no CAS is requested keeps the call path identical to
    the one used before this parameter existed, so unguarded writes behave
    exactly as they did.
    """
    if cas is None:
        return None
    return option_cls(cas=parse_cas(cas))


def add_cas_option(options: Any, option_cls: Any, cas: str | None) -> Any:
    """Add a CAS to options built elsewhere, or return them unchanged if none is given.

    Lets a tool combine a CAS with other options (durability, expiry) into one SDK
    options object. ``options`` may be None, in which case a new ``option_cls`` is
    created, so the no-options call path stays unchanged when nothing is requested.
    """
    if cas is None:
        return options
    parsed = parse_cas(cas)
    if options is None:
        return option_cls(cas=parsed)
    options["cas"] = parsed
    return options


def result_cas(result: Any) -> str | None:
    """Return a result's CAS as a decimal string, or None when it has none.

    A CAS of 0 means the server supplied none (nothing to guard against), and is
    reported as None so callers omit the key rather than emit a meaningless 0.
    """
    cas = getattr(result, "cas", 0)
    return str(cas) if cas else None


def with_cas(response: dict[str, Any], result: Any) -> dict[str, Any]:
    """Add ``cas`` to a response when the result carries one."""
    cas = result_cas(result)
    if cas is not None:
        response["cas"] = cas
    return response


CAS_MISMATCH_HINT = (
    "the document changed since it was read; re-read it, recompute the change "
    "and retry with the new cas. Do not retry with the same cas or fall back to "
    "an unconditional write"
)


def cas_error(error: Exception) -> dict[str, Any]:
    """Build a tool_error envelope, with code ``cas_mismatch`` for a stale CAS.

    The envelope is extended, not replaced: ``error`` still carries the message,
    and ``code`` lets an agent tell "someone else changed it, re-read" apart
    from a generic failure.
    """
    if isinstance(error, CasMismatchException):
        return tool_error(f"cas_mismatch: {CAS_MISMATCH_HINT}", code="cas_mismatch")
    return tool_error(error)
