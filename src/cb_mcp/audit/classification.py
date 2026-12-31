"""Tool classification — the catalogue's extension point.

The audit ID space is frozen, so adding a tool requires only a new entry in
:data:`TOOL_CLASSIFICATION`. No new event ID, no registry allocation, no
SIEM-rule change.

``operation_class`` is authoritative at the MCP layer: a tool is classified by
what it is allowed to do. That single classification drives both the event ID
(read versus write range within the package block) and ``required_scope``,
keeping the two consistent by construction.

In an unsplit category (:data:`~cb_mcp.audit.catalog.UNSPLIT_CATEGORIES`) it
drives neither: the id comes from the category alone and the tool-call record
carries no ``required_scope``. The class is still the scope the *tool* needs --
what read-only mode gates on and what a scope-denial record reports -- so it
continues to mirror ``TOOL_SET``. It is not, and never was, a claim about what
a particular statement did.

A tool with no entry **fails closed** — recorded against a write ID, which is
never filterable — so a newly added tool can never be silently under-audited.
Such a record also carries ``unclassified: true`` so a reviewer is never misled
about the category, and :func:`unclassified_tool_names` lets startup report the
gap rather than leaving it to be discovered from an audit file months later.

Every registered tool is classified here, whether or not the PRD's
example-tool tables happen to name it. The PRD fixes the *id space* — the
categories and their read/write ids — and names a few tools per category by way
of illustration; it was never meant to be the tool inventory, and a tool list in
a document would be stale the week after it was written. The authority for an
individual tool is the repository itself: the ``read``/``write`` split in
:mod:`cb_mcp.tools` and the ``readOnlyHint`` annotations, which are also what
decide ``required_scope``. Classifying from those is what keeps the audit id and
the scope check from ever disagreeing.
"""

from __future__ import annotations

from collections.abc import Iterable

from .catalog import ToolCallEvent, tool_call_event

