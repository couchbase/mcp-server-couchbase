"""How a direct REST call to the cluster authenticates.

A handful of operational tools reach the Management, Query and Index services
over HTTP rather than through the SDK. Those calls carried the static
username and password inline, which made them the one path that could not
follow the server's configured cluster identity.

This module resolves that per call, from the active provider:

* static credentials  ->  ``{"auth": (username, password)}``
* client certificate  ->  ``{}`` (the certificate is presented in the TLS
  handshake, from the context ``rest_client_tls`` builds)
* cluster JWT         ->  ``{"headers": {"Authorization": "Bearer <token>"}}``

Resolved per call rather than once at startup because a JWT is renewed during
the life of the process, so a value cached by a caller would go stale.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastmcp import Context

from ...cluster_auth import ClusterTokenError
from ..context import get_cluster_provider
from .connection_string import uses_client_cert

#: Optional provider capability. A provider that authenticates the cluster hop
#: with something other than a username and password implements this to say
#: how its REST calls should be authenticated. Looked up by name rather than by
#: provider type: ``ClusterProvider`` is not ``runtime_checkable`` (see
#: ``core/contracts.py``), and a capability check reads better here than a
#: branch on which provider the host happened to build.
REST_AUTH_CAPABILITY = "rest_auth"


def rest_auth(ctx: Context, settings: Mapping[str, Any]) -> dict[str, Any]:
    """Return the httpx keyword arguments that authenticate a cluster REST call.

    ``settings`` is passed in rather than read from ``ctx`` so that one tool
    call reads it once, and so the caller's own settings are what decide the
    mode.

    The mode is read from ``settings``, not inferred from whether the provider
    happens to offer a token: in cluster-JWT mode a provider that cannot supply
    one is an error, never a reason to fall back to static credentials and
    reach the cluster as a different identity.

    Raises:
        ClusterTokenError: in cluster-JWT mode, when no valid token can be
            obtained, or when the active provider cannot supply one.
    """
    if not settings.get("cluster_jwt_enabled"):
        return static_rest_auth(settings)

    provider = get_cluster_provider(ctx)
    supply = getattr(provider, REST_AUTH_CAPABILITY, None)
    if supply is None:
        raise ClusterTokenError(
            "Cluster JWT authentication is enabled but the active cluster "
            f"provider ({type(provider).__name__}) cannot supply a bearer "
            "token for REST calls."
        )
    return supply()


def static_rest_auth(settings: Mapping[str, Any]) -> dict[str, Any]:
    """The non-JWT form, for callers that already hold ``settings``.

    A client certificate wins over a username/password, as for the SDK
    connection; it authenticates in the TLS handshake, so no httpx argument
    is needed.
    """
    if uses_client_cert(settings):
        return {}
    return {"auth": (settings["username"], settings["password"])}
