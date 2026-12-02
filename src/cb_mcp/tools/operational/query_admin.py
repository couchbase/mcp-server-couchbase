"""
Tools for N1QL (Query service) admin health and remediation.

These call the Query service's own ``/admin/*`` REST API — distinct from
``query.py``'s SDK-driven SQL++ tools and from ``server.py``'s Management-port
admin tools. Self-managed Couchbase Server only: Capella does not expose this
port.
"""

import logging
from typing import Any
from urllib.parse import quote

import httpx
from fastmcp import Context

from ...servers.operational.constants import OPERATIONAL_LOGGER_NAMESPACE
from ...utils.config import get_settings
from ...utils.operational.connection_string import (
    is_capella_connection,
    rest_client_auth,
    validate_connection_settings,
)
from ...utils.operational.context import get_cluster_connection
from ...utils.operational.index_utils import get_cluster_topology
from ...utils.responses import tool_error, tool_success

logger = logging.getLogger(f"{OPERATIONAL_LOGGER_NAMESPACE}.tools.query_admin")


def get_cluster_query_vitals(ctx: Context, timeout: int = 30) -> dict[str, Any]:
    """Get query-engine health (vitals) from every query-service node.

    Distinguishes "the workload is heavy" from "the query engine itself is
    stressed" — get_cluster_metrics covers node hardware; this covers the N1QL
    service layer specifically: request rate, active/queued request counts,
    memory, GC, service uptime. Use it after get_cluster_metrics/
    get_cluster_health_snapshot show healthy infra but queries are still slow.

    Calls GET /admin/vitals. Self-managed Couchbase Server 7.6+ only (Capella
    is rejected without a REST call); needs at minimum the Read-Only Admin
    (ro_admin) role — verify against your cluster's RBAC before relying on
    this in production, since the N1QL Admin API's exact privilege
    requirements are not fully documented.

    /admin/vitals answers per node, not cluster-wide — each query node only
    describes itself — so every query-service node is queried and the results
    are keyed by node ("host:port").

    Returns {"status": "success", "vitals": {"<host:port>": {...}, ...},
    "unreachable_nodes": [{"node", "error"}]} (the last key omitted when every
    node answered), or {"status": "error", "error": ...} if no query node
    could be reached at all, or the cluster is Capella.
    """
    try:
        settings = get_settings(ctx)
        validate_connection_settings(settings)
        connection_string = settings["connection_string"]
        if is_capella_connection(connection_string):
            raise ValueError(
                "get_cluster_query_vitals is not supported on Capella clusters"
            )

        protocol = (
            "https" if connection_string.lower().startswith("couchbases://") else "http"
        )
        verify_ssl, auth = rest_client_auth(settings)
        for endpoints in get_cluster_topology(
            get_cluster_connection(ctx),
            connection_string,
            "query",
            verify_ssl,
            auth,
        ):
            if not endpoints:
                raise ValueError(
                    f"No query-service endpoints found for connection_string: "
                    f"{connection_string!r}"
                )

            vitals: dict[str, Any] = {}
            unreachable_nodes: list[dict[str, str]] = []
            with httpx.Client(verify=verify_ssl, timeout=timeout) as client:
                for endpoint in endpoints:
                    try:
                        response = client.get(
                            f"{protocol}://{endpoint}/admin/vitals",
                            auth=auth,
                        )
                        response.raise_for_status()
                        vitals[endpoint] = response.json()
                    except Exception as e:
                        logger.warning(
                            f"Failed to fetch query vitals from {endpoint}: {e}"
                        )
                        unreachable_nodes.append({"node": endpoint, "error": str(e)})

            if vitals:
                break
        if not vitals:
            raise RuntimeError(
                f"Failed to reach any query node in {endpoints}: {unreachable_nodes}"
            )

        logger.info(
            f"Retrieved query vitals from {len(vitals)}/{len(endpoints)} query node(s)"
        )
        result: dict[str, Any] = {"status": "success", "vitals": vitals}
        if unreachable_nodes:
            result["unreachable_nodes"] = unreachable_nodes
        return result
    except ValueError as e:
        # Up-front, documented rejections (Capella, no endpoints) — not a
        # system fault, so no traceback noise in the logs.
        logger.warning(f"Rejected get_cluster_query_vitals request: {e}")
        return {
            "status": "error",
            "error": str(e),
            "message": "Failed to get cluster query vitals",
        }
    except Exception as e:
        logger.error(f"Error getting cluster query vitals: {e}", exc_info=True)
        return {
            "status": "error",
            "error": str(e),
            "message": "Failed to get cluster query vitals",
        }


