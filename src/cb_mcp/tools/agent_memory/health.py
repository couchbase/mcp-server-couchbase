"""get_agent_memory_server_health: is Agent Memory up, and can this server use it?

A read tool, so it stays available in read-only mode. It creates nothing: the
caller's user is looked up, never created, even with JIT on. The checks
themselves are in ``cb_mcp.utils.agent_memory.health``.

Problems with Agent Memory are reported in the result, not raised, because
reporting them is the tool's job. Only a server with no Agent Memory endpoint
or credential configured raises, like the other tools.
"""

from __future__ import annotations

import logging
from typing import Any

from fastmcp import Context

from ...servers.agent_memory.constants import AGENT_MEMORY_LOGGER_NAMESPACE
from ...utils.agent_memory.context import get_agent_memory_provider
from ...utils.agent_memory.errors import (
    AgentMemoryToolError,
    MissingCallerIdentityError,
    agent_memory_error_message,
)
from ...utils.agent_memory.identity import current_user_id

logger = logging.getLogger(f"{AGENT_MEMORY_LOGGER_NAMESPACE}.tools.health")


def get_agent_memory_server_health(ctx: Context) -> dict[str, Any]:
    """Check whether the Agent Memory service is healthy and usable by this server.

    Use this when search_memory or add_memory fail, or to confirm the setup
    works. It changes nothing.

    Returns:
        ``status``: ``healthy``, ``degraded`` (some part is unhealthy or could
        not be checked) or ``unhealthy`` (Agent Memory is unreachable or
        rejects this server's credential), and the details behind it:
        ``agent_memory`` (reachable, version), ``backend_credential`` (whether
        Agent Memory accepts this MCP server's own credential), ``components``
        (its Couchbase cluster, models, background processor and memory
        monitor), ``caller`` (whether the calling user exists in Agent Memory,
        and what happens if not) and ``hints`` (what to fix).
    """
    provider = get_agent_memory_provider(ctx)
    try:
        user_id: str | None = current_user_id(provider.user_claim)
        identity_error = None
    except MissingCallerIdentityError as e:
        user_id, identity_error = None, str(e)

    try:
        report = provider.health(user_id)
    except AgentMemoryToolError as e:
        # Not configured: the message was written for the client already.
        logger.warning(f"Agent Memory health check refused: {e}")
        raise
    except Exception as e:
        logger.error(f"Error checking Agent Memory health: {e}", exc_info=True)
        raise RuntimeError(agent_memory_error_message(e)) from e

    if identity_error is not None:
        report["caller"] = {"error": identity_error}
    logger.info(f"Agent Memory health: {report['status']}")
    return report
