"""Cluster provider that authenticates to Couchbase with a JWT.

The client-credentials counterpart to ``OperationalClusterProvider``. The
server holds one cluster-audienced token for the whole process, so this
provider still returns a single shared ``Cluster`` — what changes is the
credential on it, which is renewed in place rather than reconnected.
"""

import logging
import threading
from collections.abc import Mapping
from typing import Any

from couchbase.auth import JwtAuthenticator
from couchbase.cluster import Cluster
from fastmcp import Context

from cb_mcp.cluster_auth import ClusterTokenSource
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
