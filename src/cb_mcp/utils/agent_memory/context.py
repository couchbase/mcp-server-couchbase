"""What a tool calls to get the session it should read or write.

One function, ``get_caller_session``, so every tool resolves the user the same
way: from the caller's token, through the configured claim, never from an
argument.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple, cast

from fastmcp import Context

from ..context import get_cluster_provider
from .contracts import AgentMemoryProvider
from .identity import current_claims, current_user_id

if TYPE_CHECKING:
    from agentmemory import SessionResource

_PROVIDER_MISSING = (
    "Agent Memory provider not initialized. "
    "The lifespan must populate AppContext.cluster_provider before tools run."
)


class CallerSession(NamedTuple):
    """The caller's Agent Memory user id and their default session."""

    user_id: str
    session: SessionResource


def get_agent_memory_provider(ctx: Context) -> AgentMemoryProvider:
    """The request's provider, narrowed to this server's contract.

    ``cast`` rather than ``isinstance``, as in the Operational Insights
    helpers: the subcommand that built this process passed this server's spec
    and this server's provider together, so the pairing is guaranteed.
    """
    provider = get_cluster_provider(ctx)
    if provider is None:
        raise RuntimeError(_PROVIDER_MISSING)
    return cast(AgentMemoryProvider, provider)


def get_caller_session(ctx: Context) -> CallerSession:
    """The calling user's id and session ``"0"``, created on first use."""
    provider = get_agent_memory_provider(ctx)
    user_id = current_user_id(provider.user_claim)
    claims = current_claims()
    display_name = claims.get("name") or claims.get("preferred_username")
    session = provider.default_session(
        user_id,
        display_name=display_name if isinstance(display_name, str) else None,
    )
    return CallerSession(user_id, session)
