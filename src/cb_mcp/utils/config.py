import difflib
import logging
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from fastmcp import Context

from .constants import LOGGER_NAMESPACE

logger = logging.getLogger(f"{LOGGER_NAMESPACE}.utils.config")


def get_settings(ctx: Context) -> Mapping[str, Any]:
    """Return the settings mapping attached to the lifespan context.

    Settings live on ``AppContext.settings``, populated once by the CLI
    entrypoint when it builds the lifespan closure. Reading from ``ctx``
    keeps the values per-server-instance instead of a module global and
    works from FastMCP's threadpool workers.
    """
    return ctx.request_context.lifespan_context.settings


def _read_file_entries(file_path: Path) -> list[str] | None:
    """Entries from a file (one per line, ``#`` comments). ``None`` on error."""
    try:
        with open(file_path) as f:
            return [
                line.strip()
                for line in f
                if line.strip() and not line.strip().startswith("#")
            ]
    except OSError as e:
        logger.error(f"Failed to read tool names file {file_path.resolve()}: {e}")
        return None


def _resolve_entries(
    entries: list[str],
    valid_tool_names: set[str],
    categories: Mapping[str, Iterable[str]],
    source: str,
) -> set[str]:
    """Resolve tool and category names to the set of valid tool names.

    A category expands to its tools that are in ``valid_tool_names``. Write
    tools in a category are silently skipped under read-only mode: the
    operator named the category, not those tools, so there is nothing wrong
    to warn about.
    """
    tools: set[str] = set()
    invalid: set[str] = set()
    for name in entries:
        if name in valid_tool_names:
            tools.add(name)
        elif name in categories:
            expanded = set(categories[name]) & valid_tool_names
            logger.info(
                f"Category {name!r}{source} expands to tool(s): {sorted(expanded)}"
            )
            tools |= expanded
        else:
            invalid.add(name)

    if invalid:
        _warn_invalid(invalid, valid_tool_names, categories, source)
    logger.debug(f"Parsed tool names{source}: {tools}")
    return tools


def _warn_invalid(
    invalid: set[str],
    valid_tool_names: set[str],
    categories: Mapping[str, Iterable[str]],
    source: str,
) -> None:
    """Warn about unrecognised names, with close matches to help fix typos."""
    candidates = [*valid_tool_names, *categories]
    hints = []
    for name in sorted(invalid):
        matches = difflib.get_close_matches(name, candidates, n=3)
        if matches:
            hints.append(f"{name!r} (did you mean {', '.join(matches)}?)")
    message = f"Ignored invalid tool or category name(s){source}: {sorted(invalid)}."
    if hints:
        message += f" Suggestions: {'; '.join(hints)}."
    if categories:
        message += f" Valid categories: {sorted(categories)}."
    logger.warning(message)


def parse_tool_names(
    tool_names_input: str | None,
    valid_tool_names: set[str],
    categories: Mapping[str, Iterable[str]] | None = None,
    setting: str | None = None,
) -> set[str]:
    """
    Parse tool names from CLI argument or environment variable.

    Supported formats:
    1. Comma-separated string: "tool_1,tool_2"
    2. File path containing one tool name per line: "disabled_tools.txt"

    Each entry may be a tool name or, when ``categories`` is given, a category
    name, which stands for every tool in that category. The two can be mixed.

    Args:
        tool_names_input: Comma-separated tools/categories or file path
        valid_tool_names: Set of valid tool names to validate against
        categories: Category name -> tool names in that category
        setting: Name of the setting being parsed (e.g. "CB_MCP_DISABLED_TOOLS"),
            included in log messages so operators can tell which one they
            refer to when several settings use this parser.

    Returns:
        Set of valid tool names
    """
    if not tool_names_input:
        return set()

    categories = categories or {}
    value = tool_names_input.strip()
    source = f" in {setting}" if setting else ""

    # Check if it's a file path
    potential_path = Path(value)
    if potential_path.exists() and potential_path.is_file():
        entries = _read_file_entries(potential_path)
        if entries is None:
            return set()
        return _resolve_entries(
            entries,
            valid_tool_names,
            categories,
            f"{source} (file {potential_path})",
        )

    # Otherwise, treat as comma-separated
    entries = [part.strip() for part in value.split(",") if part.strip()]
    return _resolve_entries(entries, valid_tool_names, categories, source)
