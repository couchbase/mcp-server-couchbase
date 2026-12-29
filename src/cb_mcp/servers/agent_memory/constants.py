"""Identity constants for the Agent Memory server.

Separate from ``__init__`` so this server's tool and helper modules can
import its logger namespace cheaply. Note the separation alone is not what
avoids the import cycle — importing any submodule runs the package
``__init__`` first, so that file must also stay inert. See its docstring.

This module is deliberately SDK-free: ``src/mcp_server.py`` imports the
port/log-file values from here at module scope.
"""

from ...utils.constants import LOGGER_NAMESPACE

#: Stable id: the CLI subcommand, the telemetry dimension, and the value
#: reported as ``server_id``.
SERVER_ID = "agent-memory"

#: What MCP clients receive as ``serverInfo.name``. Wire-visible, so changing
#: it is a breaking change for every connected client.
FASTMCP_SERVER_NAME = "couchbase-agent-memory"

#: This server's logger namespace. The hyphen (matching SERVER_ID) is
#: deliberate: ``logging`` splits hierarchy on "." only, so this is a sibling
#: of the other servers' namespaces rather than nested under one of them.
AGENT_MEMORY_LOGGER_NAMESPACE = f"{LOGGER_NAMESPACE}.{SERVER_ID}"

#: Default port for this server under a network transport. Must differ from
#: every other server's default_port (see ServerSpec.default_port).
DEFAULT_AGENT_MEMORY_PORT = 8002

#: Default base path for this server's log files. Must differ from every
#: other server's default_log_file — RotatingFileHandler is not
#: multi-process safe.
DEFAULT_AGENT_MEMORY_LOG_FILE = "mcp_server_agent_memory.log"

# --- Memory behaviour (PRD: "MCP server for Agent Memory") -------------------

#: Every memory this server writes goes under this one session, per user.
#: Ready-made clients cannot create and thread a session id reliably, so the
#: PRD fixes it (AM-F4). A string because Agent Memory session ids are strings.
DEFAULT_SESSION_ID = "0"

#: The token claim whose value becomes the Agent Memory ``user_id`` (AM-F3).
DEFAULT_USER_CLAIM = "sub"

#: How many memory blocks ``search_memory`` returns unless the caller asks for
#: fewer, and the most it will ever return. Bounded so one call cannot fill an
#: agent's context window (AM-P4).
DEFAULT_SEARCH_LIMIT = 10
MAX_SEARCH_LIMIT = 50

#: The most facts one ``add_memory`` call may write, and the longest one fact
#: may be. Agents call this tool far more often than people would (PRD Q5), so
#: one call should not be able to push an unbounded payload.
MAX_FACTS_PER_CALL = 20
MAX_FACT_LENGTH = 4000

# --- Hop 2: how this server authenticates to Agent Memory (AM-F8, AM-F9) -----

#: Managed (Capella) Agent Memory: a static API key, sent as the bearer token.
AUTH_MODE_API_KEY = "api_key"

#: Self-managed Agent Memory: this server is an OAuth client and gets its own
#: access token with the client-credentials grant, renewed before it expires.
AUTH_MODE_CLIENT_CREDENTIALS = "client_credentials"

#: What audit records show as the hop-2 identity (``cb_userid``) when the
#: server uses an API key: a fixed label, because the key is a secret.
AUDIT_API_KEY_IDENTITY = "api-key"
