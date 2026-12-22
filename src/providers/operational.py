import logging
import threading
import time
from collections.abc import Mapping
from typing import Any

from couchbase.cluster import Cluster
from fastmcp import Context

from cb_mcp.cluster_auth import (
    ClusterJwtConfig,
    ClusterTokenSource,
    TokenExchangeSource,
)
from cb_mcp.core.contracts import ClusterProvider
from cb_mcp.otel.metrics.connection_setup import register_connection_setup
from cb_mcp.servers.operational.constants import OPERATIONAL_LOGGER_NAMESPACE
from cb_mcp.utils.constants import (
    CLUSTER_JWT_MODE_CLIENT_CREDENTIALS,
    CLUSTER_JWT_MODE_TOKEN_EXCHANGE,
)
from cb_mcp.utils.operational.connection import connect_to_couchbase_cluster

logger = logging.getLogger(f"{OPERATIONAL_LOGGER_NAMESPACE}.providers.operational")


class OperationalClusterProvider:
    """Cluster provider for the standalone host

    Opens a single cluster for the life of the server using the
    connection string, credentials, and cert paths supplied via CLI
    flags or environment variables. The cluster is created lazily on
    first request so that ``--help`` and tool discovery don't require a
    live Couchbase.

    Tool handlers run in FastMCP's thread pool (anyio ``to_thread``),
    so concurrent first calls coalesce on a ``threading.Lock`` rather
    than an ``asyncio.Lock``.
    """

    def __init__(self, settings: Mapping[str, Any]) -> None:
        self._settings = settings
        self._cluster: Cluster | None = None
        self._lock = threading.Lock()
        self._setup_duration = register_connection_setup()

    def get_cluster(
        self, ctx: Context
    ) -> Cluster:  # ctx unused; settings come from init
        """Return the shared cluster, connecting on the first call."""
        if self._cluster is not None:
            return self._cluster
        # Not the fast path above: only the call that opens the connection is timed.
        get_cluster_started = time.perf_counter()
        with self._lock:
            if self._cluster is None:
                self._cluster = self._connect()
                self._setup_duration.record(time.perf_counter() - get_cluster_started)
        return self._cluster

    def _connect(self) -> Cluster:
        """Open a new cluster connection from the init-time settings."""
        try:
            return connect_to_couchbase_cluster(
                self._settings.get("connection_string"),  # type: ignore[arg-type]
                self._settings.get("username"),  # type: ignore[arg-type]
                self._settings.get("password"),  # type: ignore[arg-type]
                self._settings.get("ca_cert_path"),
                self._settings.get("client_cert_path"),
                self._settings.get("client_key_path"),
            )
        except Exception as e:
            logger.error(
                "Failed to connect to Couchbase: %s\n"
                "Verify connection string, and either:\n"
                "- Username/password are correct, or\n"
                "- Client certificate and key exist and match server mapping.\n"
                "If using self-signed or custom CA, set CB_CA_CERT_PATH to the CA file.",
                e,
            )
            raise

    def close(self) -> None:
        """Close the cluster connection and reset internal state."""
        cluster = self._cluster
        if cluster is not None:
            cluster.close()
            self._cluster = None

    def get_configuration(
        self, ctx: Context
    ) -> Mapping[str, Any]:  # ctx unused; settings come from init
        """Return credential-related configuration. Never includes secrets."""
        s = self._settings
        return {
            "connection_string": s.get("connection_string", "Not set"),
            "username": s.get("username", "Not set"),
            "password_configured": bool(s.get("password")),
            "ca_cert_path_configured": bool(s.get("ca_cert_path")),
            "client_cert_path_configured": bool(s.get("client_cert_path")),
            "client_key_path_configured": bool(s.get("client_key_path")),
            # Not a secret, and an operator who turned this security check off
            # must be able to confirm it here. Kept in step with the
            # operational spec's safe_settings_keys, which feeds the startup
            # environment log record.
            "disable_x509_strict": bool(s.get("disable_x509_strict", False)),
        }

    def is_connected(
        self, ctx: Context
    ) -> bool:  # ctx unused; one cluster shared across callers
        """True if a cluster is currently open for this caller.
        Reflects cache state at the moment of the call. Does not wait for
        in-flight connection attempts to settle — concurrent tools that are
        mid-connect will not yet be reflected here. Callers that want a
        definitive answer should connect explicitly via test_cluster_connection.
        """
        return self._cluster is not None


def build_operational_provider(settings: Mapping[str, Any]) -> ClusterProvider:
    """Return the cluster provider the resolved settings call for.

    ``cluster_jwt_enabled`` is set by the CLI layer only after
    ``resolve_cluster_jwt`` has accepted a complete, non-conflicting
    configuration, so no validation is repeated here.
    """
    if not settings.get("cluster_jwt_enabled"):
        return OperationalClusterProvider(settings=settings)

    from providers.operational_jwt import (  # noqa: PLC0415
        JwtOperationalClusterProvider,
        TokenExchangeOperationalClusterProvider,
    )

    mode = settings.get("cluster_jwt_mode") or CLUSTER_JWT_MODE_CLIENT_CREDENTIALS
    config = ClusterJwtConfig(
        token_url=settings["cluster_jwt_token_url"],
        client_id=settings["cluster_jwt_client_id"],
        client_secret=settings["cluster_jwt_client_secret"],
        audience=settings["cluster_jwt_audience"],
        scope=settings.get("cluster_jwt_scope"),
        mode=mode,
    )
    if mode == CLUSTER_JWT_MODE_TOKEN_EXCHANGE:
        logger.info(
            "Authenticating to the cluster as each calling user via token "
            "exchange (client_id=%s, audience=%s)",
            config.client_id,
            config.audience,
        )
        return TokenExchangeOperationalClusterProvider(
            settings=settings, exchanger=TokenExchangeSource(config)
        )

    logger.info(
        "Authenticating to the cluster with a client-credentials JWT "
        "(client_id=%s, audience=%s)",
        config.client_id,
        config.audience,
    )
    return JwtOperationalClusterProvider(
        settings=settings, token_source=ClusterTokenSource(config)
    )