#: ``service package -> {tool_name -> (category, operation_class)}``.
#:
#: Keyed by service package, not by bare tool name. The repository ships two
#: servers and they genuinely collide on five names — ``create_index``,
#: ``list_indexes``, ``get_collections_in_scope``, ``get_schema_for_collection``
#: and ``get_server_configuration_status``. A flat table cannot represent both,
#: and booking one server's tool against another's block would put records in a
#: block whose ids mean something else.
#:
#: Both shipped servers have a table. Adding a further package means a table
#: here and a block in :data:`~cb_mcp.audit.catalog.SERVICE_PACKAGE_BLOCKS`,
#: and renumbers nothing. Every package must allocate the fail-closed
#: category -- see :data:`~cb_mcp.audit.catalog.FAILSAFE_SLOT_REQUIRED`.
#:
#: Within a package, ordered by category to match the catalogue layout rather
#: than alphabetically, so a reviewer can check a whole block in one pass.
TOOL_CLASSIFICATION: dict[str, dict[str, tuple[str, str]]] = {
    "operational": {
        # -- config (MCP server status and configuration) -------------------
        # The server's own status and configuration, not the cluster's. It
        # reports what this process was started with — transport, read-only
        # mode, the withheld and disabled tool sets — so an operator auditing
        # "who inspected the server" must not have it mixed in with cluster
        # health checks.
        "get_server_configuration_status": ("config", "read"),
        # Reads bundled reference data shipped with the server and touches no
        # cluster at all, so it belongs with the server's own surface rather
        # than with Cluster Setup & Health.
        "discover_tool_input_values": ("config", "read"),
        # -- cluster (Cluster Setup & Health) ------------------------------
        "test_cluster_connection": ("cluster", "read"),
        "get_cluster_health_and_services": ("cluster", "read"),
        "get_client_connectivity_report": ("cluster", "read"),
        "get_cluster_metrics": ("cluster", "read"),
        # Both read the cluster's own REST endpoints (/pools/default/tasks and
        # the node topology) and need only ro_admin, so they are cluster reads
        # like their neighbours above.
        "get_cluster_tasks": ("cluster", "read"),
        "get_cluster_health_snapshot": ("cluster", "read"),
        # The cluster's own event log via GET /events — a server-level read,
        # like its neighbours above.
        "get_cluster_system_events": ("cluster", "read"),
        # Query-engine vitals (/admin/vitals) and GSI indexer stats. Both
        # describe how a *service* in the cluster is holding up rather than
        # what a caller queried or which indexes exist, which is what this
        # category covers.
        "get_cluster_query_vitals": ("cluster", "read"),
        "get_index_stats": ("cluster", "read"),
        "get_bucket_config": ("cluster", "read"),
        # -- schema / discovery --------------------------------------------
        "get_buckets_in_cluster": ("schema", "read"),
        "get_scopes_in_bucket": ("schema", "read"),
        "get_collections_in_scope": ("schema", "read"),
        "get_scopes_and_collections_in_bucket": ("schema", "read"),
        "get_schema_for_collection": ("schema", "read"),
        "create_scope": ("schema", "write"),
        "create_collection": ("schema", "write"),
        "delete_scope": ("schema", "write"),
        "delete_collection": ("schema", "write"),
        # -- kv (document) --------------------------------------------------
        "get_document_by_id": ("kv", "read"),
        "lookup_subdocument": ("kv", "read"),
        # Answers a boolean from the key alone and transfers no document body,
        # so it is a kv read like its neighbours above.
        "document_exists_by_id": ("kv", "read"),
        "upsert_document_by_id": ("kv", "write"),
        "insert_document_by_id": ("kv", "write"),
        "replace_document_by_id": ("kv", "write"),
        "delete_document_by_id": ("kv", "write"),
        "mutate_subdocument": ("kv", "write"),
        # Both change a document's expiry, which schedules the server to
        # remove it, so both are writes. get_and_touch reads as well, and the
        # stricter of the two classes is the one that has to win: a record
        # filed as a read would be filterable, and a call that can cause a
        # deletion must never be.
        "touch_document_by_id": ("kv", "write"),
        "get_and_touch_document_by_id": ("kv", "write"),
        # -- query (SQL++) ---------------------------------------------------
        # `query` is an unsplit category: one event per call, whatever the
        # statement does. The class below no longer reaches the id, the
        # filterable flag or the tool-call record's required_scope, which is
        # omitted -- see catalog.UNSPLIT_CATEGORIES. It is still the scope the
        # *tool* needs, which is what a scope-denial record reports and what
        # read-only mode gates on, so it stays in step with TOOL_SET rather
        # than describing the statement.
        "run_sql_plus_plus_query": ("query", "read"),
        "explain_sql_plus_plus_query": ("query", "read"),
        # Embeds the query text, then runs a SELECT with APPROX_VECTOR_DISTANCE
        # against a GSI vector index: a Query-service read like its neighbours.
        "run_vector_query": ("query", "read"),
        # -- index -----------------------------------------------------------
        "list_indexes": ("index", "read"),
        "get_index_advisor_recommendations": ("index", "read"),
        "create_index": ("index", "write"),
        # The replacement for the deprecated create_index, creating scalar
        # *and* vector GSI indexes through SQL++. It takes the same id as the
        # tool it supersedes: both create a GSI index, and an id that moved
        # would silently break every SIEM rule watching for index creation.
        # Vector index creation is an index write, not a category of its own.
        "create_query_index": ("index", "write"),
        "build_index": ("index", "write"),
        "drop_index": ("index", "write"),
        # -- performance -----------------------------------------------------
        "get_longest_running_queries": ("performance", "read"),
        "get_most_frequent_queries": ("performance", "read"),
        "get_queries_with_largest_response_sizes": ("performance", "read"),
        "get_queries_with_large_result_count": ("performance", "read"),
        "get_queries_using_primary_index": ("performance", "read"),
        "get_queries_not_using_covering_index": ("performance", "read"),
        "get_queries_not_selective": ("performance", "read"),
        # The N1QL Admin REST API's active-request surface. Booked as
        # performance rather than query: `query read` means "a caller ran a
        # statement", and a reviewer reconstructing what was executed must not
        # find listings of other callers' in-flight requests mixed into it.
        # The vitals half of that API is a cluster read instead: it describes
        # service health rather than the query workload.
        "get_active_queries": ("performance", "read"),
        # The first performance *write*, taking the id (61525) the catalogue
        # reserved when the category was allocated — a map entry, no new id and
        # no SIEM-rule change. It is also the only tool in the server that
        # terminates another caller's work, so it must be non-filterable, which
        # the write class makes it by construction.
        "delete_active_query": ("performance", "write"),
        # -- search (FTS) ------------------------------------------------------
        # Its own category rather than folded into index: run_search is a
        # query, so a reviewer filtering on `index read` should not get search
        # traffic mixed in. `search` is unsplit, so index management and search
        # queries share its single id (61510) and are told apart by tool_name.
        # The classes below therefore differ inside one category without
        # affecting the id: they are the scopes the tools need, and
        # upsert/drop genuinely need write while the rest do not.
        "list_search_indexes": ("search", "read"),
        "get_search_index_definition": ("search", "read"),
        "run_search": ("search", "read"),
        # Goes through the Search service, so it books against search rather
        # than query even though run_vector_query is the GSI counterpart.
        "run_vector_search": ("search", "read"),
        "upsert_search_index": ("search", "write"),
        "drop_search_index": ("search", "write"),
    },
    # -- Operational Insights (analytics) ------------------------------------
    #
    # Its own block (0x10000) on the *same* category axis, so a slot means the
    # same thing in both and an id decodes to package-by-block and
    # category-by-offset. The roadmap's own grouping maps onto that axis
    # rather than replacing it:
    #
    #   Data Model & Schema Discovery, Metadata Introspection -> schema
    #   Query and Index, Async Request API, Query Execution   -> query / index
    #   Scope & Collection Management                         -> schema write
    #   Query Monitoring                                      -> performance
    #
    # Only the tools this server actually registers are listed. The roadmap
    # sheet also names 1.2 tools that do not exist yet, and spells the shipped
    # ones `operational_insights_*` where the server registers them `oi_*`;
    # classifying a name that is never registered would be dead weight that
    # the parity test cannot check.
    "operational_insights": {
        # -- config (MCP server status and configuration) -------------------
        # Same tool name as the operational server's, which is exactly why
        # this table is keyed by package: the two must resolve to different
        # ids (61495 and 65591), and a flat name map could not express that.
        "get_server_configuration_status": ("config", "read"),
        # -- schema / discovery ---------------------------------------------
        # Analytics names its containers database/scope/collection; they are
        # the same discovery surface as the operational server's bucket/scope/
        # collection reads, so they take the same slot.
        "operational_insights_get_databases_in_cluster": ("schema", "read"),
        "operational_insights_get_scopes_in_database": ("schema", "read"),
        "operational_insights_get_collections_in_scope": ("schema", "read"),
        "operational_insights_get_schema_for_collection": ("schema", "read"),
        # -- query (SQL++ over Analytics) -----------------------------------
        # `query` is an unsplit category: one event per call, whatever the
        # statement does. As on the operational server, the class below is the
        # scope the tool needs rather than a claim about the statement. These
        # are read because Analytics enforces QueryOptions(read_only=True)
        # which puts them in OI's READ_ONLY_TOOLS.
        "operational_insights_run_query_sync": ("query", "read"),
        "operational_insights_run_query_async": ("query", "read"),
        "operational_insights_explain_query": ("query", "read"),
        # The async request lifecycle. Retrieving, discarding and cancelling
        # all act on a handle for a query this caller submitted, so they stay
        # with the query that produced it rather than forming a category of
        # their own — "Async Request API" is a shape of the API, not a
        # different resource.
        "operational_insights_get_async_query_results": ("query", "read"),
        "operational_insights_discard_async_query_results": ("query", "read"),
        "operational_insights_cancel_async_query": ("query", "read"),
        # -- index -----------------------------------------------------------
        "operational_insights_list_indexes": ("index", "read"),
        "operational_insights_create_index": ("index", "write"),
    },
    # Agent Memory. Its own table rather than a shared one for the same reason
    # as above: these names resolve to this block's ids, not another server's.
    "agent_memory": {
        "get_server_configuration_status": ("config", "read"),
        # A health check of the backend service, like the operational
        # server's test_cluster_connection.
        "get_agent_memory_server_health": ("cluster", "read"),
        "search_memory": ("memory", "read"),
        "add_memory": ("memory", "write"),
    },
}

