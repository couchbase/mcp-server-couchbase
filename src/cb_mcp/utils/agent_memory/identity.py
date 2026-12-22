"""Who is calling: the Agent Memory user for the current request.

The user always comes from the caller's validated OAuth access token, never
from a tool argument (AM-F3). That is what stops a caller, or a model that
hallucinates an id, from reading or writing someone else's memory (AM-S2):
Agent Memory itself does not check that the user_id in a request belongs to
the credential that sent it.

SDK-free, so it can be tested without the Agent Memory SDK installed.
"""

from typing import Any

from fastmcp.server.dependencies import get_access_token

from .errors import MissingCallerIdentityError


def current_user_id(claim: str) -> str:
    """The value of ``claim`` in the current request's access token.

    Raises ``MissingCallerIdentityError`` when there is no token (stdio, or
    HTTP with OAuth off) or the claim is missing or not a non-empty string.
    """
    claims = current_claims()
    value = claims.get(claim)
    if not isinstance(value, str) or not value.strip():
        raise MissingCallerIdentityError(
            f"The caller's OAuth access token has no {claim!r} claim, so there is "
            "no user to scope Agent Memory to. Check CB_AGENT_MEMORY_USER_CLAIM."
        )
    return value


def current_claims() -> dict[str, Any]:
    """All claims of the current request's access token.

    Raises ``MissingCallerIdentityError`` when the request is not authenticated.
    """
    try:
        token = get_access_token()
    except Exception:  # no request context at all, e.g. outside FastMCP
        token = None
    if token is None:
        raise MissingCallerIdentityError(
            "This tool needs an authenticated caller. Run the server with "
            "--transport http and OAuth configured (CB_MCP_OAUTH_JWT_*)."
        )
    return dict(token.claims or {})
