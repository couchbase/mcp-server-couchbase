"""The operational server's tool census.

What ``operational`` is expected to register, and with which required
parameters — the fixture behind ``test_mcp_integration.py``'s
``test_all_expected_tools_registered`` / ``test_no_unexpected_tools``.

Lives beside the tests that use it rather than in
``tests/integration/conftest.py``, where it used to sit above the generic
session plumbing. That mattered once a second server existed: every
Operational Insights test imports that conftest for the session helpers, and
inherited ~170 lines describing a tool set its server does not have. The
Operational Insights server keeps its own, much smaller census in
``tests/integration/operational_insights/test_operational_insights_mcp_integration.py``.
"""

# Tools we expect to be registered by the server
EXPECTED_TOOLS = {
    "get_buckets_in_cluster",
    "get_bucket_config",
    "get_server_configuration_status",
    "test_cluster_connection",
    "get_scopes_and_collections_in_bucket",
    "get_collections_in_scope",
    "get_scopes_in_bucket",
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
    # Scope/collection management (write) tools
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
    # FTS tools
    "list_search_indexes",
    "get_search_index_definition",
    "run_search",
    "upsert_search_index",
    "drop_search_index",
    # Vector search tools
    "run_vector_query",
    "run_vector_search",
    "get_cluster_health_and_services",
    "get_client_connectivity_report",
    "get_cluster_metrics",
    "get_cluster_tasks",
    "get_cluster_health_snapshot",
    "get_cluster_system_events",
    # Query service admin (N1QL Admin REST API) tools
    "get_cluster_query_vitals",
    "get_active_queries",
    "delete_active_query",
    # Performance analysis tools
    "get_longest_running_queries",
    "get_most_frequent_queries",
    "get_queries_with_largest_response_sizes",
    "get_queries_with_large_result_count",
    "get_queries_using_primary_index",
    "get_queries_not_using_covering_index",
    "get_queries_not_selective",
    # Reference data tools
    "discover_tool_input_values",
}

# Tools organized by category for validation
TOOLS_BY_CATEGORY = {
    "server": {
        "get_server_configuration_status",
        "test_cluster_connection",
        "get_buckets_in_cluster",
        "get_bucket_config",
        "get_scopes_in_bucket",
        "get_scopes_and_collections_in_bucket",
        "get_collections_in_scope",
        "get_cluster_health_and_services",
        "get_client_connectivity_report",
        "get_cluster_metrics",
        "get_cluster_tasks",
        "get_cluster_health_snapshot",
        "get_cluster_system_events",
    },
    "kv": {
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
    },
    "query": {
        "get_schema_for_collection",
        "run_sql_plus_plus_query",
        "explain_sql_plus_plus_query",
    },
    "index": {
        "list_indexes",
        "get_index_stats",
        "get_index_advisor_recommendations",
        "create_index",
        "create_query_index",
        "build_index",
        "drop_index",
    },
    "fts": {
        "list_search_indexes",
        "get_search_index_definition",
        "run_search",
        "upsert_search_index",
        "drop_search_index",
    },
    "vector_search": {
        "run_vector_query",
        "run_vector_search",
    },
    "query_admin": {
        "get_cluster_query_vitals",
        "get_active_queries",
        "delete_active_query",
    },
    "management": {
        "create_scope",
        "create_collection",
        "delete_scope",
        "delete_collection",
    },
    "performance": {
        "get_longest_running_queries",
        "get_most_frequent_queries",
        "get_queries_with_largest_response_sizes",
        "get_queries_with_large_result_count",
        "get_queries_using_primary_index",
        "get_queries_not_using_covering_index",
        "get_queries_not_selective",
    },
    "reference": {
        "discover_tool_input_values",
    },
}

