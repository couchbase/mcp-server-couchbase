"""
Couchbase MCP Tools

This module contains all the MCP tools for Couchbase operations.

Tool Categories:
- READ_ONLY_TOOLS: Tools that only read data (always available)
- WRITE_TOOLS: Tools that modify data (disabled when READ_ONLY_MODE=True)
"""

from collections.abc import Callable

from mcp.types import ToolAnnotations

from ...core.spec import Deployment, ToolSet
from ...utils.constants import SCOPE_READ, SCOPE_WRITE
from ...utils.operational.kv_utils import kv_error_message

# Shared with every other server, and registered by them too — the same
# function object, not a per-server reimplementation. See cb_mcp/tools/status.py.
from ..status import get_server_configuration_status

# Scope/collection management tools
from .collection_management import (
    create_collection,
    create_scope,
    delete_collection,
    delete_scope,
)

# FTS tools
from .fts import (
    drop_search_index,
    get_search_index_definition,
    list_search_indexes,
    run_search,
    upsert_search_index,
)

# Index tools
from .index import (
    build_index,
    create_index,
    drop_index,
    get_index_advisor_recommendations,
    get_index_stats,
    list_indexes,
)

# Key-Value tools
from .kv import (
    delete_document_by_id,
    document_exists_by_id,
    get_and_touch_document_by_id,
    get_document_by_id,
    insert_document_by_id,
    lookup_subdocument,
    mutate_subdocument,
    replace_document_by_id,
    touch_document_by_id,
    upsert_document_by_id,
)

# Query tools
from .query import (
    explain_sql_plus_plus_query,
    get_longest_running_queries,
    get_most_frequent_queries,
    get_queries_not_selective,
    get_queries_not_using_covering_index,
    get_queries_using_primary_index,
    get_queries_with_large_result_count,
    get_queries_with_largest_response_sizes,
    get_schema_for_collection,
    run_sql_plus_plus_query,
)

# Query service admin (N1QL Admin REST API) tools
from .query_admin import (
    delete_active_query,
    get_active_queries,
    get_cluster_query_vitals,
)

# Reference data tools
from .reference import (
    discover_tool_input_values,
)

# Server tools
from .server import (
    get_bucket_config,
    get_buckets_in_cluster,
    get_client_connectivity_report,
    get_cluster_health_and_services,
    get_cluster_health_snapshot,
    get_cluster_metrics,
    get_cluster_system_events,
    get_cluster_tasks,
    get_collections_in_scope,
    get_scopes_and_collections_in_bucket,
    get_scopes_in_bucket,
    test_cluster_connection,
)

# Vector index creation tools
from .vector_index import (
    create_query_index,
)

# Vector search tools
from .vector_search import (
    run_vector_query,
    run_vector_search,
)

