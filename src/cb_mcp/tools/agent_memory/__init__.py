"""
Agent Memory MCP Tools

The Agent Memory server has no tools of its own yet. It registers only
``get_server_configuration_status``, the one function every server shares
(``cb_mcp.tools.status``), so an operator can always ask what the server
resolved its configuration to.
"""

from mcp.types import ToolAnnotations

from ...core.spec import ToolSet
from ..status import get_server_configuration_status

TOOL_SET = ToolSet(
    read_only=(
        # Shared across every server — same function object as the other
        # servers register. See cb_mcp/tools/status.py.
        get_server_configuration_status,
    ),
    # Category names accepted by --disabled-tools / --confirmation-required-tools.
    categories={
        "cluster-setup-and-health": (get_server_configuration_status,),
    },
)

# Tool annotations for MCP clients (readOnlyHint, destructiveHint, etc.)
TOOL_ANNOTATIONS: dict[str, ToolAnnotations] = {
    "get_server_configuration_status": ToolAnnotations(readOnlyHint=True),
}

__all__ = [
    "TOOL_ANNOTATIONS",
    "TOOL_SET",
    "get_server_configuration_status",
]
