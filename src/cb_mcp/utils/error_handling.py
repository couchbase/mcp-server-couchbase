"""
Error shortening for tool failures.

Some exceptions reach FastMCP with a huge ``str()``: a SQL++ parse error lists
every grammar alternative, an SDK error dumps the statement and bound vectors.
FastMCP puts that text into the MCP error result verbatim. Tools shorten the
errors they catch themselves with :func:`error_message`; this wrapper covers
everything they don't (for example the write-guard parse in
``run_sql_plus_plus_query``).

It changes the text only. A failure whose message is already short is re-raised
as the original exception, so types, audit classification and the result shape
are untouched. Only an over-long or SDK-context message is replaced, by a
``RuntimeError`` carrying the short form, chained to the original.
"""

import functools
import inspect
from collections.abc import Callable

from .responses import error_message


def _shortened(error: Exception) -> Exception | None:
    """A short stand-in for ``error``, or ``None`` if its message is already fine."""
    short = error_message(error)
    if short == str(error):
        return None
    return RuntimeError(short)


def wrap_with_error_shortening(fn: Callable) -> Callable:
    """Wrap a tool so an over-long failure message is shortened before FastMCP sees it."""

    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def async_wrapper(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except Exception as e:
                replacement = _shortened(e)
                if replacement is None:
                    raise
                raise replacement from e

        return async_wrapper

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            replacement = _shortened(e)
            if replacement is None:
                raise
            raise replacement from e

    return wrapper
