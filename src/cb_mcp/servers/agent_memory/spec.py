"""The Agent Memory server.

Its identity is declared here as data so the shared core can build it
without special-casing it, and so cross-server invariants can be checked by
reading the spec rather than starting a server.

Serves ``search_memory`` and ``add_memory`` over one Agent Memory backend,
plus the shared ``get_server_configuration_status``. Every memory is keyed to
the user taken from the caller's OAuth token and written under the fixed
session ``"0"`` (see ``tools/agent_memory/memory.py``).
"""

from ...core.spec import ScopeSpec, ServerSpec
from ...tools.agent_memory import TOOL_ANNOTATIONS, TOOL_SET
from ...utils.constants import SCOPE_READ, SCOPE_WRITE
from ...utils.logging import NO_SDK_LOG_HOOK
from .constants import (
    AGENT_MEMORY_LOGGER_NAMESPACE,
    DEFAULT_AGENT_MEMORY_LOG_FILE,
    DEFAULT_AGENT_MEMORY_PORT,
    FASTMCP_SERVER_NAME,
    SERVER_ID,
)

SPEC = ServerSpec(
    id=SERVER_ID,
    # Wire-visible: what clients receive as serverInfo.name.
    fastmcp_name=FASTMCP_SERVER_NAME,
    logger_namespace=AGENT_MEMORY_LOGGER_NAMESPACE,
    display_name="Couchbase Agent Memory MCP Server",
    tools=TOOL_SET,
    # Must differ from every other server's values (see ServerSpec.default_port
    # / default_log_file docstrings).
    default_port=DEFAULT_AGENT_MEMORY_PORT,
    default_log_file=DEFAULT_AGENT_MEMORY_LOG_FILE,
    # Reuses the canonical scope labels, like the other servers.
    scopes=ScopeSpec(read=SCOPE_READ, write=SCOPE_WRITE),
    annotations=TOOL_ANNOTATIONS,
    # The Agent Memory SDK logs through its own ``agentmemory`` logger and has
    # no forwarding hook to call, so there is nothing to route here.
    sdk_log_hook=NO_SDK_LOG_HOOK,
    reported_dependencies=("couchbase-agent-memory",),
    # Endpoints, the client id, audience, scope, claim name, JIT switch and the
    # resolved auth mode are configuration, safe to log. The API key and the
    # client secret are hop-2 credentials (AM-S4): their presence may be
    # logged, never their value.
    safe_settings_keys=(
        "agent_memory_url",
        "agent_memory_token_url",
        "agent_memory_client_id",
        "agent_memory_audience",
        "agent_memory_scope",
        "agent_memory_auth_mode",
        "agent_memory_user_claim",
        "agent_memory_jit_user_creation",
    ),
    secret_settings_keys=("agent_memory_api_key", "agent_memory_client_secret"),
    # Audited under its own Tier-2 block (0x11000). The block is allocated
    # before the tools exist so its id range is fixed from the first release;
    # only the shared status tool is classified in it so far.
    audit_package="agent_memory",
    # Memory is keyed to the user in the caller's OAuth token, so the server
    # refuses to start without one: Streamable HTTP with OAuth only (AM-F2,
    # "Hop 1 is always OAuth"). stdio cannot carry OAuth, and an unverified
    # env-var user id would let anyone claim any user (PRD, Alternative 2).
    requires_authenticated_caller=True,
)
