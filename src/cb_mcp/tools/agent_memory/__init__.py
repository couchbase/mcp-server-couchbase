"""
Agent Memory MCP Tools

``search_memory`` (read, scope ``couchbase-mcp:read``) and ``add_memory``
(write, scope ``couchbase-mcp:write``), as the PRD specifies, plus the shared
``get_server_configuration_status`` every server registers.

Being in ``write`` is what makes ``add_memory`` require the write scope and
disappear under read-only mode; nothing else needs to declare it.
"""

from mcp.types import ToolAnnotations

from ...core.spec import ToolSet
from ..status import get_server_configuration_status
from .memory import add_memory, search_memory

TOOL_SET = ToolSet(
    read_only=(
        # Shared across every server — same function object as the other
        # servers register. See cb_mcp/tools/status.py.
        get_server_configuration_status,
        search_memory,
    ),
    write=(add_memory,),
    # Category names accepted by --disabled-tools / --confirmation-required-tools.
    categories={
        "cluster-setup-and-health": (get_server_configuration_status,),
        "memory": (search_memory, add_memory),
    },
)

# Tool annotations for MCP clients (readOnlyHint, destructiveHint, etc.)
TOOL_ANNOTATIONS: dict[str, ToolAnnotations] = {
    "get_server_configuration_status": ToolAnnotations(readOnlyHint=True),
    "search_memory": ToolAnnotations(readOnlyHint=True),
    # Adds new memories and never changes or deletes existing ones.
    "add_memory": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False
    ),
}

__all__ = [
    "TOOL_ANNOTATIONS",
    "TOOL_SET",
    "add_memory",
    "get_server_configuration_status",
    "search_memory",
]
