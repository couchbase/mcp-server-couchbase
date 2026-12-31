"""The provider contract for the Agent Memory server.

Lives here rather than in ``cb_mcp.core.contracts`` because it names Agent
Memory SDK types, and ``core`` must stay free of every server's SDK.
``core`` owns only the service-agnostic half, ``ProviderLifecycle``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

from ...core.contracts import ProviderLifecycle

if TYPE_CHECKING:
    from agentmemory import SessionResource


class AgentMemoryProvider(ProviderLifecycle, Protocol):
    """Hands tools a session of the user they act for.

    ``user_claim``
        Which access-token claim names the Agent Memory user.
    """

    user_claim: str

    def default_session(
        self, user_id: str, *, display_name: str | None = None
    ) -> SessionResource:
        """The user's session ``"0"``, checked (and created if missing) on every call."""

    def search_session(self, user_id: str) -> SessionResource | None:
        """An existing session to search through (``"0"`` preferred), or ``None``.

        Creates nothing, not even the user with JIT on: a search must not need
        write access. ``None`` means there is nothing to search; a missing user
        raises ``AgentMemoryUserNotFoundError`` unless JIT is on and the server
        is read-write, where their first ``add_memory`` creates them.
        """

    def health(self, user_id: str | None) -> dict[str, Any]:
        """A health report on the Agent Memory service, for this caller.

        See ``cb_mcp.utils.agent_memory.health``. Creates nothing. Raises
        ``AgentMemoryNotConfiguredError`` when no endpoint or credential is
        set; every other problem is reported in the result.
        """

    def renew_backend_token(self) -> bool:
        """Drop this server's cached Agent Memory access token.

        The next request then gets a new one. Returns ``False`` when the
        credential cannot be renewed (an API key).
        """
