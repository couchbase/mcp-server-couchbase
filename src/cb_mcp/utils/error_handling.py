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

from .constants import MAX_ERROR_MESSAGE_LENGTH
from .responses import error_message


def _shortened(
    error: Exception, formatter: Callable[[Exception], str] | None = None
) -> Exception | None:
    """A short stand-in for ``error``, or ``None`` if its message is already fine.

    With a ``formatter`` (a tool's own, from ``ServerSpec.error_formatters``),
    its text replaces the message, unless it is the same as ``str(error)``, in
    which case the original exception is kept so its type is unchanged.

    Without one, an error with an ``error_context`` is an SDK dump, so it is
    always condensed without ever being stringified. Anything else is
    stringified once and left alone unless it is over the cap.
    """
    if formatter is not None:
        text = formatter(error)
        return None if text == str(error) else RuntimeError(text)
    if getattr(error, "error_context", None) is not None:
        return RuntimeError(error_message(error))
    text = str(error)
    if len(text) <= MAX_ERROR_MESSAGE_LENGTH:
        return None
    return RuntimeError(error_message(text))


def wrap_with_error_shortening(
    fn: Callable, formatter: Callable[[Exception], str] | None = None
) -> Callable:
    """Wrap a tool so an over-long failure message is shortened before FastMCP sees it.

    ``formatter``, when given, decides the message for this tool instead of the
    shared rule; see :func:`_shortened`.
    """

    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def async_wrapper(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except Exception as e:
                replacement = _shortened(e, formatter)
                if replacement is None:
                    raise
                raise replacement from e

        return async_wrapper

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            replacement = _shortened(e, formatter)
            if replacement is None:
                raise
            raise replacement from e

    return wrapper
