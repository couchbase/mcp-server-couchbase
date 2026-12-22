"""Provider for the standalone host, Agent Memory server.

Holds the two things that outlive a single tool call:

* one ``AgentMemoryClient`` for the whole server, created on first use. It
  authenticates as this MCP server (a service credential), not as any end
  user: Agent Memory authorizes credentials, and the end user travels as the
  ``user_id`` in each request (PRD, "Authentication, by hop").

Each call checks that the user and session ``"0"`` exist (two small reads) and
creates them if needed. There is no cache: the reads are cheap next to the
embedding and search a tool call already does, and without a cache there is
nothing to go stale when an administrator deletes a user. Add one only if
measurements show the reads matter.

Satisfies ``cb_mcp.utils.agent_memory.contracts.AgentMemoryProvider``.
Imports the SDK lazily (inside ``_client``), like ``sessions.py``, so this
module can be imported where the SDK is not installed.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from fastmcp import Context

from cb_mcp.servers.agent_memory.constants import DEFAULT_USER_CLAIM
from cb_mcp.utils.agent_memory.errors import AgentMemoryNotConfiguredError
from cb_mcp.utils.agent_memory.sessions import ensure_default_session

if TYPE_CHECKING:
    from agentmemory import AgentMemoryClient, SessionResource


class AgentMemoryProvider:
    """One shared Agent Memory client.

    Tool handlers run in FastMCP's thread pool, so creating and closing the
    client is guarded by a ``threading.Lock``. Two concurrent first calls for
    the same user may both create the user or session; ``sessions.py``
    tolerates the resulting conflict.
    """

    def __init__(self, settings: Mapping[str, Any]) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._client_instance: AgentMemoryClient | None = None

    # --- AgentMemoryProvider -------------------------------------------------

    @property
    def user_claim(self) -> str:
        return self._settings.get("agent_memory_user_claim") or DEFAULT_USER_CLAIM

    def default_session(
        self, user_id: str, *, display_name: str | None = None
    ) -> SessionResource:
        return ensure_default_session(
            self._client(),
            user_id,
            jit_user_creation=bool(
                self._settings.get("agent_memory_jit_user_creation", False)
            ),
            display_name=display_name,
        )

    # --- ProviderLifecycle ---------------------------------------------------

    def close(self) -> None:
        """Close the HTTP client."""
        with self._lock:
            client, self._client_instance = self._client_instance, None
        if client is not None:
            client.close()

    def get_configuration(
        self, ctx: Context
    ) -> Mapping[str, Any]:  # ctx unused; settings come from init
        """Return this server's backend configuration. Never includes secrets."""
        s = self._settings
        return {
            "agent_memory_url": s.get("agent_memory_url") or "Not set",
            "agent_memory_token_configured": bool(s.get("agent_memory_token")),
            "agent_memory_user_claim": self.user_claim,
            "agent_memory_jit_user_creation": bool(
                s.get("agent_memory_jit_user_creation", False)
            ),
        }

    def is_connected(
        self, ctx: Context
    ) -> bool:  # ctx unused; one client shared across callers
        """True once the Agent Memory client has been created."""
        return self._client_instance is not None

    # --- internals -----------------------------------------------------------

    def _client(self) -> AgentMemoryClient:
        """The shared client, created on first use."""
        if self._client_instance is not None:
            return self._client_instance
        with self._lock:
            if self._client_instance is None:
                self._client_instance = self._connect()
            return self._client_instance

    def _connect(self) -> AgentMemoryClient:
        from agentmemory import AgentMemoryClient  # noqa: PLC0415

        url = self._settings.get("agent_memory_url")
        token = self._settings.get("agent_memory_token")
        if not url:
            raise AgentMemoryNotConfiguredError(
                "No Agent Memory endpoint configured. Set CB_AGENT_MEMORY_URL."
            )
        if not token:
            # Checked here, not left to the SDK: given no token, the SDK falls
            # back to the AGENTMEMORY_JWT_TOKEN environment variable, which
            # would let a stray credential in the environment be used instead
            # of failing closed.
            raise AgentMemoryNotConfiguredError(
                "No Agent Memory credential configured. Set CB_AGENT_MEMORY_TOKEN."
            )
        return AgentMemoryClient(base_url=url, token=token)
