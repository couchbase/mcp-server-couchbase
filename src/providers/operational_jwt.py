"""Cluster providers that authenticate to Couchbase with a JWT.

* ``JwtOperationalClusterProvider`` — client credentials. The server holds one
  cluster-audienced token for the whole process, so this provider still returns
  a single shared ``Cluster``; what changes is the credential on it, which is
  renewed in place rather than reconnected.
* ``TokenExchangeOperationalClusterProvider`` — token exchange. Each caller's
  MCP OAuth token is exchanged for a cluster token carrying the same subject,
  and each user gets their own ``Cluster`` in this process.
"""

import logging
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from couchbase.auth import JwtAuthenticator
from couchbase.cluster import Cluster
from fastmcp import Context
from fastmcp.server.dependencies import get_access_token

from cb_mcp.cluster_auth import (
    ClusterTokenError,
    ClusterTokenSource,
    LockStripes,
    TokenExchangeSource,
    cluster_username,
)
from cb_mcp.otel.metrics.connection_setup import register_connection_setup
from cb_mcp.servers.operational.constants import OPERATIONAL_LOGGER_NAMESPACE
from cb_mcp.utils.constants import (
    CLUSTER_JWT_CONNECTION_IDLE_TIMEOUT_SECONDS,
    CLUSTER_JWT_CONNECTION_SWEEP_INTERVAL_SECONDS,
    CLUSTER_JWT_EVICTION_MIN_IDLE_SECONDS,
    CLUSTER_JWT_MAX_CONNECTIONS,
)
from cb_mcp.utils.operational.connection import connect_to_couchbase_cluster_with_jwt

logger = logging.getLogger(f"{OPERATIONAL_LOGGER_NAMESPACE}.providers.operational_jwt")


class JwtOperationalClusterProvider:
    """Cluster provider authenticating with a client-credentials JWT.

    Opens one cluster for the life of the server, lazily on the first request,
    so tool discovery and ``--help`` do not require a live Couchbase or a
    reachable authorization server.

    On each request the current token is read from the token source, which
    renews it when it nears expiry. A renewed token is applied to the open
    cluster with ``Cluster.set_authenticator``: for ``JwtAuthenticator`` the SDK
    re-authenticates live over OAUTHBEARER on existing KV connections and uses
    the new bearer for subsequent HTTP requests, so renewal does not cost a
    reconnect.

    There is no fallback credential. If a token cannot be obtained the error
    propagates and the tool call fails.
    """

    def __init__(
        self, settings: Mapping[str, Any], token_source: ClusterTokenSource
    ) -> None:
        self._settings = settings
        self._token_source = token_source
        self._cluster: Cluster | None = None
        self._applied_token: str | None = None
        self._lock = threading.Lock()
        self._setup_duration = register_connection_setup()

    def get_cluster(self, ctx: Context) -> Cluster:
        """Return the shared cluster, connecting or re-authenticating as needed."""
        # The token is read under this provider's lock so that two threads
        # crossing a renewal boundary cannot apply their tokens out of order.
        # ClusterTokenSource never calls back into this provider, so the nested
        # lock cannot deadlock.
        get_cluster_started = time.perf_counter()
        with self._lock:
            token = self._token_source.token()
            if self._cluster is None:
                self._cluster = connect_to_couchbase_cluster_with_jwt(
                    self._settings.get("connection_string"),  # type: ignore[arg-type]
                    token,
                    self._settings.get("ca_cert_path"),
                )
                self._setup_duration.record(time.perf_counter() - get_cluster_started)
                self._applied_token = token
            elif token != self._applied_token:
                self._cluster.set_authenticator(JwtAuthenticator(token))
                self._applied_token = token
                logger.info("Applied renewed cluster token to the open connection")
            return self._cluster

    def rest_auth(self) -> dict[str, Any]:
        """httpx keyword arguments for a direct REST call to the cluster.

        The optional provider capability ``cb_mcp.utils.operational.rest_auth``
        looks for. Reads the token through the source on every call so a
        renewal is picked up immediately.
        """
        return {"headers": {"Authorization": f"Bearer {self._token_source.token()}"}}

    def on_cluster_auth_rejected(self) -> bool:
        """The cluster refused the cached token: drop it so the next call
        fetches a fresh one. See ``cb_mcp.utils.cluster_auth_retry``."""
        self._token_source.invalidate()
        return True

    def audit_cluster_userid(self) -> str | None:
        """The Couchbase user every call runs as: the service account named in
        the current token. ``None`` before the first token. Never fetches one.
        See ``cb_mcp.audit.middleware.AUDIT_CLUSTER_USERID_CAPABILITY``."""
        return cluster_username(self._token_source.current_token())

    def close(self) -> None:
        """Close the cluster connection and the token source."""
        cluster = self._cluster
        if cluster is not None:
            cluster.close()
            self._cluster = None
            self._applied_token = None
        self._token_source.close()

    def get_configuration(self, ctx: Context) -> Mapping[str, Any]:
        """Return credential-related configuration. Never includes secrets."""
        s = self._settings
        return {
            "connection_string": s.get("connection_string", "Not set"),
            "cluster_auth_mode": "jwt_client_credentials",
            "cluster_jwt_token_url": s.get("cluster_jwt_token_url", "Not set"),
            "cluster_jwt_client_id": s.get("cluster_jwt_client_id", "Not set"),
            "cluster_jwt_audience": s.get("cluster_jwt_audience", "Not set"),
            "cluster_jwt_client_secret_configured": bool(
                s.get("cluster_jwt_client_secret")
            ),
            "ca_cert_path_configured": bool(s.get("ca_cert_path")),
        }

    def is_connected(self, ctx: Context) -> bool:
        """True if a cluster is currently open.

        Reflects cache state at the moment of the call; a tool mid-connect is
        not yet reflected here.
        """
        return self._cluster is not None


