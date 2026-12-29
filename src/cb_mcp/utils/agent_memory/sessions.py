"""Make sure a user and their default session exist in Agent Memory.

Every memory this server writes lives under one session per user,
``DEFAULT_SESSION_ID`` (``"0"``). Agent Memory does not create sessions on its
own, so before the first read or write for a user this module checks, in order:

1. Does the user exist? If not, create it when JIT user creation is on;
   otherwise fail with ``AgentMemoryUserNotFoundError`` and write nothing
   (AM-F7).
2. Does the user's session ``"0"`` exist? If not, create it. This is not
   gated by JIT: the PRD's JIT switch is about creating *users*, and session
   ``"0"`` is this server's own bookkeeping for a user that already exists.

This runs on every call; see the provider's docstring for why there is no
cache.

A user created just-in-time is recorded as the core ``user provisioned`` audit
event (AM-O3), so the creation rate can be reported and stray users traced.

Both creates tolerate a ``ConflictError``: two first calls for the same user
can race, and whichever loses simply fetches what the winner created.

The SDK is imported inside the function, not at module level, so importing
this module (as the tools do) does not import the SDK. That keeps the spec
importable on Python 3.11, where the SDK is not installed.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ...audit import AuditEvent, get_audit_logger, resolve_real_userid
from ...audit.record import OUTCOME_SUCCESS
from ...audit.state import get_cid
from ...servers.agent_memory.constants import (
    AGENT_MEMORY_LOGGER_NAMESPACE,
    DEFAULT_SESSION_ID,
)
from ...utils.constants import STREAMABLE_HTTP_TRANSPORT
from .errors import AgentMemoryUserNotFoundError

if TYPE_CHECKING:
    from agentmemory import AgentMemoryClient, SessionResource, UserResource

logger = logging.getLogger(f"{AGENT_MEMORY_LOGGER_NAMESPACE}.utils.sessions")


def ensure_default_session(
    client: AgentMemoryClient,
    user_id: str,
    *,
    jit_user_creation: bool,
    display_name: str | None = None,
) -> SessionResource:
    """Return the user's session ``"0"``, creating what is missing."""
    user = _ensure_user(
        client,
        user_id,
        jit_user_creation=jit_user_creation,
        display_name=display_name,
    )
    return _ensure_session(user, DEFAULT_SESSION_ID)


def _ensure_user(
    client: AgentMemoryClient,
    user_id: str,
    *,
    jit_user_creation: bool,
    display_name: str | None,
) -> UserResource:
    from agentmemory import ConflictError, NotFoundError  # noqa: PLC0415

    try:
        return client.get_user(user_id)
    except NotFoundError:
        if not jit_user_creation:
            raise AgentMemoryUserNotFoundError(
                f"User {user_id!r} does not exist in Agent Memory, and just-in-time "
                "user creation is off. Ask an administrator to create the user, or "
                "set CB_AGENT_MEMORY_JIT_USER_CREATION=true."
            ) from None

    try:
        user = client.create_user(user_id, name=display_name or user_id)
        logger.info("Created Agent Memory user %r (just-in-time)", user_id)
        _audit_user_provisioned(user_id)
        return user
    except ConflictError:
        # Another call created it between our get and our create.
        return client.get_user(user_id)


def _ensure_session(user: UserResource, session_id: str) -> SessionResource:
    from agentmemory import ConflictError, NotFoundError  # noqa: PLC0415

    try:
        return user.get_session(session_id)
    except NotFoundError:
        pass

    try:
        session = user.create_session(session_id)
        logger.info(
            "Created default session %r for Agent Memory user %r",
            session_id,
            user.user_id,
        )
        return session
    except ConflictError:
        return user.get_session(session_id)


def _audit_user_provisioned(user_id: str) -> None:
    """Record a just-in-time user creation (AM-O3).

    Only for a user this call created: a ``ConflictError`` means another call
    created it, and that call records it. ``user_id`` is in the payload as well
    as in ``real_userid``: with a configured claim other than ``sub`` the two
    can differ, and the Agent Memory id is the one a reviewer looks up there.
    Auditing must never break a call, so any failure here is only logged.
    """
    try:
        audit = get_audit_logger()
        if not audit.active:
            return
        audit.emit_event(
            AuditEvent.USER_PROVISIONED,
            outcome=OUTCOME_SUCCESS,
            # Agent Memory only runs over Streamable HTTP with OAuth.
            real_userid=resolve_real_userid(STREAMABLE_HTTP_TRANSPORT),
            cid=get_cid(),
            service_package="agent_memory",
            backend_user_id=user_id,
        )
    except Exception:
        logger.debug("Could not record the user-provisioned audit event", exc_info=True)