# The operational server's tool inventory, and the single source of truth for
# it. The module-level lists below are derived from this; prefer TOOL_SET in
# new code, and see cb_mcp.core.spec for why the inventory is declared as data.
TOOL_SET = ToolSet(
    # Read-only tools - always available regardless of mode settings
    read_only=(
        # Server/Cluster management tools
        get_buckets_in_cluster,
        get_bucket_config,
        get_server_configuration_status,
        test_cluster_connection,
        get_scopes_and_collections_in_bucket,
        get_collections_in_scope,
        get_scopes_in_bucket,
        get_cluster_health_and_services,
        get_client_connectivity_report,
        get_cluster_metrics,
        get_cluster_tasks,
        get_cluster_health_snapshot,
        get_cluster_system_events,
        get_cluster_query_vitals,
        get_active_queries,
        # KV read tools
        get_document_by_id,
        document_exists_by_id,
        lookup_subdocument,
        # Query tools (read operations)
        get_schema_for_collection,
        run_sql_plus_plus_query,  # Write protection handled at runtime via read_only_mode
        explain_sql_plus_plus_query,
        # Index tools
        get_index_advisor_recommendations,
        list_indexes,
        get_index_stats,
        # FTS tools
        list_search_indexes,
        get_search_index_definition,
        run_search,
        # Vector search tools
        run_vector_query,
        run_vector_search,
        # Query performance analysis tools
        get_queries_not_selective,
        get_queries_not_using_covering_index,
        get_queries_using_primary_index,
        get_queries_with_large_result_count,
        get_queries_with_largest_response_sizes,
        get_longest_running_queries,
        get_most_frequent_queries,
        # Reference data tools
        discover_tool_input_values,
    ),
    # Write tools - disabled when READ_ONLY_MODE is True
    write=(
        # KV write tools
        upsert_document_by_id,
        insert_document_by_id,
        replace_document_by_id,
        delete_document_by_id,
        mutate_subdocument,
        touch_document_by_id,
        get_and_touch_document_by_id,
        # Scope/collection management write tools
        create_scope,
        create_collection,
        delete_scope,
        delete_collection,
        # Index write tools
        create_index,
        create_query_index,
        build_index,
        drop_index,
        # Query service admin write tools
        delete_active_query,
        # FTS write tools
        upsert_search_index,
        drop_search_index,
    ),
    # Category names accepted by --disabled-tools / --confirmation-required-tools.
    # Every tool belongs to exactly one category (enforced by a unit test).
    categories={
        "cluster-setup-and-health": (
            get_server_configuration_status,
            test_cluster_connection,
            get_cluster_health_and_services,
            get_client_connectivity_report,
            get_cluster_health_snapshot,
            get_cluster_metrics,
            get_cluster_tasks,
            get_bucket_config,
            get_cluster_system_events,
            discover_tool_input_values,
            get_cluster_query_vitals,
            get_index_stats,
        ),
        "data-model-and-schema": (
            get_buckets_in_cluster,
            get_scopes_in_bucket,
            get_collections_in_scope,
            get_scopes_and_collections_in_bucket,
            get_schema_for_collection,
            create_scope,
            create_collection,
            delete_scope,
            delete_collection,
        ),
        "document-kv": (
            get_document_by_id,
            lookup_subdocument,
            document_exists_by_id,
            upsert_document_by_id,
            insert_document_by_id,
            replace_document_by_id,
            delete_document_by_id,
            mutate_subdocument,
            touch_document_by_id,
            get_and_touch_document_by_id,
        ),
        "query-and-index": (
            run_sql_plus_plus_query,
            explain_sql_plus_plus_query,
            get_index_advisor_recommendations,
            list_indexes,
            run_vector_query,
            create_query_index,
            create_index,
            build_index,
            drop_index,
            get_active_queries,
            delete_active_query,
        ),
        "search": (
            list_search_indexes,
            get_search_index_definition,
            run_search,
            run_vector_search,
            upsert_search_index,
            drop_search_index,
        ),
        "query-performance": (
            get_longest_running_queries,
            get_most_frequent_queries,
            get_queries_with_largest_response_sizes,
            get_queries_with_large_result_count,
            get_queries_using_primary_index,
            get_queries_not_using_covering_index,
            get_queries_not_selective,
        ),
    },
)

# Derived views, kept for backward compatibility with existing importers.
READ_ONLY_TOOLS = list(TOOL_SET.read_only)
WRITE_TOOLS = list(TOOL_SET.write)
ALL_TOOLS = TOOL_SET.all_tools


# Named tool sets: job-shaped groupings, not module boundaries. An agent doing
# one job is handed one or two of these rather than the whole catalogue.
#
# Declared from the function objects rather than from string literals so a
# rename is an ImportError here, not a set that silently loses a tool. The
# cross-server invariant test also checks every name against the spec.
#
# Sets may overlap: a tool belongs wherever a job would reach for it.
def _names(*tools: Callable) -> frozenset[str]:
    return frozenset(fn.__name__ for fn in tools)


TOOL_SETS: dict[str, frozenset[str]] = {
    "kv": _names(
        get_document_by_id,
        lookup_subdocument,
        upsert_document_by_id,
        insert_document_by_id,
        replace_document_by_id,
        delete_document_by_id,
        mutate_subdocument,
        document_exists_by_id,
        touch_document_by_id,
        get_and_touch_document_by_id,
    ),
    "query": _names(
        get_schema_for_collection,
        run_sql_plus_plus_query,
        explain_sql_plus_plus_query,
    ),
    "search": _names(
        list_search_indexes,
        get_search_index_definition,
        run_search,
        upsert_search_index,
        drop_search_index,
    ),
    "vector": _names(
        run_vector_search,
        run_vector_query,
        # Also in "indexes": a vector workflow has to create its own index, and
        # an index workflow should not have a hole where vector indexes are.
        create_query_index,
    ),
    "indexes": _names(
        list_indexes,
        get_index_stats,
        get_index_advisor_recommendations,
        create_index,
        build_index,
        drop_index,
        create_query_index,
    ),
    "diagnostics": _names(
        get_server_configuration_status,
        test_cluster_connection,
        get_cluster_health_and_services,
        get_cluster_health_snapshot,
        get_cluster_metrics,
        get_cluster_system_events,
        get_cluster_tasks,
        get_client_connectivity_report,
        get_cluster_query_vitals,
        get_active_queries,
        delete_active_query,
        get_queries_not_selective,
        get_queries_not_using_covering_index,
        get_queries_using_primary_index,
        get_queries_with_large_result_count,
        get_queries_with_largest_response_sizes,
        get_longest_running_queries,
        get_most_frequent_queries,
    ),
    "provisioning": _names(
        get_buckets_in_cluster,
        get_bucket_config,
        get_scopes_in_bucket,
        get_collections_in_scope,
        get_scopes_and_collections_in_bucket,
        create_scope,
        create_collection,
        delete_scope,
        delete_collection,
    ),
    "reference": _names(discover_tool_input_values),
}

