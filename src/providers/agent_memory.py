"""Provider for the standalone host, Agent Memory server.

Holds the two things that outlive a single tool call:

* one ``AgentMemoryClient`` for the whole server, created on first use. It
  authenticates as this MCP server (a service credential), not as any end
  user: Agent Memory authorizes credentials, and the end user travels as the
  ``user_id`` in each request (PRD, "Authentication, by hop").
* for self-managed Agent Memory, the ``ClusterTokenSource`` that gets this
  server's access token with the client-credentials grant and renews it
  before it expires (AM-F9, AM-P2). The client is given the source's
  ``token`` method rather than a token, and the SDK calls it on every
  request, so a renewed token is picked up without rebuilding the client.
  Managed Agent Memory uses the API key as is (AM-F8).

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

from cb_mcp.cluster_auth import ClusterTokenSource
from cb_mcp.servers.agent_memory.constants import (
    AUDIT_API_KEY_IDENTITY,
    AUTH_MODE_API_KEY,
    DEFAULT_USER_CLAIM,
)
from cb_mcp.utils.agent_memory.backend_auth import (
    client_credentials_config,
    resolve_auth_mode,
)
from cb_mcp.utils.agent_memory.errors import AgentMemoryNotConfiguredError
from cb_mcp.utils.agent_memory.health import check_health
from cb_mcp.utils.agent_memory.sessions import (
    ensure_default_session,
    find_search_session,
)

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
        # Self-managed only: renews this server's own access token.
        self._token_source: ClusterTokenSource | None = None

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
            jit_user_creation=self._jit_user_creation,
            display_name=display_name,
        )

    def search_session(self, user_id: str) -> SessionResource | None:
        return find_search_session(
            self._client(),
            user_id,
            jit_user_creation=self._jit_user_creation,
            read_only_mode=self._read_only_mode,
        )

    def health(self, user_id: str | None) -> dict[str, Any]:
        client = self._client()  # raises AgentMemoryNotConfiguredError
        source = self._token_source
        return check_health(
            client,
            user_id=user_id,
            auth_mode=resolve_auth_mode(self._settings),
            fetch_token=source.token if source is not None else None,
            renew_token=self.renew_backend_token,
            jit_user_creation=self._jit_user_creation,
            read_only_mode=self._read_only_mode,
        )

    @property
    def _read_only_mode(self) -> bool:
        # The server-level flag, which the core puts in every provider's
        # settings. Missing means read-only, the server's own default.
        return bool(self._settings.get("read_only_mode", True))

    @property
    def _jit_user_creation(self) -> bool:
        return bool(self._settings.get("agent_memory_jit_user_creation", False))

    def audit_cluster_userid(self) -> str | None:
        """The hop-2 identity every call runs as, for the audit ``cb_userid``.

        The counterpart of the operational server's cluster user: the client
        id for client credentials (self-managed), or the fixed label
        ``"api-key"`` for an API key (managed), never the key itself. ``None``
        when no credential is configured. Reads settings only: no network call,
        never raises. See ``cb_mcp.audit.middleware.AUDIT_CLUSTER_USERID_CAPABILITY``.
        """
        try:
            mode = resolve_auth_mode(self._settings)
        except Exception:
            return None
        if mode == AUTH_MODE_API_KEY:
            return AUDIT_API_KEY_IDENTITY
        if mode is None:
            return None
        return self._settings.get("agent_memory_client_id") or None

    def renew_backend_token(self) -> bool:
        """Drop the cached client-credentials token so the next request gets a new one.

        For when Agent Memory rejects a token this server still thought was
        valid (revoked, or the clocks disagree). Returns ``False`` when there
        is nothing to renew: an API key cannot be refreshed, so retrying would
        only fail the same way.
        """
        if self._token_source is None:
            return False
        self._token_source.invalidate()
        return True

    # --- ProviderLifecycle ---------------------------------------------------

    def close(self) -> None:
        """Close the HTTP client and the token source."""
        with self._lock:
            client, self._client_instance = self._client_instance, None
            source, self._token_source = self._token_source, None
        if client is not None:
            client.close()
        if source is not None:
            source.close()

    def get_configuration(
        self, ctx: Context
    ) -> Mapping[str, Any]:  # ctx unused; settings come from init
        """Return this server's backend configuration. Never includes secrets."""
        s = self._settings
        return {
            "agent_memory_url": s.get("agent_memory_url") or "Not set",
            "agent_memory_auth_mode": resolve_auth_mode(s) or "Not set",
            "agent_memory_api_key_configured": bool(s.get("agent_memory_api_key")),
            "agent_memory_token_url": s.get("agent_memory_token_url") or "Not set",
            "agent_memory_client_id": s.get("agent_memory_client_id") or "Not set",
            "agent_memory_client_secret_configured": bool(
                s.get("agent_memory_client_secret")
            ),
            "agent_memory_audience": s.get("agent_memory_audience") or "Not set",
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
        """Build the client with this server's hop-2 credential.

        Caller holds ``self._lock``. Startup has already rejected conflicting
        or half-set credentials, so only "nothing configured" is left to
        report here.
        """
        from agentmemory import AgentMemoryClient  # noqa: PLC0415

        url = self._settings.get("agent_memory_url")
        if not url:
            raise AgentMemoryNotConfiguredError(
                "No Agent Memory endpoint configured. Set CB_AGENT_MEMORY_URL."
            )
        mode = resolve_auth_mode(self._settings)
        if mode is None:
            # Checked here, not left to the SDK: given no token, the SDK falls
            # back to the AGENTMEMORY_JWT_TOKEN environment variable, which
            # would let a stray credential in the environment be used instead
            # of failing closed.
            raise AgentMemoryNotConfiguredError(
                "No Agent Memory credential configured. For managed Agent Memory "
                "set CB_AGENT_MEMORY_API_KEY; for self-managed set "
                "CB_AGENT_MEMORY_TOKEN_URL, CB_AGENT_MEMORY_CLIENT_ID and "
                "CB_AGENT_MEMORY_CLIENT_SECRET."
            )
        if mode == AUTH_MODE_API_KEY:
            return AgentMemoryClient(
                base_url=url, token=self._settings["agent_memory_api_key"]
            )
        self._token_source = ClusterTokenSource(
            client_credentials_config(self._settings)
        )
        # The method, not a token: the SDK calls it on every request, and it
        # returns the cached token until shortly before expiry (AM-P2).
        return AgentMemoryClient(base_url=url, token=self._token_source.token)
