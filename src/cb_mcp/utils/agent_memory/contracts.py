"""The provider contract for the Agent Memory server.

Lives here rather than in ``cb_mcp.core.contracts`` because it names Agent
Memory SDK types, and ``core`` must stay free of every server's SDK.
``core`` owns only the service-agnostic half, ``ProviderLifecycle``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from ...core.contracts import ProviderLifecycle

if TYPE_CHECKING:
    from agentmemory import SessionResource


class AgentMemoryProvider(ProviderLifecycle, Protocol):
    """Hands tools the default session of the user they act for.

    ``user_claim``
        Which access-token claim names the Agent Memory user.

    ``default_session``
        The user's session ``"0"``, checked (and created if missing) on
        every call.

    ``renew_backend_token``
        Drop this server's cached Agent Memory access token so the next
        request gets a new one. ``False`` when the credential cannot be
        renewed (an API key).
    """

    user_claim: str

    def default_session(
        self, user_id: str, *, display_name: str | None = None
    ) -> SessionResource: ...

    def renew_backend_token(self) -> bool: ...
