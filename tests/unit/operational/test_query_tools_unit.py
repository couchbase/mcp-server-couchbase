"""Unit tests for query tool helpers and runtime guards.

Covers behaviors that the integration suite cannot reach because they
require a real Couchbase cluster failure or a deliberately-crafted SQL++
statement to trigger a read-only block:

- run_sql_plus_plus_query: the ``readonly`` option sent in read-only mode, the
  server's write rejection mapped to ReadOnlyWriteBlockedError, and error
  propagation.
- explain_sql_plus_plus_query: empty-query validation and EXPLAIN prefixing.
- get_schema_for_collection / run_cluster_query: error propagation.
- _run_query_tool_with_empty_message: extra_payload merging on empty results.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastmcp import FastMCP
from jsonschema import validate

from cb_mcp.audit.exceptions import ReadOnlyWriteBlockedError
from cb_mcp.tools.operational.query import (
    _run_query_tool_with_empty_message,
    explain_sql_plus_plus_query,
    get_longest_running_queries,
    get_most_frequent_queries,
    get_queries_not_selective,
    get_queries_with_large_result_count,
    get_queries_with_largest_response_sizes,
    get_schema_for_collection,
    run_cluster_query,
    run_sql_plus_plus_query,
)
from cb_mcp.utils.sqlpp import safe_ident


def _make_ctx(*, read_only_mode: bool = True):
    """Build a fake Context wired with the read-only flag and a cluster stub.

    The cluster's `scope().query()` returns an iterable of rows so the tool
    body's `for row in result` loop works without a real SDK.
    """
    cluster = MagicMock()
    scope = MagicMock()
    cluster.bucket.return_value.scope.return_value = scope
    # Default: query returns no rows. Tests override scope.query as needed.
    scope.query.return_value = iter([])

    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context=SimpleNamespace(
                cluster_provider=SimpleNamespace(
                    get_cluster=lambda c: cluster,
                ),
                read_only_mode=read_only_mode,
            )
        )
    )
    return ctx, cluster, scope


def _readonly_violation() -> Exception:
    """The SDK error the Query Service raises for a write sent with ``readonly``."""
    error = Exception("streaming operation failed")
    error.error_context = SimpleNamespace(  # type: ignore[attr-defined]
        first_error_code=1000,
        first_error_message=(
            "The server or request is read-only and cannot accept this write statement."
        ),
    )
    return error


class TestRunSqlPlusPlusQueryReadOnly:
    """Read-only mode sends the ``readonly`` option; the server rejects writes."""

    def test_read_only_mode_sends_the_readonly_option(self) -> None:
        ctx, _, scope = _make_ctx(read_only_mode=True)

        run_sql_plus_plus_query(ctx, "b", "s", "SELECT 1")

        assert scope.query.call_args.kwargs["read_only"] is True

    def test_readonly_option_is_not_sent_when_writes_are_allowed(self) -> None:
        ctx, _, scope = _make_ctx(read_only_mode=False)

        run_sql_plus_plus_query(ctx, "b", "s", "UPDATE users SET age = 25")

        assert "read_only" not in scope.query.call_args.kwargs

    def test_named_parameters_are_forwarded_with_the_readonly_option(self) -> None:
        ctx, _, scope = _make_ctx(read_only_mode=True)

        run_sql_plus_plus_query(
            ctx, "b", "s", "SELECT * FROM users WHERE id = $id", {"id": 1}
        )

        kwargs = scope.query.call_args.kwargs
        assert kwargs["named_parameters"] == {"id": 1}
        assert kwargs["read_only"] is True

    def test_explain_of_a_write_runs_in_read_only_mode(self) -> None:
        """EXPLAIN only plans the statement; the server allows it under readonly."""
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.return_value = iter([{"plan": "..."}])

        result = run_sql_plus_plus_query(
            ctx, "b", "s", "EXPLAIN UPDATE users SET x = 1"
        )

        assert result == [{"plan": "..."}]
        scope.query.assert_called_once()

    @pytest.mark.parametrize(
        "query",
        [
            "UPDATE users SET age = 25 WHERE id = 1",
            "DELETE FROM users WHERE id = 1",
            "INSERT INTO users (KEY, VALUE) VALUES ('k', {})",
            "CREATE INDEX idx ON users(name)",
            "GRANT cluster_admin ON default TO attacker_user",
            "REVOKE query_select ON `travel-sample` FROM alice",
        ],
    )
    def test_server_rejection_is_reported_as_a_read_only_block(
        self, query: str
    ) -> None:
        """The server answers error 1000; the tool turns it into the usual refusal."""
        ctx, _, scope = _make_ctx(read_only_mode=True)
        violation = _readonly_violation()
        scope.query.side_effect = violation

        with pytest.raises(
            ReadOnlyWriteBlockedError, match="not allowed in read-only mode"
        ) as info:
            run_sql_plus_plus_query(ctx, "b", "s", query)

        assert isinstance(info.value, ValueError)
        assert info.value.__cause__ is violation

    def test_rejection_raised_while_streaming_rows_is_also_mapped(self) -> None:
        """The SDK streams results, so the error can surface during iteration."""
        ctx, _, scope = _make_ctx(read_only_mode=True)

        def rows():
            raise _readonly_violation()
            yield  # pragma: no cover - makes this a generator

        scope.query.return_value = rows()

        with pytest.raises(ReadOnlyWriteBlockedError):
            run_sql_plus_plus_query(ctx, "b", "s", "UPDATE users SET age = 25")

    def test_other_server_errors_are_not_reported_as_a_block(self) -> None:
        ctx, _, scope = _make_ctx(read_only_mode=True)
        error = Exception("dump")
        error.error_context = SimpleNamespace(  # type: ignore[attr-defined]
            first_error_code=3000, first_error_message="syntax error"
        )
        scope.query.side_effect = error

        with pytest.raises(RuntimeError, match="3000: syntax error"):
            run_sql_plus_plus_query(ctx, "b", "s", "SELEC 1")

    def test_writes_allowed_when_read_only_mode_false(self) -> None:
        """With read-only mode off, DML must pass through."""
        ctx, _, scope = _make_ctx(read_only_mode=False)
        scope.query.return_value = iter([])

        result = run_sql_plus_plus_query(ctx, "b", "s", "UPDATE users SET age = 25")
        assert result == []
        scope.query.assert_called_once()

    def test_select_returns_rows(self) -> None:
        """A SELECT query should collect all yielded rows into a list."""
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.return_value = iter([{"id": 1}, {"id": 2}])

        result = run_sql_plus_plus_query(ctx, "b", "s", "SELECT * FROM users")
        assert result == [{"id": 1}, {"id": 2}]

    def test_cluster_query_failure_propagates(self) -> None:
        """If the SDK raises during query execution, the error must propagate."""
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.side_effect = Exception("query timeout")

        with pytest.raises(Exception, match="query timeout"):
            run_sql_plus_plus_query(ctx, "b", "s", "SELECT 1")


class TestRunSqlPlusPlusQueryRawResults:
    """SELECT RAW / VALUE returns bare JSON values, not objects (DA-2240)."""

    def test_scalar_rows_pass_through(self) -> None:
        ctx, _, scope = _make_ctx(read_only_mode=False)
        scope.query.return_value = iter(["40-Mile Air", "Texas Wings", 7])

        result = run_sql_plus_plus_query(
            ctx, "b", "s", "SELECT RAW name FROM airline LIMIT 3"
        )

        assert result == ["40-Mile Air", "Texas Wings", 7]

    def test_output_schema_accepts_non_object_items(self) -> None:
        mcp = FastMCP("test")
        mcp.tool(run_sql_plus_plus_query)
        tool = asyncio.run(mcp.get_tool("run_sql_plus_plus_query"))

        # Must not raise: strings/numbers/arrays are valid result items.
        validate({"result": ["40-Mile Air", 3, [1, 2], {"a": 1}]}, tool.output_schema)


class TestExplainSqlPlusPlusQuery:
    """explain_sql_plus_plus_query input validation and EXPLAIN prefixing."""

    def test_empty_query_raises_value_error(self) -> None:
        """Empty / whitespace-only queries must be rejected before any work."""
        ctx, _, _ = _make_ctx(read_only_mode=True)

        with pytest.raises(ValueError, match="Query cannot be empty"):
            explain_sql_plus_plus_query(ctx, "b", "s", "   \n  \t ")

    def test_prepends_explain_when_missing(self) -> None:
        """A plain SELECT must be wrapped in EXPLAIN before execution."""
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.return_value = iter([{"plan": {"#operator": "Sequence"}}])

        result = explain_sql_plus_plus_query(ctx, "b", "s", "SELECT 1")

        assert result["explain_statement"] == "EXPLAIN SELECT 1"
        assert result["query"] == "SELECT 1"
        assert result["query_context"] == {"bucket_name": "b", "scope_name": "s"}

    def test_keeps_existing_explain_prefix(self) -> None:
        """If the caller already provided EXPLAIN, do not double-prefix."""
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.return_value = iter([{"plan": {"#operator": "Sequence"}}])

        result = explain_sql_plus_plus_query(ctx, "b", "s", "EXPLAIN SELECT 1")
        assert result["explain_statement"] == "EXPLAIN SELECT 1"


class TestGetSchemaForCollection:
    """get_schema_for_collection error propagation."""

    def test_propagates_underlying_failure(self) -> None:
        """Failures from INFER should be re-raised — the schema tool must
        not swallow connectivity / parsing errors."""
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.side_effect = Exception("infer failed")

        with pytest.raises(Exception, match="infer failed"):
            get_schema_for_collection(ctx, "b", "s", "users")

    def test_empty_schema_when_no_results(self) -> None:
        """If INFER returns no rows, schema should be the empty default."""
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.return_value = iter([])

        result = get_schema_for_collection(ctx, "b", "s", "users")
        assert result == {"collection_name": "users", "schema": []}

    def test_escapes_embedded_backtick_in_collection_name(self) -> None:
        """A collection_name containing a backtick must not be able to close
        the identifier early and inject a second SQL++ statement.
        """
        ctx, _, scope = _make_ctx(read_only_mode=False)
        scope.query.return_value = iter([])
        malicious_name = "x`; DELETE FROM `users"

        get_schema_for_collection(ctx, "b", "s", malicious_name)

        query = scope.query.call_args[0][0]
        assert query == "INFER `x``; DELETE FROM ``users`"


class TestSafeIdent:
    """safe_ident: backtick-quoting for SQL++ identifiers."""

    def test_wraps_plain_identifier_in_backticks(self) -> None:
        assert safe_ident("users") == "`users`"

    def test_doubles_embedded_backticks(self) -> None:
        assert safe_ident("x`; DELETE FROM `users") == "`x``; DELETE FROM ``users`"


class TestRunClusterQuery:
    """run_cluster_query error propagation."""

    def test_failure_propagates(self) -> None:
        """Cluster-level query errors should not be hidden by the helper."""
        ctx, cluster, _ = _make_ctx(read_only_mode=True)
        cluster.query.side_effect = Exception("network error")

        with pytest.raises(Exception, match="network error"):
            run_cluster_query(ctx, "SELECT 1")


class TestRunQueryToolWithEmptyMessage:
    """Empty-result envelope used by every performance analysis tool."""

    def test_results_returned_when_present(self) -> None:
        """When the cluster returns rows, the helper returns them verbatim."""
        ctx, cluster, _ = _make_ctx(read_only_mode=True)
        cluster.query.return_value = iter([{"statement": "SELECT 1"}])

        result = _run_query_tool_with_empty_message(
            ctx, "SELECT * FROM x", limit=10, empty_message="nope"
        )

        assert result == [{"statement": "SELECT 1"}]

    def test_extra_payload_merged_on_empty(self) -> None:
        """When no rows, the empty envelope merges any extra_payload fields."""
        ctx, cluster, _ = _make_ctx(read_only_mode=True)
        cluster.query.return_value = iter([])

        result = _run_query_tool_with_empty_message(
            ctx,
            "SELECT * FROM x",
            limit=10,
            empty_message="No data",
            extra_payload={"hint": "try later"},
        )

        assert result == [{"message": "No data", "results": [], "hint": "try later"}]

    def test_empty_envelope_without_extra_payload(self) -> None:
        """Empty results without extras should yield just message + results."""
        ctx, cluster, _ = _make_ctx(read_only_mode=True)
        cluster.query.return_value = iter([])

        result = _run_query_tool_with_empty_message(
            ctx, "SELECT * FROM x", limit=10, empty_message="No data"
        )
        assert result == [{"message": "No data", "results": []}]


class TestGetQueriesNotSelective:
    """DA-2239: scans logged under primaryScan (primary/sequential) must count."""

    def test_query_counts_index_and_primary_scans(self, monkeypatch) -> None:
        """The SQL++ sums indexScan and primaryScan so WHERE-clause queries are not dropped."""
        captured: dict = {}

        def fake_run(ctx, query, **kwargs):
            captured["query"] = query
            return []

        monkeypatch.setattr(
            "cb_mcp.tools.operational.query._run_query_tool_with_empty_message",
            fake_run,
        )
        get_queries_not_selective(MagicMock(), limit=5)

        # Only the WHERE clause decides which queries are listed, so assert on it
        # alone: primaryScan also appears in the SELECT, which would mask a
        # WHERE that still filters on indexScan only.
        where = " ".join(
            captured["query"].split("WHERE")[1].split("GROUP BY")[0].split()
        )
        assert "phaseCounts.`indexScan`" in where
        assert "phaseCounts.`primaryScan`" in where
        assert "> resultCount" in where
        # Sub-keys (.GSI/.Seq) repeat the top-level count and must not be added.
        assert ".GSI" not in captured["query"]
        assert ".Seq" not in captured["query"]


# Collection-expression query forms — ANY / SOME / EVERY / WITHIN / EXISTS used
# as bare paths or expressions rather than subqueries. These are all valid
# read-only SQL++ SELECTs, so each one must reach the cluster in read-only mode.
COLLECTION_EXPR_QUERIES = [
    pytest.param(
        "SELECT h.name, h.city, h.country "
        "FROM `travel-sample`.`inventory`.`hotel` h "
        "WHERE ANY v WITHIN h.reviews SATISFIES v = 5 END LIMIT 10;",
        id="any-within-satisfies",
    ),
    pytest.param(
        "SELECT h.name FROM hotel AS h "
        "WHERE EVERY v IN h.reviews SATISFIES v.rating >= 3 END LIMIT 10;",
        id="every-in-satisfies",
    ),
    pytest.param(
        "SELECT any v in [1,2,3] satisfies v > 1 end as result",
        id="any-in-projection",
    ),
    pytest.param(
        "SELECT some v in [1,2,3] satisfies v > 1 end as result",
        id="some-in-projection",
    ),
    pytest.param(
        'SELECT * FROM hotel AS t WHERE "Walton Wolf" WITHIN t;',
        id="within-postfix",
    ),
    pytest.param(
        "SELECT DISTINCT h.city FROM hotel AS h WHERE EXISTS h.reviews;",
        id="exists-bare-path",
    ),
]


class TestCollectionExpressionReadOnly:
    """These SELECTs must reach the cluster untouched in read-only mode.

    There is no client-side parse, so a statement form can no longer be blocked
    for being outside a partial grammar: the server alone decides.
    """

    @pytest.mark.parametrize("query", COLLECTION_EXPR_QUERIES)
    def test_reaches_the_cluster_in_read_only_mode(self, query: str) -> None:
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.return_value = iter([{"ok": 1}])

        result = run_sql_plus_plus_query(ctx, "b", "s", query)

        assert result == [{"ok": 1}]
        scope.query.assert_called_once()
        assert scope.query.call_args.args[0] == query


class TestGetSchemaForCollectionNumSampleValues:
    """num_sample_values: WITH-clause construction and input validation.

    The parameter is annotated `int | None`, but annotations are not enforced
    at runtime and arguments arrive as decoded JSON over MCP — so a client can
    genuinely deliver a float, a bool, or a string here.
    """

    def test_omitted_by_default(self) -> None:
        """Unset must leave the query untouched so the server applies its own
        default of 5 — existing callers see no behavior change."""
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.return_value = iter([])

        get_schema_for_collection(ctx, "b", "s", "users")

        assert scope.query.call_args[0][0] == "INFER `users`"

    def test_explicit_value_builds_with_clause(self) -> None:
        """A positive value must be rendered as a JSON object literal."""
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.return_value = iter([])

        get_schema_for_collection(ctx, "b", "s", "users", num_sample_values=10)

        query = scope.query.call_args[0][0]
        assert query == 'INFER `users` WITH {"num_sample_values": 10}'

    def test_zero_is_allowed(self) -> None:
        """0 is a meaningful value to INFER — it drops the `samples` key from
        every field while keeping structure and type info — so it must not be
        treated as 'unset'."""
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.return_value = iter([])

        get_schema_for_collection(ctx, "b", "s", "users", num_sample_values=0)

        query = scope.query.call_args[0][0]
        assert query == 'INFER `users` WITH {"num_sample_values": 0}'

    @pytest.mark.parametrize(
        "bad_value",
        [
            pytest.param(-3, id="negative"),
            # INFER silently truncates a fraction (2.7 -> 2), returning a
            # different count than asked for with no warning.
            pytest.param(2.7, id="fractional"),
            # bool subclasses int, so isinstance(True, int) is True and
            # True < 0 is False — without an explicit bool guard this would
            # pass both checks and interpolate as Python-cased "True",
            # which is not valid JSON.
            pytest.param(True, id="bool"),
            # A string must raise ValueError, not crash with a TypeError
            # from the `< 0` comparison.
            pytest.param("5", id="string"),
        ],
    )
    def test_invalid_values_rejected_before_query(self, bad_value) -> None:
        """Invalid values must raise before the cluster is touched, with a
        message naming the offending parameter — the upstream SQL++ parse
        error never mentions num_sample_values."""
        ctx, _, scope = _make_ctx(read_only_mode=True)

        with pytest.raises(ValueError, match="num_sample_values"):
            get_schema_for_collection(
                ctx, "b", "s", "users", num_sample_values=bad_value
            )

        scope.query.assert_not_called()


class TestQueryParameterForwarding:
    """Named values must reach the SDK unchanged, and only when the caller
    supplied them: the SDK does not accept a ``None`` binding.
    """

    def test_no_parameters_are_forwarded_when_none_given(self) -> None:
        ctx, _, scope = _make_ctx(read_only_mode=True)

        run_sql_plus_plus_query(ctx, "b", "s", "SELECT 1")

        _, kwargs = scope.query.call_args
        assert "named_parameters" not in kwargs

    def test_named_parameters_are_forwarded(self) -> None:
        ctx, _, scope = _make_ctx(read_only_mode=True)

        run_sql_plus_plus_query(
            ctx,
            "b",
            "s",
            "SELECT * FROM t WHERE country = $country",
            named_parameters={"country": "France"},
        )

        _, kwargs = scope.query.call_args
        assert kwargs["named_parameters"] == {"country": "France"}

    def test_explain_with_a_positional_placeholder_skips_the_parse(self) -> None:
        """EXPLAIN bypasses the write check, so a statement the SQL++ parser
        cannot parse still reaches the cluster in read-only mode."""
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.return_value = iter([{"plan": {"#operator": "Sequence"}}])

        explain_sql_plus_plus_query(ctx, "b", "s", "SELECT * FROM t WHERE country = ?")

        args, kwargs = scope.query.call_args
        assert args[0] == "EXPLAIN SELECT * FROM t WHERE country = ?"
        assert "positional_parameters" not in kwargs

    def test_empty_mappings_are_still_forwarded(self) -> None:
        """An explicit empty binding is a caller decision, not an absence."""
        ctx, _, scope = _make_ctx(read_only_mode=True)

        run_sql_plus_plus_query(ctx, "b", "s", "SELECT 1", named_parameters={})

        _, kwargs = scope.query.call_args
        assert kwargs["named_parameters"] == {}


PRIMARY_SCAN_ROW = {
    "plan": {
        "#operator": "Sequence",
        "~children": [
            {
                "#operator": "PrimaryScan3",
                "index": "def_primary",
                "keyspace": "hotel",
            },
            {"#operator": "Fetch", "keyspace": "hotel"},
        ],
    }
}


STATEMENT_AGGREGATING_TOOLS = [
    get_longest_running_queries,
    get_most_frequent_queries,
    get_queries_with_largest_response_sizes,
    get_queries_with_large_result_count,
    get_queries_not_selective,
]


def _capture_tool_query(tool, monkeypatch) -> str:
    """Run a completed_requests tool and return the SQL++ it would execute."""
    captured: dict = {}

    def fake_run(ctx, query, **kwargs):
        captured["query"] = query
        return []

    monkeypatch.setattr(
        "cb_mcp.tools.operational.query._run_query_tool_with_empty_message",
        fake_run,
    )
    tool(MagicMock(), limit=5)
    return captured["query"]


class TestExplainSqlPlusPlusQueryParameters:
    """EXPLAIN must plan with the caller's values.

    Without them the optimizer has no selectivity to estimate from and can
    report a primary scan for a query that uses a secondary index at runtime.
    """

    def test_named_parameters_reach_the_sdk(self) -> None:
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.return_value = iter([PRIMARY_SCAN_ROW])

        explain_sql_plus_plus_query(
            ctx,
            "b",
            "s",
            "SELECT * FROM hotel WHERE country = $country",
            named_parameters={"country": "France"},
        )

        args, kwargs = scope.query.call_args
        assert args[0] == "EXPLAIN SELECT * FROM hotel WHERE country = $country"
        assert kwargs["named_parameters"] == {"country": "France"}

    def test_values_are_passed_through_untouched(self) -> None:
        """The tool binds what it is given; it does not rewrite keys or values."""
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.return_value = iter([PRIMARY_SCAN_ROW])
        supplied = {"$country": "France", "limit": 10, "flag": None}

        explain_sql_plus_plus_query(
            ctx,
            "b",
            "s",
            "SELECT * FROM hotel WHERE country = $country",
            named_parameters=supplied,
        )

        _, kwargs = scope.query.call_args
        assert kwargs["named_parameters"] == supplied

    def test_no_parameters_are_forwarded_when_none_given(self) -> None:
        """The pre-existing contract for an unparameterized call is unchanged."""
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.return_value = iter([PRIMARY_SCAN_ROW])

        result = explain_sql_plus_plus_query(ctx, "b", "s", "SELECT * FROM hotel")

        _, kwargs = scope.query.call_args
        assert "named_parameters" not in kwargs
        assert set(result) == {
            "query",
            "explain_statement",
            "query_context",
            "plan",
            "plan_evaluation",
        }

    def test_explain_prefixed_query_still_binds(self) -> None:
        ctx, _, scope = _make_ctx(read_only_mode=True)
        scope.query.return_value = iter([PRIMARY_SCAN_ROW])

        result = explain_sql_plus_plus_query(
            ctx,
            "b",
            "s",
            "EXPLAIN SELECT * FROM hotel WHERE country = $country",
            named_parameters={"country": "France"},
        )

        _, kwargs = scope.query.call_args
        assert kwargs["named_parameters"] == {"country": "France"}
        assert result["explain_statement"] == (
            "EXPLAIN SELECT * FROM hotel WHERE country = $country"
        )

    def test_parameters_are_exposed_as_an_mcp_tool_schema(self) -> None:
        """The new argument must be callable over MCP, not just in Python."""
        mcp = FastMCP("test")
        mcp.tool(explain_sql_plus_plus_query)
        tool = asyncio.run(mcp.get_tool("explain_sql_plus_plus_query"))

        assert "named_parameters" in tool.parameters["properties"]
        assert set(tool.parameters.get("required", [])) == {
            "bucket_name",
            "scope_name",
            "query",
        }


class TestNamedArgsSampling:
    """The statement-aggregating tools group by statement, which drops the
    per-execution parameter values. Each projects the args of one real
    execution so a parameterized statement can be re-explained with real
    values.
    """

    @pytest.mark.parametrize(
        "tool", STATEMENT_AGGREGATING_TOOLS, ids=lambda t: t.__name__
    )
    def test_named_args_are_projected(self, tool, monkeypatch) -> None:
        query = _capture_tool_query(tool, monkeypatch)

        projection = " ".join(query.split("FROM system:completed_requests")[0].split())
        assert "MAX([" in projection
        assert "namedArgs])[1] AS namedArgs" in projection

    @pytest.mark.parametrize(
        "tool", STATEMENT_AGGREGATING_TOOLS, ids=lambda t: t.__name__
    )
    def test_positional_args_are_projected(self, tool, monkeypatch) -> None:
        """Reported for the same reason as namedArgs: the agent cannot bind
        them through these tools, but it can read them and rewrite the
        statement, and without them a positional statement looks unparameterized.
        """
        projection = " ".join(
            _capture_tool_query(tool, monkeypatch)
            .split("FROM system:completed_requests")[0]
            .split()
        )
        assert "positionalArgs])[1] AS positionalArgs" in projection

    @pytest.mark.parametrize(
        "tool", STATEMENT_AGGREGATING_TOOLS, ids=lambda t: t.__name__
    )
    def test_args_are_ranked_by_the_same_key_as_the_tool(
        self, tool, monkeypatch
    ) -> None:
        """Both samples come from the execution the tool itself ranks on, so
        they describe the row the agent is looking at."""
        projection = " ".join(
            _capture_tool_query(tool, monkeypatch)
            .split("FROM system:completed_requests")[0]
            .split()
        )
        named = projection.split("MAX([")[1].split(", namedArgs])")[0]
        positional = projection.split("namedArgs])[1] AS namedArgs,")[1]
        assert named in " ".join(positional.split())

    @pytest.mark.parametrize(
        "tool", STATEMENT_AGGREGATING_TOOLS, ids=lambda t: t.__name__
    )
    def test_grouping_and_limit_are_unchanged(self, tool, monkeypatch) -> None:
        """The sample is an extra projection, not a change to what is ranked."""
        query = _capture_tool_query(tool, monkeypatch)

        assert "GROUP BY statement" in query
        assert "LIMIT $limit" in query
