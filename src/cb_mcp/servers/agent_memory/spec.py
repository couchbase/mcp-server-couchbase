"""The Agent Memory server.

Its identity is declared here as data so the shared core can build it
without special-casing it, and so cross-server invariants can be checked by
reading the spec rather than starting a server.

A skeleton for now: no Agent Memory tools, no backend connection and no
backend credentials. It serves only the shared ``get_server_configuration_status``
tool every server exposes.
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
    # No backend SDK yet, so nothing to route into our logging.
    sdk_log_hook=NO_SDK_LOG_HOOK,
    # Audited under its own Tier-2 block (0x11000). The block is allocated
    # before the tools exist so its id range is fixed from the first release;
    # only the shared status tool is classified in it so far.
    audit_package="agent_memory",
)
