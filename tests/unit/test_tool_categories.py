"""Tool categories: disabling or confirming a whole group of tools by name.

Spec-level checks run over every ``ServerSpec`` this distribution ships, so a
new tool that is not put in a category fails here rather than silently being
impossible to disable by category.
"""

import logging
import tempfile
from pathlib import Path

import pytest
from _all_specs import ALL_SPECS

from cb_mcp.core.spec import ToolSet
from cb_mcp.tool_registration import prepare_tools_for_registration
from cb_mcp.utils.config import parse_tool_names

# ---------------------------------------------------------------------------
# Category definitions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("spec", ALL_SPECS, ids=lambda spec: spec.id)
def test_every_tool_is_in_exactly_one_category(spec):
    categories = spec.tools.category_tool_names
    assert categories, f"{spec.id} declares no categories"

    seen: dict[str, str] = {}
    for category, names in categories.items():
        for name in names:
            assert name not in seen, (
                f"{name} is in both {seen[name]!r} and {category!r}"
            )
            seen[name] = category

    uncategorized = spec.tools.all_tool_names - set(seen)
    assert not uncategorized, (
        f"{spec.id}: tool(s) not in any category: {sorted(uncategorized)}. "
        "Add them to the categories in that server's TOOL_SET."
    )


@pytest.mark.parametrize("spec", ALL_SPECS, ids=lambda spec: spec.id)
def test_category_names_are_kebab_case(spec):
    for category in spec.tools.categories:
        assert category == category.lower()
        assert "_" not in category and " " not in category


def _tool_a():
    pass


def _tool_b():
    pass


def test_toolset_rejects_category_with_unknown_tool():
    with pytest.raises(ValueError, match="not in this ToolSet"):
        ToolSet(read_only=(_tool_a,), categories={"group": (_tool_b,)})


def test_toolset_rejects_category_named_like_a_tool():
    with pytest.raises(ValueError, match="collide"):
        ToolSet(read_only=(_tool_a,), categories={"_tool_a": (_tool_a,)})


# ---------------------------------------------------------------------------
# parse_tool_names with categories
# ---------------------------------------------------------------------------

VALID = {"get_document_by_id", "upsert_document_by_id", "run_search", "list_indexes"}
CATEGORIES = {
    "document-kv": {"get_document_by_id", "upsert_document_by_id"},
    "search": {"run_search", "drop_search_index"},  # drop_search_index not loaded
}


def test_category_expands_to_its_tools():
    assert parse_tool_names("document-kv", VALID, CATEGORIES) == {
        "get_document_by_id",
        "upsert_document_by_id",
    }


def test_category_and_tool_names_mix():
    assert parse_tool_names("document-kv,list_indexes", VALID, CATEGORIES) == {
        "get_document_by_id",
        "upsert_document_by_id",
        "list_indexes",
    }


def test_category_skips_unloaded_tools_without_warning(caplog):
    with caplog.at_level(logging.WARNING):
        assert parse_tool_names("search", VALID, CATEGORIES) == {"run_search"}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_category_from_file():
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
        f.write("# whole groups\ndocument-kv\n\nlist_indexes\n")
    try:
        assert parse_tool_names(f.name, VALID, CATEGORIES) == {
            "get_document_by_id",
            "upsert_document_by_id",
            "list_indexes",
        }
    finally:
        Path(f.name).unlink()


def test_unknown_category_warns_with_suggestion_and_valid_categories(caplog):
    with caplog.at_level(logging.WARNING):
        result = parse_tool_names("document_kv", VALID, CATEGORIES)
    assert result == set()
    assert "document_kv" in caplog.text
    assert "did you mean document-kv" in caplog.text
    assert "Valid categories" in caplog.text


def test_log_messages_name_the_setting(caplog):
    """Both settings share this parser, so each line must say which it is for."""
    with caplog.at_level(logging.INFO):
        parse_tool_names(
            "document-kv,typo", VALID, CATEGORIES, setting="CB_MCP_DISABLED_TOOLS"
        )
    assert "Category 'document-kv' in CB_MCP_DISABLED_TOOLS expands" in caplog.text
    assert "name(s) in CB_MCP_DISABLED_TOOLS: ['typo']" in caplog.text


def test_log_messages_name_the_setting_and_file(caplog):
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
        f.write("typo\n")
    try:
        with caplog.at_level(logging.WARNING):
            parse_tool_names(
                f.name,
                VALID,
                CATEGORIES,
                setting="CB_MCP_CONFIRMATION_REQUIRED_TOOLS",
            )
        assert f"in CB_MCP_CONFIRMATION_REQUIRED_TOOLS (file {f.name})" in caplog.text
    finally:
        Path(f.name).unlink()


@pytest.mark.parametrize("spec", ALL_SPECS, ids=lambda spec: spec.id)
def test_registration_labels_each_setting(spec, caplog):
    category = next(iter(spec.tools.categories))
    with caplog.at_level(logging.INFO):
        prepare_tools_for_registration(
            spec,
            read_only_mode=False,
            disabled_tools=f"{category},typo1",
            confirmation_required_tools=f"{category},typo2",
        )
    assert "in CB_MCP_DISABLED_TOOLS: ['typo1']" in caplog.text
    assert "in CB_MCP_CONFIRMATION_REQUIRED_TOOLS: ['typo2']" in caplog.text


def test_categories_are_ignored_when_not_given():
    """Callers that pass no categories keep the old tool-names-only behaviour."""
    assert parse_tool_names("document-kv", VALID) == set()


# ---------------------------------------------------------------------------
# Registration end to end
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("spec", ALL_SPECS, ids=lambda spec: spec.id)
@pytest.mark.parametrize("read_only_mode", [True, False])
def test_disabling_a_category_removes_all_its_loaded_tools(spec, read_only_mode):
    for category, names in spec.tools.category_tool_names.items():
        tools, _, disabled = prepare_tools_for_registration(
            spec,
            read_only_mode=read_only_mode,
            disabled_tools=category,
            confirmation_required_tools=None,
        )
        registered = {t.__name__ for t in tools}
        loaded = {
            t.__name__ for t in spec.tools.tools_for(read_only_mode=read_only_mode)
        }
        assert not (registered & names), category
        assert disabled == names & loaded, category
        assert registered == loaded - names, category


@pytest.mark.parametrize("spec", ALL_SPECS, ids=lambda spec: spec.id)
def test_confirmation_accepts_a_category(spec):
    category, names = next(iter(spec.tools.category_tool_names.items()))
    _, confirmation, _ = prepare_tools_for_registration(
        spec,
        read_only_mode=False,
        disabled_tools=None,
        confirmation_required_tools=category,
    )
    assert confirmation == names