#: A connection's authorization context: subject, OAuth client (``azp``) and
#: granted scopes of the JWT1 behind it. The authorization server may issue a
#: different JWT2 for a different client or scope set, so calls in different
#: contexts never share a connection (whose authenticator is swapped per
#: call); a refreshed JWT1 in the same context keeps reusing it.
_ConnKey = tuple[str, str, tuple[str, ...]]


@dataclass
class _UserCluster:
    cluster: Cluster
    applied_token: str
    last_used: float  # wall clock (Unix seconds) of the last call that used it


class TokenExchangeOperationalClusterProvider:
    """Cluster provider that reaches Couchbase as the calling end user.

    For each tool call it takes the caller's validated MCP OAuth token (JWT1),
    exchanges it for a cluster token (JWT2) through the token-exchange source,
    and returns a cluster connection authenticated as that user. Connections
    are cached per authorization context (subject, OAuth client and scopes,
    see ``_ConnKey``): one ``Cluster`` per user and context, renewed in place
    with ``set_authenticator`` when its JWT2 changes.

    The provider adds nothing to JWT2 and decides nothing about access: the
    cluster resolves the subject (without JIT) or its groups/roles claims (with
    JIT) and enforces its own RBAC.

    There is no fallback identity. A call with no authenticated user, or whose
    exchange fails, raises.

    Per-user connections are bounded, without a background thread: on an
    incoming call (at most once per sweep interval, and always when a new user
    arrives) connections unused for longer than the idle timeout are closed,
    and if a new user would exceed the connection cap the least recently used
    connection is closed. "Used" means handed to a tool; the provider is not
    told when the tool finishes, so the cap only evicts connections unused
    for at least ``CLUSTER_JWT_EVICTION_MIN_IDLE_SECONDS`` and otherwise lets
    the count exceed the cap rather than close one that may be mid-query. A
    closed user's next call simply exchanges and connects again.
    """

    def __init__(
        self,
        settings: Mapping[str, Any],
        exchanger: TokenExchangeSource,
        *,
        idle_timeout: float = CLUSTER_JWT_CONNECTION_IDLE_TIMEOUT_SECONDS,
        max_connections: int = CLUSTER_JWT_MAX_CONNECTIONS,
    ) -> None:
        """``idle_timeout`` (seconds) and ``max_connections`` bound the
        per-user connections; 0 disables either. Fixed by the constants in
        production, not configurable."""
        self._settings = settings
        self._exchanger = exchanger
        self._clusters: dict[_ConnKey, _UserCluster] = {}
        self._locks = LockStripes()
        self._guard = threading.Lock()
        self._idle_timeout = idle_timeout
        self._max_connections = max_connections
        self._last_sweep = 0.0
        self._setup_duration = register_connection_setup()

    def get_cluster(self, ctx: Context) -> Cluster:
        """Return the caller's cluster, connecting or re-authenticating as needed.

        JWT2 is fetched while holding the user's lock, and applied under the
        same lock. Fetching it first would let a call that paused after
        fetching apply its older token over a newer one another call had just
        applied.
        """
        get_cluster_started = time.perf_counter()
        access, subject, key = self._caller()
        now = time.time()
        self._sweep(now, caller=key)
        with self._lock_for(key):
            token = self._jwt2(access, subject)
            entry = self._clusters.get(key)
            if entry is None:
                cluster = connect_to_couchbase_cluster_with_jwt(
                    self._settings.get("connection_string"),  # type: ignore[arg-type]
                    token,
                    self._settings.get("ca_cert_path"),
                )
                self._setup_duration.record(time.perf_counter() - get_cluster_started)
                with self._guard:
                    self._clusters[key] = _UserCluster(cluster, token, now)
                logger.info("Opened cluster connection for subject=%s", subject)
                return cluster
            entry.last_used = now
            if token != entry.applied_token:
                entry.cluster.set_authenticator(JwtAuthenticator(token))
                entry.applied_token = token
                logger.info(
                    "Applied renewed cluster token for subject=%s to its open "
                    "connection",
                    subject,
                )
            return entry.cluster

    def rest_auth(self) -> dict[str, Any]:
        """httpx keyword arguments for a direct REST call, as the calling user."""
        access, subject, key = self._caller()
        token = self._jwt2(access, subject)
        with self._guard:
            entry = self._clusters.get(key)
            if entry is not None:
                entry.last_used = time.time()
        return {"headers": {"Authorization": f"Bearer {token}"}}

    # --- bounding per-user connections -------------------------------------

    def _sweep(self, now: float, caller: _ConnKey) -> None:
        """Close idle connections and enforce the cap. Never touches ``caller``.

        Cheap when there is nothing to do: runs at most once per sweep
        interval, except that a new user arriving at the cap is always checked.
        """
        if not self._idle_timeout and not self._max_connections:
            return
        with self._guard:
            arriving = caller not in self._clusters
            at_cap = bool(self._max_connections) and (
                len(self._clusters) + arriving > self._max_connections
            )
            due = (
                now - self._last_sweep >= CLUSTER_JWT_CONNECTION_SWEEP_INTERVAL_SECONDS
            )
            if not (due or (arriving and at_cap)):
                return
            if due:
                self._last_sweep = now
            others = [
                (subject, entry.last_used)
                for subject, entry in self._clusters.items()
                if subject != caller
            ]
            open_after = len(self._clusters) + arriving

        victims: list[tuple[_ConnKey, float, str]] = []
        if self._idle_timeout:
            for subject, last_used in others:
                if now - last_used > self._idle_timeout:
                    victims.append((subject, last_used, "idle"))
        if self._max_connections:
            remaining = open_after - len(victims)
            chosen = {subject for subject, _, _ in victims}
            lru = sorted(
                (item for item in others if item[0] not in chosen),
                key=lambda item: item[1],
            )
            for subject, last_used in lru:
                if remaining <= self._max_connections:
                    break
                if now - last_used < CLUSTER_JWT_EVICTION_MIN_IDLE_SECONDS:
                    break  # sorted oldest first: the rest are more recent still
                victims.append((subject, last_used, "cap"))
                remaining -= 1
            if remaining > self._max_connections:
                logger.warning(
                    "%d per-user cluster connections open, above the cap of %d: "
                    "every other connection was used in the last %ds and may be "
                    "serving a call, so none was closed",
                    remaining,
                    self._max_connections,
                    CLUSTER_JWT_EVICTION_MIN_IDLE_SECONDS,
                )

        for subject, last_used, reason in victims:
            self._close_if_unused(subject, last_used, now, reason)

    def _close_if_unused(
        self, key: _ConnKey, seen_last_used: float, now: float, reason: str
    ) -> None:
        """Close ``key``'s connection unless it was used since it was picked.

        Takes the user's lock without waiting: if a call for that user holds
        it, the user is active and the connection is left alone.
        """
        lock = self._lock_for(key)
        if not lock.acquire(blocking=False):
            return
        try:
            with self._guard:
                entry = self._clusters.get(key)
                if entry is None or entry.last_used != seen_last_used:
                    return
                del self._clusters[key]
        finally:
            lock.release()
        try:
            entry.cluster.close()
        except Exception:
            logger.warning("Error closing a per-user cluster connection", exc_info=True)
        logger.info(
            "Closed cluster connection for subject=%s (%s; unused for %ds)",
            key[0],
            "idle timeout" if reason == "idle" else "connection cap",
            int(now - seen_last_used),
        )

    def _caller(self) -> tuple[Any, str, _ConnKey]:
        """``(access token, subject, connection key)`` for the current request.

        Reads the validated JWT1 only; no network call.
        """
        access = get_access_token()
        if access is None:
            raise ClusterTokenError(
                "Cluster token exchange needs an authenticated MCP request, and "
                "this call carried no OAuth access token."
            )
        subject = (access.claims or {}).get("sub")
        if not isinstance(subject, str) or not subject:
            raise ClusterTokenError(
                "The caller's OAuth access token has no 'sub' claim, so there is "
                "no user identity to exchange for a cluster token."
            )
        return access, subject, _connection_key(access, subject)

    def _jwt2(self, access: Any, subject: str) -> str:
        """The caller's JWT2, from the exchanger's cache or a new exchange."""
        return self._exchanger.token_for(
            access.token, subject, subject_expires_at=access.expires_at
        )

    def on_cluster_auth_rejected(self) -> bool:
        """The cluster refused the caller's JWT2: drop it so the next call
        exchanges again. Only that caller's token is discarded. See
        ``cb_mcp.utils.cluster_auth_retry``."""
        access = get_access_token()
        subject = (access.claims or {}).get("sub") if access is not None else None
        if not isinstance(subject, str) or not subject:
            return False
        self._exchanger.invalidate(subject, access.token)
        return True

    def audit_cluster_userid(self) -> str | None:
        """The Couchbase user the current caller runs as, from the JWT2 cached
        for their JWT1. ``None`` when the call never got that far (no caller,
        or the exchange failed). Never exchanges. See
        ``cb_mcp.audit.middleware.AUDIT_CLUSTER_USERID_CAPABILITY``."""
        access = get_access_token()
        subject = (access.claims or {}).get("sub") if access is not None else None
        if not isinstance(subject, str) or not subject:
            return None
        return cluster_username(self._exchanger.cached_token_for(access.token, subject))

    def _lock_for(self, key: _ConnKey) -> threading.Lock:
        return self._locks(key)

    def close(self) -> None:
        """Close every user's cluster connection and the exchange client."""
        with self._guard:
            entries = list(self._clusters.values())
            self._clusters.clear()
        for entry in entries:
            try:
                entry.cluster.close()
            except Exception:
                logger.warning(
                    "Error closing a per-user cluster connection", exc_info=True
                )
        self._exchanger.close()

    def get_configuration(self, ctx: Context) -> Mapping[str, Any]:
        """Return credential-related configuration. Never includes secrets."""
        s = self._settings
        return {
            "connection_string": s.get("connection_string", "Not set"),
            "cluster_auth_mode": "jwt_token_exchange",
            "cluster_jwt_token_url": s.get("cluster_jwt_token_url", "Not set"),
            "cluster_jwt_client_id": s.get("cluster_jwt_client_id", "Not set"),
            "cluster_jwt_audience": s.get("cluster_jwt_audience", "Not set"),
            "cluster_jwt_client_secret_configured": bool(
                s.get("cluster_jwt_client_secret")
            ),
            "ca_cert_path_configured": bool(s.get("ca_cert_path")),
            "cluster_connections_open": len(self._clusters),
            "cluster_connection_idle_timeout_seconds": self._idle_timeout,
            "cluster_max_connections": self._max_connections,
        }

    def is_connected(self, ctx: Context) -> bool:
        """True if any user's cluster connection is open in this process."""
        return bool(self._clusters)


def _connection_key(access: Any, subject: str) -> _ConnKey:
    """The authorization context of a validated JWT1. See ``_ConnKey``."""
    claims = access.claims or {}
    client = claims.get("azp") or getattr(access, "client_id", None) or ""
    scopes = getattr(access, "scopes", None)
    if not scopes:
        raw = claims.get("scope") or claims.get("scp") or ()
        scopes = raw.split() if isinstance(raw, str) else list(raw)
    return (subject, str(client), tuple(sorted({str(s) for s in scopes})))
