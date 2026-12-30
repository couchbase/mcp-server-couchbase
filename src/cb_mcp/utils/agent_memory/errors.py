"""Errors the Agent Memory tools raise to the caller.

Each one is a separate class so tests, and later the audit layer, can tell an
identity problem from a configuration problem from a backend failure (AM-O2)
without matching on message text.

``agent_memory_error_message`` turns any failure, ours or the SDK's, into the
short text the client sees.
"""

from ...cluster_auth import ClusterTokenError
from ..responses import error_message


class AgentMemoryToolError(Exception):
    """Base class for every error this server raises on purpose."""


class MissingCallerIdentityError(AgentMemoryToolError):
    """The request carried no OAuth token, or the token lacks the user claim.

    Agent Memory is keyed by user, and the only trusted source of the user is
    the caller's validated token (AM-F3, AM-S2). Without one the call cannot
    proceed, so it fails rather than guessing.
    """


class AgentMemoryUserNotFoundError(AgentMemoryToolError):
    """The caller has no Agent Memory user, and this call may not create one (AM-F7).

    Either JIT user creation is off, or the call is a search on a read-only
    server: only ``add_memory`` creates users, and read-only mode hides it.
    """


class AgentMemoryNotConfiguredError(AgentMemoryToolError):
    """The server was started without an Agent Memory URL or credential."""


#: Shown instead of the SDK's text for connection failures and timeouts. That
#: text embeds the HTTP library's error, which can name the Agent Memory host.
_UNREACHABLE = (
    "could not reach the Agent Memory service. Try again later; if it keeps "
    "failing, ask the server administrator to check it is running."
)

#: Shown when this server cannot get its own access token for self-managed
#: Agent Memory. The token source's own message names the identity provider's
#: URL and this server's client id: useful in the server log, not for callers.
_IDP_UNAVAILABLE = (
    "AgentMemoryTokenError: this server could not get its Agent Memory access "
    "token from the identity provider. Ask the server administrator to check "
    "the CB_AGENT_MEMORY_TOKEN_URL, CLIENT_ID, CLIENT_SECRET, AUDIENCE and "
    "SCOPE settings."
)

#: Appended to a 401/403. The rejected credential is this MCP server's own
#: service credential, not the caller's login, so say so.
_CREDENTIAL_HINT = (
    "Agent Memory rejected this MCP server's service credential. Ask the server "
    "administrator to check CB_AGENT_MEMORY_API_KEY (managed) or the "
    "CB_AGENT_MEMORY_CLIENT_* settings (self-managed), and the role the "
    "credential grants."
)


def agent_memory_error_message(error: Exception | str) -> str:
    """Condense an Agent Memory failure into ``ExceptionName: message``.

    The Agent Memory counterpart of ``kv_error_message``. The full error is
    for the server log; the client gets the exception name and the service's
    own message, which is what an agent needs to decide what to do next.

    * Connection failures and timeouts get a fixed message, because the SDK's
      text includes the HTTP library's error and can name the service host.
    * 401 and 403 say whose credential was rejected (this server's).
    * A failure to get this server's own access token (self-managed) gets a
      fixed message, without the identity provider's URL.
    * Anything that is not an SDK error (our own ``AgentMemoryToolError``s, a
      ``ValueError`` from validation) goes through the shared
      ``error_message`` unchanged, because we wrote those messages for the
      client.

    The SDK is imported here rather than at the top so this module still
    imports where the SDK is not installed (Python 3.11).
    """
    if isinstance(error, ClusterTokenError):
        return _IDP_UNAVAILABLE
    try:
        import agentmemory  # noqa: PLC0415
    except ImportError:
        return error_message(error)

    if not isinstance(error, agentmemory.AgentMemoryError):
        return error_message(error)

    name = type(error).__name__
    if isinstance(error, (agentmemory.ConnectionError, agentmemory.TimeoutError)):
        return error_message(f"{name}: {_UNREACHABLE}")
    detail = error.message or ""
    if isinstance(error, agentmemory.AuthenticationError):  # 401, and 403 below it
        detail = f"{detail}. {_CREDENTIAL_HINT}" if detail else _CREDENTIAL_HINT
    return error_message(f"{name}: {detail}" if detail else name)