#: Fail-closed operation class for a tool with no entry. Write IDs are never
#: filterable, so an unknown tool is always recorded.
FAILSAFE_OPERATION_CLASS = "write"

#: Category used for the ID of an otherwise unknown tool. The record also
#: carries ``unclassified: true`` so this placeholder is never mistaken for a
#: real categorisation.
FAILSAFE_CATEGORY = "cluster"


def classification_for(
    package: str,
) -> dict[str, tuple[str, str]]:
    """Return ``package``'s classification table, or an empty one if unaudited."""
    return TOOL_CLASSIFICATION.get(package, {})


def is_classified(tool_name: str, package: str) -> bool:
    """True when ``tool_name`` has an explicit entry in ``package``'s table."""
    return tool_name in classification_for(package)


def classify_tool(
    tool_name: str,
    *,
    package: str,
    operation_class_override: str | None = None,
) -> tuple[str, str]:
    """Return ``(category, operation_class)`` for ``tool_name``.

    Args:
        tool_name: The MCP tool name as registered.
        operation_class_override: Replaces the table's operation class when
            given. No production caller passes it any more; it is kept so
            existing callers (including the fail-closed path, which asks for a
            write) keep working. For an unsplit category such as ``query`` or
            ``search`` it is tolerated and has no effect on the event: one id
            serves every call whatever class is passed.

    Unknown tools fail closed to a write class.
    """
    category, operation_class = classification_for(package).get(
        tool_name, (FAILSAFE_CATEGORY, FAILSAFE_OPERATION_CLASS)
    )
    if operation_class_override is not None:
        operation_class = operation_class_override
    return category, operation_class


def resolve_tool_call_event(
    tool_name: str,
    *,
    package: str,
    operation_class_override: str | None = None,
) -> ToolCallEvent:
    """Resolve the catalogue entry for a tool invocation in ``package``."""
    category, operation_class = classify_tool(
        tool_name,
        package=package,
        operation_class_override=operation_class_override,
    )
    return tool_call_event(category, operation_class, package)


def required_scope_for(operation_class: str) -> str:
    """Map an operation class onto the scope label recorded in the audit line.

    Deliberately the short form (``read`` / ``write``) rather than the full
    ``couchbase-mcp:write`` scope string, matching the PRD's sample records.
    """
    return "write" if operation_class == "write" else "read"


def unclassified_tool_names(tool_names: Iterable[str], package: str) -> list[str]:
    """Return the subset of ``tool_names`` with no entry in ``package``'s table."""
    table = classification_for(package)
    return sorted(name for name in tool_names if name not in table)


__all__ = [
    "FAILSAFE_CATEGORY",
    "classification_for",
    "FAILSAFE_OPERATION_CLASS",
    "TOOL_CLASSIFICATION",
    "classify_tool",
    "is_classified",
    "required_scope_for",
    "resolve_tool_call_event",
    "unclassified_tool_names",
]