# Tool annotations for MCP clients (readOnlyHint, destructiveHint, etc.)
TOOL_ANNOTATIONS: dict[str, ToolAnnotations] = {
    # Registered only under --enable-tool-set-selection, so it is not in
    # TOOL_SET. The annotation lives here so that when it is registered it
    # carries one, and the spec invariant (every tool in TOOL_SET has an
    # annotation) is a subset check that this extra key does not disturb.
    "select_tool_sets": ToolAnnotations(readOnlyHint=True),
    # Server/Cluster management tools (read-only)
    "get_server_configuration_status": ToolAnnotations(readOnlyHint=True),
    "test_cluster_connection": ToolAnnotations(readOnlyHint=True),
    "get_buckets_in_cluster": ToolAnnotations(readOnlyHint=True),
    "get_bucket_config": ToolAnnotations(readOnlyHint=True),
    "get_scopes_and_collections_in_bucket": ToolAnnotations(readOnlyHint=True),
    "get_collections_in_scope": ToolAnnotations(readOnlyHint=True),
    "get_scopes_in_bucket": ToolAnnotations(readOnlyHint=True),
    "get_cluster_health_and_services": ToolAnnotations(readOnlyHint=True),
    "get_client_connectivity_report": ToolAnnotations(readOnlyHint=True),
    "get_cluster_metrics": ToolAnnotations(readOnlyHint=True),
    "get_cluster_tasks": ToolAnnotations(readOnlyHint=True),
    "get_cluster_health_snapshot": ToolAnnotations(readOnlyHint=True),
    "get_cluster_system_events": ToolAnnotations(readOnlyHint=True),
    "get_cluster_query_vitals": ToolAnnotations(readOnlyHint=True),
    "get_active_queries": ToolAnnotations(readOnlyHint=True),
    # KV read tools
    "get_document_by_id": ToolAnnotations(readOnlyHint=True),
    "document_exists_by_id": ToolAnnotations(readOnlyHint=True),
    "lookup_subdocument": ToolAnnotations(readOnlyHint=True),
    # Query tools
    "get_schema_for_collection": ToolAnnotations(readOnlyHint=True),
    "run_sql_plus_plus_query": ToolAnnotations(),
    "explain_sql_plus_plus_query": ToolAnnotations(readOnlyHint=True),
    # Index tools (read-only)
    "get_index_advisor_recommendations": ToolAnnotations(readOnlyHint=True),
    "list_indexes": ToolAnnotations(readOnlyHint=True),
    "get_index_stats": ToolAnnotations(readOnlyHint=True),
    # FTS tools (read-only)
    "list_search_indexes": ToolAnnotations(readOnlyHint=True),
    "get_search_index_definition": ToolAnnotations(readOnlyHint=True),
    "run_search": ToolAnnotations(readOnlyHint=True),
    # Vector search tools (read-only)
    "run_vector_query": ToolAnnotations(readOnlyHint=True),
    "run_vector_search": ToolAnnotations(readOnlyHint=True),
    # Query performance analysis tools (read-only)
    "get_longest_running_queries": ToolAnnotations(readOnlyHint=True),
    "get_most_frequent_queries": ToolAnnotations(readOnlyHint=True),
    "get_queries_with_largest_response_sizes": ToolAnnotations(readOnlyHint=True),
    "get_queries_with_large_result_count": ToolAnnotations(readOnlyHint=True),
    "get_queries_using_primary_index": ToolAnnotations(readOnlyHint=True),
    "get_queries_not_using_covering_index": ToolAnnotations(readOnlyHint=True),
    "get_queries_not_selective": ToolAnnotations(readOnlyHint=True),
    # Reference data tools (read-only, no cluster access at all)
    "discover_tool_input_values": ToolAnnotations(readOnlyHint=True),
    # KV write tools
    "upsert_document_by_id": ToolAnnotations(idempotentHint=True),
    "insert_document_by_id": ToolAnnotations(idempotentHint=True),
    "replace_document_by_id": ToolAnnotations(idempotentHint=True),
    "delete_document_by_id": ToolAnnotations(destructiveHint=True, idempotentHint=True),
    "mutate_subdocument": ToolAnnotations(destructiveHint=True),
    # A TTL schedules the server to remove the document, so these carry
    # destructiveHint even though the call itself deletes nothing. They are
    # explicitly not idempotent: a relative TTL restarts from now on every
    # call, so repeating the same arguments moves the deadline again.
    "touch_document_by_id": ToolAnnotations(destructiveHint=True, idempotentHint=False),
    "get_and_touch_document_by_id": ToolAnnotations(
        destructiveHint=True, idempotentHint=False
    ),
    # Scope/collection management write tools
    "create_scope": ToolAnnotations(),
    "create_collection": ToolAnnotations(),
    "delete_scope": ToolAnnotations(destructiveHint=True),
    "delete_collection": ToolAnnotations(destructiveHint=True),
    # Index write tools
    "create_index": ToolAnnotations(),
    "create_query_index": ToolAnnotations(),
    "build_index": ToolAnnotations(idempotentHint=True),
    "drop_index": ToolAnnotations(destructiveHint=True),
    # Query service admin write tools
    "delete_active_query": ToolAnnotations(destructiveHint=True),
    # FTS write tools
    "upsert_search_index": ToolAnnotations(idempotentHint=True),
    "drop_search_index": ToolAnnotations(destructiveHint=True),
}

