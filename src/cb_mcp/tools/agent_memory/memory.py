"""search_memory and add_memory: the Agent Memory server's two tools.

Neither takes a user or a session argument, on purpose (PRD, "The central
decisions"):

* The user comes from the caller's OAuth token (AM-F3), via
  ``get_caller_session`` / ``get_caller_search_session``. A model cannot
  pass, guess or hallucinate another user's id because there is no parameter
  to put it in.
* The session is always ``"0"`` (AM-F4). Writes go there, and search covers
  every session of the user (AM-F5), so nothing about sessions is left to the
  model. A search creates nothing: it goes through a session the user already
  has, and finds nothing for a user with no session. Only ``add_memory``
  creates a missing user (with JIT on); see ``sessions.py`` for what a search
  does instead.

Errors follow the operational server's conventions:

* ``search_memory`` is a read tool: it returns plain data and raises on
  failure, like ``run_sql_plus_plus_query``.
* ``add_memory`` is a write tool: it returns a ``tool_success`` /
  ``tool_error`` envelope, like the KV write tools.

Either way the full error goes to the server log and the client gets the short
form from ``agent_memory_error_message``.

If Agent Memory answers 401 to this server's client-credentials token
(self-managed), the token is renewed and the call retried once; see
``_call_with_session``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

from fastmcp import Context

from ...servers.agent_memory.constants import (
    AGENT_MEMORY_LOGGER_NAMESPACE,
    DEFAULT_SEARCH_LIMIT,
    MAX_FACT_LENGTH,
    MAX_FACTS_PER_CALL,
    MAX_SEARCH_LIMIT,
)
from ...utils.agent_memory.context import (
    get_agent_memory_provider,
    get_caller_search_session,
    get_caller_session,
)
from ...utils.agent_memory.errors import (
    AgentMemoryToolError,
    agent_memory_error_message,
)
from ...utils.responses import tool_error, tool_success

if TYPE_CHECKING:
    from agentmemory import MemoryBlock, SessionResource

logger = logging.getLogger(f"{AGENT_MEMORY_LOGGER_NAMESPACE}.tools.memory")

T = TypeVar("T")


def search_memory(
    ctx: Context, query: str, limit: int = DEFAULT_SEARCH_LIMIT
) -> list[dict[str, Any]]:
    """Search the user's long-term memory for facts relevant to a query.

    Use this before answering when earlier preferences, decisions, or project
    context might matter. The search is semantic and covers everything this
    user has stored from any client; you do not need to pass a user or session.

    Results come most relevant first, each with ``block_id``, ``text``,
    ``created_at`` and, when available, a ``score``. The score only ranks
    results within one search: higher means more relevant, but it is not a
    0-1 probability and cannot be compared across searches or used as a cutoff.

    Args:
        query: What to look for, in natural language.
        limit: The most results to return (1-50, default 10).
    """
    if not query or not query.strip():
        raise ValueError("query must not be empty.")
    limit = max(1, min(int(limit), MAX_SEARCH_LIMIT))

    from agentmemory import FilterOptions  # noqa: PLC0415

    try:
        result = _call_with_session(
            ctx,
            get_caller_search_session,
            lambda session: session.search_memory(
                query=query,
                # "all": search every session of this user, not only session
                # "0". The SDK's default is the current session only; we need
                # user-level search, so the filter is set here rather than
                # left to the caller.
                filters=FilterOptions(session_ids="all", relevant_k=limit),
            ),
        )
        if result is None:
            logger.info("Memory search skipped: the user has no memories yet")
            return []
        blocks = result.memory_blocks[:limit]
        logger.info(f"Memory search returned {len(blocks)} result(s)")
        return [_block_to_dict(block) for block in blocks]
    except AgentMemoryToolError as e:
        # Ours (no identity, user missing, not configured): the message was
        # written for the client already, so the original goes back as is.
        logger.warning(f"Memory search refused: {e}")
        raise
    except Exception as e:
        logger.error(f"Error searching memory: {e}", exc_info=True)
        # The full SDK error stays in the log; the client gets the short one.
        raise RuntimeError(agent_memory_error_message(e)) from e


def add_memory(ctx: Context, facts: list[str]) -> dict[str, Any]:
    """Save facts to the user's long-term memory so later conversations, in any client, can use them.

    Use this for durable information worth remembering: preferences,
    decisions, project or codebase context. Write each fact as one
    self-contained sentence. Do not store secrets or credentials.

    Args:
        facts: One or more facts, each a short sentence (at most 20 per call).

    Returns ``success`` with ``accepted_count``, ``rejected_count`` and the
    new ``block_ids``, or ``success: false`` with an ``error``. Memories are
    processed in the background, so a fact may take a few seconds to show up
    in ``search_memory``.
    """
    try:
        cleaned = _validate_facts(facts)
        response = _call_with_session(
            ctx,
            lambda c: get_caller_session(c).session,
            lambda session: session.add_memory(facts=cleaned),
        )
        logger.info(
            f"Added memory: {response.accepted_count} accepted, "
            f"{response.rejected_count} rejected"
        )
        return tool_success(
            accepted_count=response.accepted_count,
            rejected_count=response.rejected_count,
            block_ids=list(response.block_ids),
        )
    except (AgentMemoryToolError, ValueError) as e:
        # Ours: bad input, no identity, user missing, not configured.
        logger.warning(f"Add memory refused: {e}")
        return tool_error(e)
    except Exception as e:
        logger.error(f"Error adding memory: {e}", exc_info=True)
        return tool_error(agent_memory_error_message(e), cause=e)


# --- helpers -----------------------------------------------------------------


def _call_with_session(
    ctx: Context,
    get_session: Callable[[Context], SessionResource | None],
    operation: Callable[[SessionResource], T],
) -> T | None:
    """Run ``operation`` on the caller's session from ``get_session``.

    ``get_session`` is ``"0"`` (created if missing) for a write, or an
    existing session for a search. Returns ``None``, without calling
    ``operation``, when ``get_session`` finds no session.

    If Agent Memory rejects this server's access token (401), the cached
    client-credentials token is dropped and the whole call, including the
    user/session check, is retried once with a new one. That covers a token
    revoked or expired early, which the token source's own expiry estimate
    cannot see. Retrying is safe for writes too: a 401 means the request was
    refused before Agent Memory did anything.

    Not retried: a 403 (the token is valid but its role is too low, so a new
    token would be refused the same way) and an API key (nothing to renew).
    """
    from agentmemory import AuthenticationError, AuthorizationError  # noqa: PLC0415

    def run() -> T | None:
        session = get_session(ctx)
        return None if session is None else operation(session)

    try:
        return run()
    except AuthenticationError as e:
        if isinstance(e, AuthorizationError):
            raise
        if not get_agent_memory_provider(ctx).renew_backend_token():
            raise
        logger.info(
            "Agent Memory rejected this server's access token; "
            "getting a new one and retrying once"
        )
        return run()


def _validate_facts(facts: list[str]) -> list[str]:
    if not facts:
        raise ValueError("facts must contain at least one fact.")
    if len(facts) > MAX_FACTS_PER_CALL:
        raise ValueError(
            f"At most {MAX_FACTS_PER_CALL} facts can be added in one call; "
            f"got {len(facts)}."
        )
    cleaned = []
    for i, fact in enumerate(facts):
        if not isinstance(fact, str) or not fact.strip():
            raise ValueError(f"facts[{i}] is empty.")
        if len(fact) > MAX_FACT_LENGTH:
            raise ValueError(
                f"facts[{i}] is {len(fact)} characters; the limit is {MAX_FACT_LENGTH}."
            )
        cleaned.append(fact.strip())
    return cleaned


def _block_to_dict(block: MemoryBlock) -> dict[str, Any]:
    """The fields of a memory block a model needs, and nothing else.

    Leaves out ``user_id`` and ``session_id`` (always the caller and ``"0"``)
    and processing internals, to keep results small.
    """
    if block.fact:
        text = block.fact
    elif block.message is not None:
        parts = [block.message.user_content, block.message.assistant_content]
        text = "\n".join(p for p in parts if p)
    else:
        text = block.summary or ""
    result: dict[str, Any] = {
        "block_id": block.block_id,
        "text": text,
        "created_at": block.created_at or block.ingested_at,
    }
    if block.rel_score is not None:
        result["score"] = block.rel_score
    return result
