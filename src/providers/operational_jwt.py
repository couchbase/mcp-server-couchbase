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
    TokenExchangeSource,
)
from cb_mcp.servers.operational.constants import OPERATIONAL_LOGGER_NAMESPACE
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

    def get_cluster(self, ctx: Context) -> Cluster:
        """Return the shared cluster, connecting or re-authenticating as needed."""
        # The token is read under this provider's lock so that two threads
        # crossing a renewal boundary cannot apply their tokens out of order.
        # ClusterTokenSource never calls back into this provider, so the nested
        # lock cannot deadlock.
        with self._lock:
            token = self._token_source.token()
            if self._cluster is None:
                self._cluster = connect_to_couchbase_cluster_with_jwt(
                    self._settings.get("connection_string"),  # type: ignore[arg-type]
                    token,
                    self._settings.get("ca_cert_path"),
                )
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


@dataclass
class _UserCluster:
    cluster: Cluster
    applied_token: str


class TokenExchangeOperationalClusterProvider:
    """Cluster provider that reaches Couchbase as the calling end user.

    For each tool call it takes the caller's validated MCP OAuth token (JWT1),
    exchanges it for a cluster token (JWT2) through the token-exchange source,
    and returns a cluster connection authenticated as that user. Connections
    are cached per subject in this process: one ``Cluster`` per user, renewed
    in place with ``set_authenticator`` when the user's JWT2 changes.

    The provider adds nothing to JWT2 and decides nothing about access: the
    cluster resolves the subject (without JIT) or its groups/roles claims (with
    JIT) and enforces its own RBAC.

    There is no fallback identity. A call with no authenticated user, or whose
    exchange fails, raises.
    """

    def __init__(
        self, settings: Mapping[str, Any], exchanger: TokenExchangeSource
    ) -> None:
        self._settings = settings
        self._exchanger = exchanger
        self._clusters: dict[str, _UserCluster] = {}
        self._subject_locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def get_cluster(self, ctx: Context) -> Cluster:
        """Return the caller's cluster, connecting or re-authenticating as needed."""
        subject, token = self._cluster_token()
        with self._lock_for(subject):
            entry = self._clusters.get(subject)
            if entry is None:
                cluster = connect_to_couchbase_cluster_with_jwt(
                    self._settings.get("connection_string"),  # type: ignore[arg-type]
                    token,
                    self._settings.get("ca_cert_path"),
                )
                with self._guard:
                    self._clusters[subject] = _UserCluster(cluster, token)
                logger.info("Opened cluster connection for subject=%s", subject)
                return cluster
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
        _, token = self._cluster_token()
        return {"headers": {"Authorization": f"Bearer {token}"}}

    def _cluster_token(self) -> tuple[str, str]:
        """``(subject, JWT2)`` for the user behind the current request."""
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
        token = self._exchanger.token_for(
            access.token, subject, subject_expires_at=access.expires_at
        )
        return subject, token

    def on_cluster_auth_rejected(self) -> bool:
        """The cluster refused the caller's JWT2: drop it so the next call
        exchanges again. Only that caller's token is discarded. See
        ``cb_mcp.utils.cluster_auth_retry``."""
        access = get_access_token()
        subject = (access.claims or {}).get("sub") if access is not None else None
        if not isinstance(subject, str) or not subject:
            return False
        self._exchanger.invalidate(subject)
        return True

    def _lock_for(self, subject: str) -> threading.Lock:
        with self._guard:
            lock = self._subject_locks.get(subject)
            if lock is None:
                lock = self._subject_locks[subject] = threading.Lock()
            return lock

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
        }

    def is_connected(self, ctx: Context) -> bool:
        """True if any user's cluster connection is open in this process."""
        return bool(self._clusters)