# Tools that only work on one kind of deployment, reaching the gating layer
# via ``ServerSpec.deployment_requirements``. Only exceptions are listed: a
# tool absent from this mapping works on Capella and self-managed alike, which
# is every tool that speaks only to the SDK.
#
# The dividing line is not features but REST ports. Capella does not expose
# the Management or Index service REST endpoints, so a tool that calls one
# cannot work there however the cluster is configured.
#
# Withholding a tool here is an affordance, not an enforcement boundary — the
# deployment is inferred from a hostname and an embedding host may resolve no
# deployment at all. A tool listed here keeps whatever runtime check it
# already has; ``get_cluster_metrics`` still rejects a Capella connection on
# its own, and that check is what holds when detection is wrong.
#
# The bar for an entry: the tool already documents the restriction and already
# rejects the wrong deployment at call time. That keeps this mapping a
# statement of known behaviour rather than a guess about which endpoints
# Capella happens to expose.
TOOL_DEPLOYMENT_REQUIREMENTS: dict[str, Deployment] = {
    # POST /pools/default/stats/range on the Management REST port (8091/18091).
    "get_cluster_metrics": Deployment.ON_PREM,
    # GET /pools/default/tasks, same port.
    "get_cluster_tasks": Deployment.ON_PREM,
    # GET /pools/default/buckets[/<name>], same port.
    "get_bucket_config": Deployment.ON_PREM,
    # Management REST, plus the per-node endpoints it fans out to.
    "get_cluster_health_snapshot": Deployment.ON_PREM,
    # GET /events on the Management REST port.
    "get_cluster_system_events": Deployment.ON_PREM,
    # Index Service REST: /pools/default/nodeServices to find the indexers,
    # then each indexer's /api/v1/stats (9102/19102).
    "get_index_stats": Deployment.ON_PREM,
    # GET /admin/vitals and GET/DELETE /admin/active_requests on the Query
    # REST port (8093/18093).
    "get_cluster_query_vitals": Deployment.ON_PREM,
    "get_active_queries": Deployment.ON_PREM,
    "delete_active_query": Deployment.ON_PREM,
    # No REST call of its own: it serves the bundled reference data for
    # ``get_cluster_metrics``, which is itself on-prem only, so on Capella
    # there is nothing for it to look up.
    "discover_tool_input_values": Deployment.ON_PREM,
}