#: Tools the server registers only on a self-managed connection; on Capella they
#: are withheld (see ``_deployment.py``). Mirrors ``TOOL_DEPLOYMENT_REQUIREMENTS``,
#: spelled out rather than imported for the same reason as ``REST_ONLY_TOOLS`` in
#: ``test_deployment_gating.py``: a mistaken edit to that mapping should fail a
#: test, not silently redefine what these tests expect.
ON_PREM_ONLY_TOOLS = frozenset(
    {
        "get_cluster_metrics",
        "get_cluster_tasks",
        "get_bucket_config",
        "get_cluster_health_snapshot",
        "get_cluster_system_events",
        "get_index_stats",
        "get_cluster_query_vitals",
        "get_active_queries",
        "delete_active_query",
        "discover_tool_input_values",
    }
)

# Expected required parameters for tools that need them
TOOL_REQUIRED_PARAMS = {
    # tool_name is the only required argument -- omitting search_keywords is browse mode.
    "discover_tool_input_values": ["tool_name"],
    "get_scopes_in_bucket": ["bucket_name"],
    "get_scopes_and_collections_in_bucket": ["bucket_name"],
    "get_collections_in_scope": ["bucket_name", "scope_name"],
    "get_document_by_id": ["bucket_name", "scope_name", "collection_name"],
    "document_exists_by_id": [
        "bucket_name",
        "scope_name",
        "collection_name",
        "document_id",
    ],
    "touch_document_by_id": [
        "bucket_name",
        "scope_name",
        "collection_name",
        "document_id",
        "expiry_seconds",
    ],
    "get_and_touch_document_by_id": [
        "bucket_name",
        "scope_name",
        "collection_name",
        "document_id",
        "expiry_seconds",
    ],
    "upsert_document_by_id": [
        "bucket_name",
        "scope_name",
        "collection_name",
        "document_id",
        "document_content",
    ],
    "delete_document_by_id": [
        "bucket_name",
        "scope_name",
        "collection_name",
        "document_id",
    ],
    "insert_document_by_id": [
        "bucket_name",
        "scope_name",
        "collection_name",
        "document_id",
        "document_content",
    ],
    "replace_document_by_id": [
        "bucket_name",
        "scope_name",
        "collection_name",
        "document_id",
        "document_content",
    ],
    "get_schema_for_collection": ["bucket_name", "scope_name", "collection_name"],
    "run_sql_plus_plus_query": ["bucket_name", "scope_name", "query"],
    "explain_sql_plus_plus_query": ["bucket_name", "scope_name", "query"],
    "get_index_advisor_recommendations": ["bucket_name", "scope_name", "query"],
    "create_scope": ["bucket_name", "scope_name"],
    "create_collection": ["bucket_name", "scope_name", "collection_name"],
    "delete_scope": ["bucket_name", "scope_name"],
    "delete_collection": ["bucket_name", "scope_name", "collection_name"],
    "create_index": [
        "bucket_name",
        "scope_name",
        "collection_name",
        "index_name",
        "keys",
    ],
    "create_query_index": [
        "bucket_name",
        "scope_name",
        "collection_name",
        "index_name",
        "index_type",
    ],
    "build_index": ["bucket_name", "scope_name", "collection_name"],
    "drop_index": ["bucket_name", "scope_name", "collection_name", "index_name"],
    "get_search_index_definition": ["index_name"],
    "run_search": ["index_name", "query"],
    "upsert_search_index": ["index_name", "source_name"],
    "drop_search_index": ["index_name"],
    "run_vector_query": [
        "bucket_name",
        "scope_name",
        "collection_name",
        "vector_field",
        "query_text",
        "distance_metric",
    ],
    "run_vector_search": ["index_name", "vector_field", "vector_query_text"],
    "delete_active_query": ["request_id"],
}

# Tools that take EITHER one document (the single-document parameters) OR a batch
# (the batch parameter). Neither side is required on its own, so the check is that
# every parameter exists and that the server rejects a call supplying neither, which
# the tool's own integration tests cover.
TOOL_SINGLE_OR_BATCH_PARAMS = {
    "get_document_by_id": ("document_ids", ["document_id"]),
}
