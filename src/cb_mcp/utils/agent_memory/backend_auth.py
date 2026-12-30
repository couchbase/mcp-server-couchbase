"""How this server authenticates to Agent Memory: hop 2 of the PRD's auth table.

The caller's OAuth token (hop 1) says *who* the user is. It is never sent on to
Agent Memory. Hop 2 always uses this server's own service credential, and the
user travels as data (``/users/{user_id}``). Which credential depends on the
backend (PRD, "Authentication, by hop"):

* **Managed** (AM-F8): a Capella API key, sent as the bearer token.
* **Self-managed** (AM-F9): the OAuth client-credentials grant. This server
  asks the identity provider for an access token with its own client id and
  secret, caches it, and renews it shortly before it expires (AM-P2). The
  grant itself is ``cb_mcp.cluster_auth.ClusterTokenSource``, the same code
  the operational server uses for its cluster hop.

The mode is not a separate setting: it follows from which credential the
operator configured, like the cluster-JWT mode does. The rules, checked at
startup so a misconfigured server never starts:

* Nothing configured: allowed. The server starts, and the first tool call
  fails with a clear "not configured" error (as the other servers do when no
  backend is set), so ``--help`` and tool listing still work.
* Both an API key and client credentials: an error. Picking one silently
  would make the server's identity depend on which branch won.
* Some client-credential settings but not all: an error, naming what is
  missing.

SDK-free, so the CLI can import it.
"""

from collections.abc import Mapping
from typing import Any

from ...cluster_auth import ClusterJwtConfig
from ...servers.agent_memory.constants import (
    AUTH_MODE_API_KEY,
    AUTH_MODE_CLIENT_CREDENTIALS,
)

#: The client-credential settings, with the flag and env var an operator sets.
#: All three are required together.
_CLIENT_CREDENTIAL_FIELDS = (
    ("agent_memory_token_url", "--agent-memory-token-url / CB_AGENT_MEMORY_TOKEN_URL"),
    ("agent_memory_client_id", "--agent-memory-client-id / CB_AGENT_MEMORY_CLIENT_ID"),
    (
        "agent_memory_client_secret",
        "--agent-memory-client-secret / CB_AGENT_MEMORY_CLIENT_SECRET",
    ),
)

#: Optional, because identity providers disagree on how a client-credentials
#: request names the API it wants a token for: Auth0 needs ``audience``, Entra
#: ID and Okta need ``scope``, and Keycloak ignores both and sets ``aud`` from
#: an audience mapper. Each is sent only when set. Setting either still counts
#: as configuring client credentials, so a stray one next to an API key is
#: reported rather than ignored.
_OPTIONAL_CLIENT_CREDENTIAL_KEYS = ("agent_memory_audience", "agent_memory_scope")

_API_KEY_FLAG = "--agent-memory-api-key / CB_AGENT_MEMORY_API_KEY"


class AgentMemoryAuthConfigError(Exception):
    """Conflicting or incomplete hop-2 credential settings.

    The CLI layer re-raises it as a ``click.UsageError``.
    """


def resolve_auth_mode(settings: Mapping[str, Any]) -> str | None:
    """Which hop-2 credential the settings configure, or ``None`` for none.

    Raises:
        AgentMemoryAuthConfigError: both modes are configured, or the client
            credentials are only partly configured.
    """
    api_key = settings.get("agent_memory_api_key")
    provided = [key for key, _ in _CLIENT_CREDENTIAL_FIELDS if settings.get(key)]
    started_client_credentials = bool(provided) or any(
        settings.get(key) for key in _OPTIONAL_CLIENT_CREDENTIAL_KEYS
    )

    if api_key and started_client_credentials:
        raise AgentMemoryAuthConfigError(
            "Agent Memory credentials conflict: set either an API key "
            f"({_API_KEY_FLAG}) for managed Agent Memory, or client credentials "
            "(--agent-memory-token-url, --agent-memory-client-id, "
            "--agent-memory-client-secret, optionally --agent-memory-audience "
            "and --agent-memory-scope) for self-managed Agent Memory, not both."
        )
    if api_key:
        return AUTH_MODE_API_KEY
    if not started_client_credentials:
        return None
    missing = [flag for key, flag in _CLIENT_CREDENTIAL_FIELDS if key not in provided]
    if missing:
        raise AgentMemoryAuthConfigError(
            "Incomplete Agent Memory client-credentials configuration. For "
            "self-managed Agent Memory set all of: "
            + ", ".join(flag for _, flag in _CLIENT_CREDENTIAL_FIELDS)
            + f". Missing: {', '.join(missing)}."
        )
    return AUTH_MODE_CLIENT_CREDENTIALS


def client_credentials_config(settings: Mapping[str, Any]) -> ClusterJwtConfig:
    """The grant's coordinates, for ``ClusterTokenSource``.

    Call only when ``resolve_auth_mode`` returned the client-credentials mode.
    ``ClusterJwtConfig`` hides the secret from ``repr``, so it cannot reach a
    log line or a traceback by accident (AM-S4).
    """
    return ClusterJwtConfig(
        token_url=settings["agent_memory_token_url"],
        client_id=settings["agent_memory_client_id"],
        client_secret=settings["agent_memory_client_secret"],
        audience=settings.get("agent_memory_audience") or None,
        scope=settings.get("agent_memory_scope") or None,
    )