# Per-tool explanations appended to a scope-denial error, reaching the
# enforcement layer via ``ServerSpec.scope_hints``. Use these where the
# literal "missing X" line under-explains *why* a tool needs the scope it
# does; tools not listed here get the generic message.
#
# Kept beside the tools rather than in ``cb_mcp.utils.scope_enforcement``,
# where they used to live: that module is shared by every server, and a
# hard-coded ``run_sql_plus_plus_query`` there made it quietly specific to
# this one. The Operational Insights server already declares its hints this
# way.
TOOL_SCOPE_HINTS: dict[str, str] = {
    "run_sql_plus_plus_query": (
        f"A '{SCOPE_WRITE}'-only token cannot invoke SQL++; '{SCOPE_READ}' is required."
    ),
    "get_and_touch_document_by_id": (
        "It changes the document's expiry and returns its content, so it needs "
        f"both '{SCOPE_READ}' and '{SCOPE_WRITE}'."
    ),
}

# Write tools that also hand back document content. They stay registered,
# audited and read-only-filtered as writes, but a token must hold the read
# scope too, so a write-only token cannot use one to read a document.
DUAL_SCOPE_TOOLS: frozenset[str] = frozenset({"get_and_touch_document_by_id"})

# KV and sub-document tools report SDK errors as "ExceptionName: message".
# Their str() is only the node and client addresses and the SDK build path,
# which must not reach the client (DA-2573). Applied by the shared error
# wrapper, so it also covers errors a tool raises outside its own try, such as
# a bucket that cannot be opened. Every other tool keeps the shared
# error_message, which keeps the server's reason for search, index and
# management errors.
TOOL_ERROR_FORMATTERS: dict[str, Callable[[Exception], str]] = {
    tool.__name__: kv_error_message
    for tool in (
        get_document_by_id,
        document_exists_by_id,
        touch_document_by_id,
        get_and_touch_document_by_id,
        lookup_subdocument,
        mutate_subdocument,
        upsert_document_by_id,
        insert_document_by_id,
        replace_document_by_id,
        delete_document_by_id,
    )
}


def get_tools(read_only_mode: bool = True) -> list[Callable]:
    """Get the list of tools based on the mode settings.

    This function determines which tools should be loaded based on the
    READ_ONLY_MODE setting. When read_only_mode is True, write tools are excluded.
    """
    return TOOL_SET.tools_for(read_only_mode=read_only_mode)


__all__ = [
    # Individual tools
    "get_server_configuration_status",
    "test_cluster_connection",
    "get_scopes_and_collections_in_bucket",
    "get_collections_in_scope",
    "get_scopes_in_bucket",
    "get_buckets_in_cluster",
    "get_bucket_config",
    "get_document_by_id",
    "document_exists_by_id",
    "touch_document_by_id",
    "get_and_touch_document_by_id",
    "lookup_subdocument",
    "mutate_subdocument",
    "upsert_document_by_id",
    "insert_document_by_id",
    "replace_document_by_id",
    "delete_document_by_id",
    "create_scope",
    "create_collection",
    "delete_scope",
    "delete_collection",
    "get_schema_for_collection",
    "run_sql_plus_plus_query",
    "explain_sql_plus_plus_query",
    "get_index_advisor_recommendations",
    "list_indexes",
    "get_index_stats",
    "create_index",
    "create_query_index",
    "build_index",
    "drop_index",
    "list_search_indexes",
    "get_search_index_definition",
    "run_search",
    "upsert_search_index",
    "drop_search_index",
    "run_vector_query",
    "run_vector_search",
    "get_cluster_health_and_services",
    "get_client_connectivity_report",
    "get_cluster_metrics",
    "get_cluster_tasks",
    "get_cluster_health_snapshot",
    "get_cluster_system_events",
    "get_cluster_query_vitals",
    "get_active_queries",
    "delete_active_query",
    "get_queries_not_selective",
    "get_queries_not_using_covering_index",
    "get_queries_using_primary_index",
    "get_queries_with_large_result_count",
    "get_queries_with_largest_response_sizes",
    "get_longest_running_queries",
    "get_most_frequent_queries",
    "discover_tool_input_values",
    # Tool inventory
    "TOOL_SET",
    "TOOL_DEPLOYMENT_REQUIREMENTS",
    # Tool categories
    "READ_ONLY_TOOLS",
    "WRITE_TOOLS",
    # Tool annotations
    "TOOL_ANNOTATIONS",
    "TOOL_SCOPE_HINTS",
    # Per-tool error formatting (read by servers/operational/spec.py)
    "TOOL_ERROR_FORMATTERS",
    "TOOL_SETS",
    # Convenience
    "ALL_TOOLS",
    "get_tools",
]
