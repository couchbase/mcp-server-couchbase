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
