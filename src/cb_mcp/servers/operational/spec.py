"""The operational Couchbase cluster server.

This is the server that has always shipped: Data, Query and Index services
reached through the ``couchbase`` SDK. Its identity is declared here as data so
the shared core can build it without special-casing it, and so cross-server
invariants can be checked by reading the spec rather than starting a server.

Every value below is the one already in use — this module names existing
behaviour, it does not change it.
"""

import couchbase

from ...core.spec import ScopeSpec, ServerSpec
from ...tools.operational import (
    DUAL_SCOPE_TOOLS,
    TOOL_ANNOTATIONS,
    TOOL_DEPLOYMENT_REQUIREMENTS,
    TOOL_ERROR_FORMATTERS,
    TOOL_SCOPE_HINTS,
    TOOL_SET,
)
from ...utils.constants import SCOPE_READ, SCOPE_WRITE
from ...utils.operational.connection_string import resolve_deployment
from .constants import (
    DEFAULT_OPERATIONAL_LOG_FILE,
    DEFAULT_OPERATIONAL_PORT,
    FASTMCP_SERVER_NAME,
    OPERATIONAL_LOGGER_NAMESPACE,
    SERVER_ID,
)


def _configure_couchbase_sdk_logging(logger_root: str, level: int) -> None:
    """Route the Couchbase SDK's own records into ``logger_root``.

    Wrapped rather than referencing ``couchbase.configure_logging`` directly in
    the spec, so the attribute is looked up per call. Binding the function
    object at import time would freeze it before tests could patch it — and
    the SDK accepts this call only once per process, so tests must be able to.
    """
    couchbase.configure_logging(logger_root, level)


SPEC = ServerSpec(
    id=SERVER_ID,
    # Wire-visible: what clients receive as serverInfo.name.
    fastmcp_name=FASTMCP_SERVER_NAME,
    logger_namespace=OPERATIONAL_LOGGER_NAMESPACE,
    display_name="Couchbase MCP Server",
    tools=TOOL_SET,
    # The long-standing values: this server keeps them so existing
    # deployments, compose files and log tooling are unaffected. A second
    # server must pick different ones.
    default_port=DEFAULT_OPERATIONAL_PORT,
    default_log_file=DEFAULT_OPERATIONAL_LOG_FILE,
    scopes=ScopeSpec(read=SCOPE_READ, write=SCOPE_WRITE),
    annotations=TOOL_ANNOTATIONS,
    scope_hints=TOOL_SCOPE_HINTS,
    dual_scope_tool_names=DUAL_SCOPE_TOOLS,
    error_formatters=TOOL_ERROR_FORMATTERS,
    # One vocabulary: a tool set is a category, so the name that disables a
    # group of tools (CB_MCP_DISABLED_TOOLS) also selects it (CB_MCP_TOOL_SETS).
    tool_sets=TOOL_SET.category_tool_names,
    # Capella does not expose the REST endpoints a few of these tools call, so
    # those tools are not registered when the connection string names a Capella
    # cluster. The resolver lives beside the connection-string helpers it uses;
    # naming it here is what lets the generic host apply it without knowing
    # what a ``couchbase://`` host looks like.
    deployment_requirements=TOOL_DEPLOYMENT_REQUIREMENTS,
    deployment_resolver=resolve_deployment,
    # This server owns the Couchbase SDK's logging. The SDK accepts this call
    # only once per process, so no other server may make it.
    sdk_log_hook=_configure_couchbase_sdk_logging,
    reported_dependencies=("couchbase", "lark"),
    # Only what is genuinely operational-specific: the shared env-info lists
    # already cover connection_string, password and ca_cert_path, which every
    # server has. mTLS client credentials have no analytics equivalent, and
    # CB_MCP_EMBEDDING_MODEL_* (for run_vector_query / run_vector_search) is read
    # only by this server's tools even though every server's CLI parses the
    # flags (see core/cli/options.py's embedding_options docstring).
    safe_settings_keys=(
        "disable_x509_strict",
        "embedding_provider",
        "embedding_model",
        "embedding_endpoint",
        "embedding_aws_region",
    ),
    secret_settings_keys=(
        "client_cert_path",
        "client_key_path",
        "embedding_api_key",
        "embedding_aws_access_key_id",
        "embedding_aws_secret_access_key",
    ),
    audit_package="operational",
)
