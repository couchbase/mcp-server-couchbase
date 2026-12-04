"""Click validators for CLI parameters.

These thin wrappers exist so multiple ``@click.command`` entrypoints can share identical
validation and fallback behaviour for common flags without re-implementing
the glue. The framework-agnostic parsing helpers live in
:mod:`cb_mcp.utils.logging`; this module keeps the ``click`` import isolated
to the layer that actually needs it.

Usage::

    @click.option("--log-level", callback=validate_log_level, ...)
    @click.option("--log-sinks", callback=validate_log_sinks, ...)
"""

from logging import getLogger

import click
from click.core import ParameterSource

from .constants import LOGGER_NAMESPACE
from .logging import (
    ParsedLogLevel,
    ParsedLogSinks,
    parse_log_level,
    parse_log_sinks,
)

logger = getLogger(f"{LOGGER_NAMESPACE}.utils.cli")


class EnvAwareBool(click.types.BoolParamType):
    """Click's ``BOOL`` type, but an invalid value read from the environment
    names the environment variable rather than only the CLI flag.

    Click converts the value before any ``callback`` runs, so a callback cannot
    reword the error; the type is the only place to do it. Click records the
    parameter's source before converting, which is how the environment case is
    told apart from a value passed on the command line.
    """

    def convert(self, value, param, ctx):  # type: ignore[override]
        try:
            return super().convert(value, param, ctx)
        except click.BadParameter as e:
            if (
                ctx is None
                or param is None
                or not param.envvar
                or param.name is None
                or ctx.get_parameter_source(param.name)
                is not ParameterSource.ENVIRONMENT
            ):
                raise
            envvar = param.envvar if isinstance(param.envvar, str) else param.envvar[0]
            raise click.BadParameter(
                e.message,
                ctx=ctx,
                param=param,
                param_hint=f"'{envvar}' (environment variable for '{param.opts[0]}')",
            ) from None


def validate_log_level(
    ctx: click.Context, param: click.Parameter, value: str
) -> ParsedLogLevel:
    """Click callback for ``--log-level``.

    Delegates to :func:`parse_log_level`, which falls back to the default
    level on invalid input and returns the original token so
    ``configure_logging`` can surface an error record once handlers are wired.
    """
    return parse_log_level(value)


def validate_log_sinks(
    ctx: click.Context, param: click.Parameter, value: str
) -> ParsedLogSinks:
    """Click callback for ``--log-sinks``.

    Delegates to :func:`parse_log_sinks`, which keeps valid tokens, collects
    invalid ones for later reporting, and falls back to the default sink set
    when nothing valid survives.
    """
    return parse_log_sinks(value)


def validate_max_query_result_size(
    ctx: click.Context, param: click.Parameter, value: int | None
) -> int | None:
    """Click callback for ``--operational-insights-query-result-max-size``.

    Passes the value through untouched; ``None`` (flag and environment
    variable unset) means *no limit* — an unconfigured server must not silently
    cap results.

    Clamping happens later, in ``GatingParams.from_click``, not here: callbacks
    run before ``configure_logging``, so a clamp warning emitted here would
    bypass the configured sinks and never reach a log file. Clamping rather
    than rejecting is still the deliberate choice — see
    ``MAX_MAX_QUERY_RESULT_SIZE`` in ``constants``: these servers are usually
    configured through container environment variables, where rejecting a bad
    value takes the deployment down while clamping only caps a result set.

    A non-numeric value never reaches here (Click's ``type=int`` rejects it
    first); the tolerant parsing in ``max_query_result_size_from`` covers the
    separate case of an embedding host that builds settings without the CLI.
    """
    return value


def validate_allowed_origins(
    ctx: click.Context, param: click.Parameter, value: str | None
) -> str | None:
    """Click callback for ``--allowed-origins``.

    Fails startup on a malformed list, naming every bad entry and why, rather
    than quietly enforcing a different list than the operator meant. Returns
    the raw string, not the parsed tuple: it is JSON-native, so it crosses the
    ``--workers`` process handoff unchanged and is parsed again in
    ``TransportParams``.
    """
    # Imported here, not at the top: origin_guard imports cb_mcp.utils (for its
    # constants), and this module is part of that package's import, so a
    # top-level import makes "import cb_mcp.core.origin_guard" circular.
    from ..core.origin_guard import (  # noqa: PLC0415
        OriginListError,
        parse_allowed_origins,
    )

    try:
        parse_allowed_origins(value)
    except OriginListError as e:
        raise click.BadParameter(
            f"{e}\n(set by --allowed-origins or CB_MCP_ALLOWED_ORIGINS)"
        ) from None
    return value


def validate_allowed_hosts(
    ctx: click.Context, param: click.Parameter, value: str | None
) -> str | None:
    """Click callback for ``--allowed-hosts``; see :func:`validate_allowed_origins`."""
    from ..core.origin_guard import (  # noqa: PLC0415 - circular at top level
        OriginListError,
        parse_allowed_hosts,
    )

    try:
        parse_allowed_hosts(value)
    except OriginListError as e:
        raise click.BadParameter(
            f"{e}\n(set by --allowed-hosts or CB_MCP_ALLOWED_HOSTS)"
        ) from None
    return value


def validate_log_path(ctx: click.Context, param: click.Parameter, value: str) -> str:
    """Click callback for ``--log-file`` (the base path for per-level files).

    Trims whitespace and rejects empty strings via :exc:`click.BadParameter`.
    Unlike level/sink validation, an empty path is structurally invalid (we
    have no way to interpret it) and warrants a loud rejection rather than a
    silent fallback. The Click default still applies when the flag is omitted
    entirely.
    """
    trimmed = value.strip() if value else ""
    if not trimmed:
        raise click.BadParameter(
            "path cannot be empty; either omit the flag to use the default, "
            "or provide a non-empty path."
        )
    return trimmed


def validate_scope_label(
    ctx: click.Context, param: click.Parameter, value: object
) -> str:
    """Click callback for the OAuth scope-label options
    (``--oauth-scope-read-label`` / ``--oauth-scope-write-label``).

    Returns the trimmed label when the operator supplies a usable, non-empty
    string. Otherwise it warns and falls back to the option's default — the
    canonical ``couchbase-mcp:read`` / ``couchbase-mcp:write`` scope. Click
    always delivers CLI/env input as ``str``, so in practice this guards
    blank/whitespace values; the ``isinstance`` check is defensive against a
    non-string default override or a programmatic caller.

    Unlike ``--log-file`` (which rejects empties loudly via ``BadParameter``),
    an unusable scope label is non-fatal — the server stays functional on the
    canonical default — so we warn and continue rather than abort startup.

    Note: callbacks run during Click argument parsing, before
    ``configure_logging`` wires the handlers, so this warning is emitted via
    Python logging's last-resort stderr handler. That is intentional — a
    misconfigured scope label should surface at startup regardless of the
    log-sink configuration.
    """
    default = param.default
    if isinstance(value, str) and value.strip():
        return value.strip()
    flag = param.opts[0] if param.opts else (param.name or "scope label")
    logger.warning(
        "Invalid value %r for %s; expected a non-empty string. "
        "Falling back to the default scope %r.",
        value,
        flag,
        default,
    )
    return default