def get_active_queries(ctx: Context, timeout: int = 30) -> dict[str, Any]:
    """Get all queries executing right now, across every query-service node.

    Use this to find a runaway or stuck statement: elapsed time, the
    statement text, the client, and current state. Pair with
    get_cluster_query_vitals to confirm the engine is actually under load
    from what this returns, and pass a result's "requestId" to
    delete_active_query to cancel it.

    Calls GET /admin/active_requests. Self-managed Couchbase Server 7.6+ only
    (Capella is rejected without a REST call); needs at minimum the Read-Only
    Admin (ro_admin) role — verify against your cluster's RBAC before relying
    on this in production.

    /admin/active_requests answers per node — a request only shows up when
    the node running it is asked — so every query-service node is queried and
    the lists are merged into one. Each entry is tagged with a "node" field
    ("host:port" of the query node running it) when the server did not already
    supply one — Couchbase Server 8.5 does not.

    Returns {"status": "success", "active_requests": [...merged...],
    "unreachable_nodes": [{"node", "error"}]} (the last key omitted when every
    node answered), or {"status": "error", "error": ...} if no query node
    could be reached at all, or the cluster is Capella.
    """
    try:
        settings = get_settings(ctx)
        validate_connection_settings(settings)
        connection_string = settings["connection_string"]
        if is_capella_connection(connection_string):
            raise ValueError("get_active_queries is not supported on Capella clusters")

        protocol = (
            "https" if connection_string.lower().startswith("couchbases://") else "http"
        )
        verify_ssl, auth = rest_client_auth(settings)
        for endpoints in get_cluster_topology(
            get_cluster_connection(ctx),
            connection_string,
            "query",
            verify_ssl,
            auth,
        ):
            if not endpoints:
                raise ValueError(
                    f"No query-service endpoints found for connection_string: "
                    f"{connection_string!r}"
                )

            active_requests: list[dict[str, Any]] = []
            unreachable_nodes: list[dict[str, str]] = []
            any_success = False
            with httpx.Client(verify=verify_ssl, timeout=timeout) as client:
                for endpoint in endpoints:
                    try:
                        response = client.get(
                            f"{protocol}://{endpoint}/admin/active_requests",
                            auth=auth,
                        )
                        response.raise_for_status()
                        items = response.json()
                        if not isinstance(items, list):
                            raise ValueError(
                                f"/admin/active_requests on {endpoint} returned "
                                f"{type(items).__name__}, expected a list"
                            )
                        for item in items:
                            item.setdefault("node", endpoint)
                        active_requests.extend(items)
                        any_success = True
                    except Exception as e:
                        logger.warning(
                            f"Failed to fetch active queries from {endpoint}: {e}"
                        )
                        unreachable_nodes.append({"node": endpoint, "error": str(e)})

            if any_success:
                break
        if not any_success:
            raise RuntimeError(
                f"Failed to reach any query node in {endpoints}: {unreachable_nodes}"
            )

        logger.info(
            f"Retrieved {len(active_requests)} active request(s) from "
            f"{len(endpoints) - len(unreachable_nodes)}/{len(endpoints)} query node(s)"
        )
        result: dict[str, Any] = {
            "status": "success",
            "active_requests": active_requests,
        }
        if unreachable_nodes:
            result["unreachable_nodes"] = unreachable_nodes
        return result
    except ValueError as e:
        logger.warning(f"Rejected get_active_queries request: {e}")
        return {
            "status": "error",
            "error": str(e),
            "message": "Failed to get active queries",
        }
    except Exception as e:
        logger.error(f"Error getting active queries: {e}", exc_info=True)
        return {
            "status": "error",
            "error": str(e),
            "message": "Failed to get active queries",
        }


def delete_active_query(
    ctx: Context, request_id: str, timeout: int = 30
) -> dict[str, Any]:
    """Send a cancellation request for an in-flight query by its request ID.

    Calls DELETE /admin/active_requests/{request_id} on every discovered
    query-service node. Self-managed Couchbase Server 7.6+ only (Capella is
    rejected without a REST call); needs the Full Admin or Cluster Admin role.

    Reports delivery, not outcome — the response does not indicate whether
    the query was actually cancelled. Confirm with get_active_queries
    afterward (allow a brief moment for it to take effect).

    Returns {"success": True, "request_id": ..., "nodes": [{"node",
    "http_status", "body"}, ...], "unreachable_nodes": [{"node", "error"}]}
    (last key omitted if every node was reached) once delivered to at least
    one node. Returns {"success": False, "error": ...} if request_id is
    empty, the cluster is Capella, or no query node could be reached.
    """
    try:
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError(
                f"request_id must be a non-empty string, got {request_id!r}"
            )

        settings = get_settings(ctx)
        validate_connection_settings(settings)
        connection_string = settings["connection_string"]
        if is_capella_connection(connection_string):
            raise ValueError("delete_active_query is not supported on Capella clusters")

        protocol = (
            "https" if connection_string.lower().startswith("couchbases://") else "http"
        )
        verify_ssl, auth = rest_client_auth(settings)
        for endpoints in get_cluster_topology(
            get_cluster_connection(ctx),
            connection_string,
            "query",
            verify_ssl,
            auth,
        ):
            if not endpoints:
                raise ValueError(
                    f"No query-service endpoints found for connection_string: "
                    f"{connection_string!r}"
                )

            encoded_id = quote(request_id, safe="")
            nodes: list[dict[str, Any]] = []
            unreachable_nodes: list[dict[str, str]] = []
            with httpx.Client(verify=verify_ssl, timeout=timeout) as client:
                for endpoint in endpoints:
                    try:
                        response = client.delete(
                            f"{protocol}://{endpoint}/admin/active_requests/{encoded_id}",
                            auth=auth,
                        )
                        nodes.append(
                            {
                                "node": endpoint,
                                "http_status": response.status_code,
                                "body": response.text,
                            }
                        )
                    except Exception as e:
                        logger.warning(
                            f"Failed to reach {endpoint} while cancelling "
                            f"{request_id!r}: {e}"
                        )
                        unreachable_nodes.append({"node": endpoint, "error": str(e)})

            if nodes:
                break
        if not nodes:
            raise RuntimeError(
                f"Failed to reach any query node in {endpoints}: {unreachable_nodes}"
            )

        logger.info(
            f"Sent cancellation request for query {request_id!r} to "
            f"{len(nodes)}/{len(endpoints)} query node(s); confirm with "
            f"get_active_queries"
        )
        result = tool_success(request_id=request_id, nodes=nodes)
        if unreachable_nodes:
            result["unreachable_nodes"] = unreachable_nodes
        return result
    except ValueError as e:
        logger.warning(f"Rejected delete_active_query request: {e}")
        return tool_error(e, request_id=request_id)
    except Exception as e:
        logger.error(f"Error cancelling query {request_id!r}: {e}", exc_info=True)
        return tool_error(e, request_id=request_id)
