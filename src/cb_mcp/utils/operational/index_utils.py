"""
Utility functions for index operations.

This module contains helper functions for working with Couchbase indexes.
"""

import json
import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from urllib.parse import quote
from weakref import WeakKeyDictionary

import httpx
from couchbase.diagnostics import ServiceType
from couchbase.options import PingOptions

from ...servers.operational.constants import OPERATIONAL_LOGGER_NAMESPACE
from .connection_string import (
    extract_hosts_from_connection_string,
    rest_client_auth,
)
from .constants import (
    ENDPOINT_PING_TIMEOUT_SECONDS,
    INDEX_REST_PORT_PLAIN,
    INDEX_REST_PORT_TLS,
    MANAGEMENT_REST_PORT_PLAIN,
    MANAGEMENT_REST_PORT_TLS,
    NODE_SERVICES_TIMEOUT_SECONDS,
)

logger = logging.getLogger(f"{OPERATIONAL_LOGGER_NAMESPACE}.utils.index_utils")


def validate_filter_params(
    bucket_name: str | None,
    scope_name: str | None,
    collection_name: str | None,
    index_name: str | None = None,
) -> None:
    """Validate that filter parameters are provided in the correct hierarchy."""
    if scope_name and not bucket_name:
        raise ValueError("bucket_name is required when filtering by scope_name")
    if collection_name and (not bucket_name or not scope_name):
        raise ValueError(
            "bucket_name and scope_name are required when filtering by collection_name"
        )
    if index_name and (not bucket_name or not scope_name or not collection_name):
        raise ValueError(
            "bucket_name, scope_name, and collection_name are required when filtering by index_name"
        )


def clean_index_definition(definition: Any) -> str:
    """Clean up index definition string by removing quotes and escape characters."""
    if isinstance(definition, str) and definition:
        return definition.strip('"').replace('\\"', '"')
    return ""


def classify_vector_index(
    index_key: list[Any] | None, definition: str | None
) -> tuple[bool, str | None]:
    """Classify a ``system:indexes`` row as vector or not, and if vector, as
    "hyperscale" or "composite" -- with zero extra round trips, unlike the
    REST-only path's getIndexStatus fields.

    ``index_key`` alone is NOT enough to distinguish Hyperscale from
    Composite: a Composite Vector Index created with zero scalar keys has
    exactly one entry (the vector key alone), identical in shape to a
    Hyperscale index's ``index_key`` -- confirmed live against Couchbase
    Server 8.0.1. The reliable signal is ``definition``'s leading keyword
    instead: a Hyperscale index is always created via the dedicated
    ``CREATE VECTOR INDEX ...`` statement, a Composite index always via
    ``CREATE INDEX ... VECTOR ... USING GSI`` -- which statement form was
    used is definitionally what selects the type (there is no ``USING
    HYPERSCALE`` clause), so this holds for every case, not just the common
    one. (Couchbase reformats some casing when it echoes the definition back
    -- e.g. ``ON`` becomes lowercase ``on`` -- so the check is
    case-insensitive.)

    Returns ``(is_vector, vector_type)`` -- ``vector_type`` is None when not
    a vector index.
    """
    keys = [str(key) for key in (index_key or [])]
    if not any(key.rstrip().upper().endswith("VECTOR") for key in keys):
        return False, None
    is_hyperscale = bool(definition) and definition.strip().lower().startswith(
        "create vector index"
    )
    return True, ("hyperscale" if is_hyperscale else "composite")


def normalize_vector_type(index_type: str | None) -> str:
    """Map the REST getIndexStatus endpoint's ``indexType`` field to
    "hyperscale" or "composite".

    Confirmed against a live Couchbase Server 8.0.1 cluster: a Hyperscale
    Vector Index reports ``indexType="Hyperscale Vector Index"``, while a
    Composite Vector Index reports its storage engine name instead (e.g.
    "plasma") -- the exact same generic value an ordinary scalar GSI index
    would report, with no distinct vector-aware label at all. So "composite"
    never actually appears in this field. By elimination, any confirmed
    vector index (``isVectorIndex`` True) whose ``indexType`` doesn't mention
    "hyperscale" IS a Composite Vector Index -- those are the only two vector
    index shapes in Couchbase 8.0. Callers must only call this once is_vector
    is already known to be True; it never returns "unknown" itself -- that
    outcome belongs to the caller, for when it couldn't reach this field at
    all (e.g. REST unavailable), not for an ambiguous value here.
    """
    if index_type and "hyperscale" in index_type.lower():
        return "hyperscale"
    return "composite"


def _raw_fallback(idx: dict[str, Any], reason: str) -> dict[str, Any]:
    """Build a fallback response when an index row cannot be fully processed.

    Returns the raw index data as-is under ``raw_index_stats`` and a
    ``warning`` field explaining what went wrong.
    """
    logger.warning(
        "Failed to process index data (%s). There's a problem in fetching the "
        "index information. Please report this issue. Returning raw index data "
        "as-is.",
        reason,
    )
    return {
        "warning": (
            f"Failed to process index data: {reason}. Returning raw row "
            "under 'raw_index_stats' — please report this issue."
        ),
        "raw_index_stats": idx,
    }


def _validate_rest_row(idx: dict[str, Any]) -> str | None:
    """Return a warning reason if *idx* from the REST API is missing required fields."""
    if not (idx.get("indexName") or idx.get("name")):
        return "missing 'indexName'/'name' field"
    definition = idx.get("definition")
    if not definition or not isinstance(definition, str):
        return "missing or invalid 'definition' field"
    if not idx.get("status"):
        return "missing 'status' field"
    if not idx.get("bucket"):
        return "missing 'bucket' field"
    if "lastScanTime" not in idx:
        return "missing 'lastScanTime' field"
    return None


def _validate_query_row(idx: dict[str, Any]) -> str | None:
    """Return a warning reason if *idx* from system:indexes is missing required fields."""
    if not idx.get("name"):
        return "missing 'name' field"
    metadata = idx.get("metadata")
    if not isinstance(metadata, dict) or not metadata.get("definition"):
        return "missing or invalid 'metadata.definition' field"
    if not idx.get("state"):
        return "missing 'state' field"
    for field in ("bucket", "scope", "collection"):
        if not idx.get(field):
            return f"missing {field!r} field (LET clause may not have run)"
    if "last_scan_time" not in metadata:
        return "missing 'metadata.last_scan_time' field"
    return None


def process_index_data_from_rest_api(
    idx: dict[str, Any],
) -> dict[str, Any]:
    """Process raw index data from the REST API into formatted index info.

    Args:
        idx: Raw index data from the /getIndexStatus API

    Returns:
        Formatted index info dictionary. If a required field is missing or
        invalid, returns a fallback dict containing ``warning`` and the
        unprocessed raw row under ``raw_index_stats``.
    """
    warning = _validate_rest_row(idx)
    if warning:
        return _raw_fallback(idx, warning)

    name = idx.get("indexName") or idx.get("name")
    raw_definition = idx["definition"]
    is_vector = bool(idx.get("isVectorIndex", False))

    index_info: dict[str, Any] = {
        "name": name,
        "definition": clean_index_definition(raw_definition),
        "status": idx["status"],
        "isPrimary": bool(idx.get("isPrimary", False)),
        "bucket": idx["bucket"],
        "is_vector": is_vector,
    }
    if is_vector:
        # getIndexStatus already reports isVectorIndex/indexType directly --
        # no extra round trip needed on this path.
        index_info["vector_type"] = normalize_vector_type(idx.get("indexType"))

    if "scope" in idx:
        index_info["scope"] = idx["scope"]
    if "collection" in idx:
        index_info["collection"] = idx["collection"]

    if idx["lastScanTime"]:
        index_info["lastScanTime"] = idx["lastScanTime"]

    return index_info


def process_index_data_from_query(
    idx: dict[str, Any],
) -> dict[str, Any]:
    """Process a row from ``system:indexes`` into formatted index info.

    Bucket / scope / collection are normalized in SQL++ by
    ``fetch_indexes_via_query_service`` via a LET clause, so legacy
    bucket-level indexes (only ``keyspace_id`` present) and modern scoped
    indexes (``bucket_id`` + ``scope_id`` + ``keyspace_id``) both arrive
    here with the same enriched shape — no branching needed here.

    Args:
        idx: A single index row from ``system:indexes`` with ``bucket`` /
            ``scope`` / ``collection`` already injected by the LET clause
            in the fetch query.

    Returns:
        Formatted index info dictionary. If a required field is missing or
        invalid, returns a fallback dict containing ``warning`` and the
        unprocessed raw row under ``raw_index_stats``.
    """
    warning = _validate_query_row(idx)
    if warning:
        return _raw_fallback(idx, warning)

    metadata = idx["metadata"]
    is_vector, vector_type = classify_vector_index(
        idx.get("index_key"), metadata["definition"]
    )

    index_info: dict[str, Any] = {
        "name": idx["name"],
        "definition": metadata["definition"],
        "status": idx["state"],
        "bucket": idx["bucket"],
        "scope": idx["scope"],
        "collection": idx["collection"],
        "isPrimary": bool(idx.get("is_primary", False)),
        "lastScanTime": metadata["last_scan_time"],
        "is_vector": is_vector,
    }
    if is_vector:
        index_info["vector_type"] = vector_type
    return index_info


def _build_query_params(
    bucket_name: str | None,
    scope_name: str | None,
    collection_name: str | None,
    index_name: str | None = None,
) -> dict[str, str]:
    """Build query parameters for the index REST API.

    Args:
        bucket_name: Optional bucket name
        scope_name: Optional scope name
        collection_name: Optional collection name
        index_name: Optional index name

    Returns:
        Dictionary of query parameters
    """
    params = {}
    if bucket_name:
        params["bucket"] = bucket_name
    if scope_name:
        params["scope"] = scope_name
    if collection_name:
        params["collection"] = collection_name
    if index_name:
        params["index"] = index_name
    return params


def fetch_indexes_from_rest_api(
    connection_string: str,
    username: str | None,
    password: str | None,
    bucket_name: str | None = None,
    scope_name: str | None = None,
    collection_name: str | None = None,
    index_name: str | None = None,
    ca_cert_path: str | None = None,
    timeout: int = 30,
    client_cert_path: str | None = None,
    client_key_path: str | None = None,
    strict_cert_validation: bool = True,
) -> list[dict[str, Any]]:
    """Fetch indexes from Couchbase Index Service REST API.

    Uses the /getIndexStatus endpoint to retrieve index information.
    This endpoint returns indexes with their definitions directly from the Index Service.

    Args:
        connection_string: Couchbase connection string (may contain multiple hosts)
        username: Username for authentication (unused with a client certificate)
        password: Password for authentication (unused with a client certificate)
        bucket_name: Optional bucket name to filter indexes
        scope_name: Optional scope name to filter indexes
        collection_name: Optional collection name to filter indexes
        index_name: Optional index name to filter indexes
        ca_cert_path: Optional path to CA certificate for SSL verification.
                     If not provided and using Capella, will use Capella root CA.
        timeout: Request timeout in seconds (default: 30)
        client_cert_path: Optional client certificate (mTLS); with
                     client_key_path it is used instead of username/password.
        client_key_path: Optional private key for the client certificate.
        strict_cert_validation: Enforce strict X.509 validation of the server
                     certificate (see ``rest_client_auth``).

    Returns:
        List of index status dictionaries containing name, definition, and other metadata
    """
    # Extract all hosts from connection string, bracketing IPv6 literals for URL use
    hosts = [
        f"[{host}]" if ":" in host else host
        for host in extract_hosts_from_connection_string(connection_string)
    ]

    # Determine protocol and port based on whether TLS is enabled
    is_tls_enabled = connection_string.lower().startswith("couchbases://")
    protocol = "https" if is_tls_enabled else "http"
    port = INDEX_REST_PORT_TLS if is_tls_enabled else INDEX_REST_PORT_PLAIN

    logger.info(
        f"TLS {'enabled' if is_tls_enabled else 'disabled'}, "
        f"using {protocol.upper()} with port {port}"
    )

    # Build query parameters and determine SSL verification
    params = _build_query_params(bucket_name, scope_name, collection_name, index_name)
    verify_ssl, auth = rest_client_auth(
        {
            "connection_string": connection_string,
            "username": username,
            "password": password,
            "ca_cert_path": ca_cert_path,
            "strict_cert_validation": strict_cert_validation,
            "client_cert_path": client_cert_path,
            "client_key_path": client_key_path,
        }
    )

    # Try each host one by one until we get a successful response
    last_error = None
    with httpx.Client(verify=verify_ssl, timeout=timeout) as client:
        for host in hosts:
            try:
                url = f"{protocol}://{host}:{port}/getIndexStatus"
                logger.info(
                    f"Attempting to fetch indexes from: {url} with params: {params}"
                )

                response = client.get(
                    url,
                    params=params,
                    auth=auth,
                )

                response.raise_for_status()
                data = response.json()
                indexes = data.get("status", [])

                logger.info(f"Successfully fetched {len(indexes)} indexes from {host}")
                return indexes

            except httpx.HTTPError as e:
                logger.warning(f"Failed to fetch indexes from {host}: {e}")
                last_error = e
            except Exception as e:
                logger.warning(f"Unexpected error when fetching from {host}: {e}")
                last_error = e

    # If we get here, all hosts failed
    error_msg = f"Failed to fetch indexes from all hosts: {hosts}"
    if last_error:
        error_msg += f". Last error: {last_error}"
    logger.error(error_msg)
    raise RuntimeError(error_msg)


def format_stats_keyspace_part(part: str) -> str:
    """Backtick-quote and URL-encode one keyspace segment for the stats path.

    The result is then percent-encoded so a name containing path characters
    cannot escape ``/api/v1/stats/``. Without this, a ``bucket_name`` of
    ``x/../../../stats`` normalises to ``/api/stats`` and reaches a different
    endpoint than the caller asked for.
    """
    quoted = f"`{part}`" if "." in part else part
    return quote(quoted, safe="`")


def build_stats_path(
    bucket_name: str | None,
    scope_name: str | None,
    collection_name: str | None,
    index_name: str | None,
) -> str:
    """Build the ``/api/v1/stats`` path suffix for the requested granularity.

    Returns ``""`` for the node-wide endpoint, ``/<keyspace>`` for a bucket,
    scope or collection, and ``/<keyspace>/<index>`` for a single index. The
    keyspace accepts a partial path, so ``bucket.scope`` is valid and narrows
    to the indexes in that scope. Callers are expected to have run
    :func:`validate_filter_params` first, so the filters are already known to
    be hierarchically consistent.
    """
    if not bucket_name:
        return ""

    # Each level is appended only if the one above it is present, so a gap in
    # the hierarchy truncates the keyspace rather than silently skipping a level.
    parts = [bucket_name]
    if scope_name:
        parts.append(scope_name)
        if collection_name:
            parts.append(collection_name)
    keyspace = ".".join(format_stats_keyspace_part(p) for p in parts)

    if index_name:
        return f"/{keyspace}/{format_stats_keyspace_part(index_name)}"
    return f"/{keyspace}"


def parse_index_stats_key(key: str) -> dict[str, str]:
    """Split an index stats response key into its keyspace components.

    Keys are colon-joined and come in two shapes — ``bucket:index`` for the
    default scope/collection, and ``bucket:scope:collection:index`` for a
    named keyspace. The index name is always the final segment, so the name is
    taken from the right rather than by a fixed position. Anything unexpected
    is reported as-is under ``name`` so no index is silently dropped.
    """
    parts = key.split(":")
    if len(parts) == 4:
        bucket, scope, collection, name = parts
    elif len(parts) == 2:
        bucket, name = parts
        scope, collection = "_default", "_default"
    else:
        # Unrecognised shape (e.g. a name containing a colon). Keep the raw key
        # rather than guessing at a split that could mislabel the index.
        return {"name": key}

    return {
        "bucket": bucket,
        "scope": scope,
        "collection": collection,
        "name": name,
    }


def _bracket_ipv6(host: str) -> str:
    """Wrap a bare IPv6 literal in brackets so it can be used in a URL."""
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _external_addresses(entry: dict[str, Any]) -> dict[str, Any]:
    """Return a node's ``alternateAddresses.external`` block, or an empty dict."""
    return (entry.get("alternateAddresses") or {}).get("external") or {}


#: ``nodeServices`` per cluster connection, as ``(payload, host that answered)``.
#: Filled on first use and replaced only when a REST call to the cached nodes fails.
#: Keyed by the ``Cluster`` object and held weakly, so an entry lives exactly as
#: long as its connection: a reconnect starts empty, and two clusters that share a
#: connection string never share an entry.
_node_services_cache: WeakKeyDictionary[Any, tuple[dict[str, Any], str]] = (
    WeakKeyDictionary()
)

#: ``nodeServices`` port key per service: (plain, TLS).
_SERVICE_PORT_KEYS = {
    "management": ("mgmt", "mgmtSSL"),
    "query": ("n1ql", "n1qlSSL"),
}


def _sdk_management_ports(cluster: Any) -> list[int]:
    """The management ports the SDK reports reaching, in report order, without repeats.

    Only the ports are used. ``ping`` names each node by the IP it reached it on,
    and an IP fails TLS host-name verification against a certificate issued for
    DNS names, so the host always comes from the connection string instead. What
    ``ping`` knows that the connection string does not is the port: the one it
    carries is a KV port, and a port-mapped or NAT'd cluster serves management
    somewhere other than the standard 8091/18091.
    """
    try:
        report = json.loads(
            cluster.ping(
                PingOptions(
                    service_types=[ServiceType.Management],
                    timeout=timedelta(seconds=ENDPOINT_PING_TIMEOUT_SECONDS),
                )
            ).as_json()
        )
    except Exception as e:
        logger.warning(f"Could not ask the SDK for its management ports: {e}")
        return []

    ports: list[int] = []
    for entry in report.get("services", {}).get("management", []):
        port = str(entry.get("remote", "")).rpartition(":")[2]
        if port.isdigit() and int(port) not in ports:
            ports.append(int(port))
    return ports


def _node_services(
    cluster: Any,
    connection_string: str,
    verify_ssl: Any,
    auth: Any,
    refresh: bool = False,
) -> tuple[dict[str, Any], str]:
    """The cluster's ``/pools/default/nodeServices`` and the host that answered it.

    Any node answers for the whole cluster, and the answer names every node with
    its hostname, ports and services. The answer is cached; ``refresh`` asks again.

    Nodes are asked by name, so TLS verification sees the name on the certificate,
    one after another until one answers:

    1. Each host in the connection string, on the standard management port (8091,
       or 18091 for ``couchbases://``).
    2. Each of those hosts again, on the ports the SDK reports for management, for
       a cluster that is port-mapped or otherwise serves management elsewhere. The
       SDK is only asked once step 1 has failed.
    3. On ``refresh``, the nodes the cached answer names, on the management port it
       gave. The connection string's hosts may be the very nodes that left.

    Raises:
        ValueError: If the connection string names no host.
        RuntimeError: If no node answers.
    """
    cached = _node_services_cache.get(cluster)
    if not refresh and cached:
        return cached

    hosts = extract_hosts_from_connection_string(connection_string)
    if not hosts:
        raise ValueError(f"No hosts found in connection_string: {connection_string!r}")
    is_tls = connection_string.lower().startswith("couchbases://")
    scheme = "https" if is_tls else "http"

    def candidates() -> Iterator[tuple[str, int]]:
        """``(host, management port)`` pairs, in the order they are tried."""
        standard = MANAGEMENT_REST_PORT_TLS if is_tls else MANAGEMENT_REST_PORT_PLAIN
        for host in hosts:
            yield host, standard
        for port in _sdk_management_ports(cluster):
            for host in hosts:
                yield host, port
        if refresh and cached:
            port_key = _SERVICE_PORT_KEYS["management"][is_tls]
            for node in cached[0].get("nodesExt", []):
                if node.get("hostname") and node.get("services", {}).get(port_key):
                    yield node["hostname"], node["services"][port_key]

    errors: dict[str, str] = {}  # host:port -> why it did not answer
    with httpx.Client(
        verify=verify_ssl, timeout=NODE_SERVICES_TIMEOUT_SECONDS
    ) as client:
        for host, port in candidates():
            endpoint = f"{_bracket_ipv6(host)}:{port}"
            if endpoint in errors:
                continue
            try:
                response = client.get(
                    f"{scheme}://{endpoint}/pools/default/nodeServices", auth=auth
                )
                response.raise_for_status()
            except Exception as e:
                logger.warning(f"Could not get nodeServices from {endpoint}: {e}")
                errors[endpoint] = str(e)
                continue
            answer = response.json(), host
            _node_services_cache[cluster] = answer
            return answer

    raise RuntimeError(f"Could not get nodeServices from {', '.join(errors)}: {errors}")


def _endpoints_for_service(
    payload: dict[str, Any], reached_host: str, service: str, is_tls: bool
) -> list[str]:
    """One ``host:port`` for each node that runs *service*, from a ``nodeServices`` payload.

    A node has an internal address and may have an external (alternate) one.
    The external one is used when the cluster was reached on an address it
    advertises externally, as ``_parse_index_nodes`` does. Only one address per
    node, because the query tools report per node and would count it twice.
    """
    port_key = _SERVICE_PORT_KEYS[service][is_tls]
    nodes = payload.get("nodesExt", [])
    use_external = reached_host in {
        _external_addresses(node).get("hostname") for node in nodes
    }

    endpoints: list[str] = []
    for node in nodes:
        internal_port = node.get("services", {}).get(port_key)
        # A node that only knows its own address reports no hostname; the host
        # that answered stands in for it.
        internal_host = node.get("hostname") or reached_host
        internal = (
            f"{_bracket_ipv6(internal_host)}:{internal_port}" if internal_port else None
        )

        external_host = _external_addresses(node).get("hostname")
        external_port = _external_addresses(node).get("ports", {}).get(port_key)
        external = (
            f"{_bracket_ipv6(external_host)}:{external_port}"
            if external_host and external_port
            else None
        )

        address = (external or internal) if use_external else (internal or external)
        if address:
            endpoints.append(address)
    return endpoints


def get_cluster_topology(
    cluster: Any,
    connection_string: str,
    service: str,
    verify_ssl: Any,
    auth: Any,
    one_node: bool = False,
) -> Iterator[list[str]]:
    """Yield the lists of ``host:port`` to try for *service*, at most twice.

    Wrap a REST call in it. For a call any one node can answer, use ``one_node``,
    which makes each list a single node (the first that runs *service*)::

        for endpoints in get_cluster_topology(cluster, cs, "management", verify_ssl, auth, one_node=True):
            host = endpoints[0]
            ...  # call it; return on success
        raise RuntimeError(...)

    Without ``one_node`` each list holds every node that runs *service*, for calls
    that must ask them all (each answers only for itself)::

        for endpoints in get_cluster_topology(cluster, cs, "query", verify_ssl, auth):
            for endpoint in endpoints:
                ...  # collect; break once at least one answered

    * 1st list: the nodes in the cached ``nodeServices`` (fetched now on first use).
    * 2nd list: only produced if the caller comes back for it, which it does when
      the first attempt failed, whatever the failure. The cluster may have changed
      (a node replaced, renamed or moved to other ports), so ``nodeServices`` is
      asked again and its nodes are yielded, even if they are the same as before.
      That is the only retry.

    It yields at least once, so ``endpoints`` can be used after the loop; an empty
    list means no node runs *service*. The endpoints use the nodes' hostnames, so TLS
    verification sees the name on the certificate.

    Raises:
        ValueError: If the connection string names no host.
        RuntimeError: If ``nodeServices`` cannot be had and there are no cached
            nodes to try, so there is nothing for the caller to attempt.
    """
    is_tls = connection_string.lower().startswith("couchbases://")

    def endpoints_of(payload: dict[str, Any], reached_host: str) -> list[str]:
        nodes = _endpoints_for_service(payload, reached_host, service, is_tls)
        return nodes[:1] if one_node else nodes

    first: list[str] = []
    if cluster in _node_services_cache:
        first = endpoints_of(*_node_services_cache[cluster])
        if first:
            yield first

    # On first use this is the first ask, so what comes back is already fresh.
    try:
        payload, reached_host = _node_services(
            cluster, connection_string, verify_ssl, auth, refresh=True
        )
    except Exception as e:
        if not first:
            raise
        # The caller already has failures of its own to report for the nodes it tried.
        logger.warning(f"Could not refresh the cluster's node list: {e}")
        return

    yield endpoints_of(payload, reached_host)


def _parse_index_nodes(
    payload: dict[str, Any],
    scheme: str,
    index_key: str,
    reached_host: str,
) -> list[dict[str, Any]]:
    """Pick the index-service nodes out of a ``nodeServices`` payload.

    ``nodeServices`` reports internal hostnames and carries any externally
    reachable mapping alongside them, ignoring the ``network`` query parameter,
    so the client has to choose between them. Having reached this endpoint at
    *reached_host* is the evidence: if that address is one the cluster
    advertises externally, external addresses work from here. The other form is
    kept as a fallback, since a node may advertise only some services
    externally.

    Nodes with no index service are skipped — they have nothing listening on
    the index port, so querying them would only manufacture failures that look
    like outages.
    """
    advertised_external = {
        _external_addresses(entry).get("hostname")
        for entry in payload.get("nodesExt", [])
    }
    prefer_external = reached_host in advertised_external

    nodes: list[dict[str, Any]] = []
    for entry in payload.get("nodesExt", []):
        services = entry.get("services", {})
        external = _external_addresses(entry)
        external_ports = external.get("ports", {})

        internal_port = services.get(index_key)
        external_port = external_ports.get(index_key)
        if not internal_port and not external_port:
            continue

        # A node that only knows its own address reports no hostname; the host
        # that answered is the right stand-in, since that is how we reached it.
        internal_host = _bracket_ipv6(entry.get("hostname") or reached_host)
        external_host = _bracket_ipv6(external.get("hostname") or "")

        internal_url = (
            f"{scheme}://{internal_host}:{internal_port}/api/v1/stats"
            if internal_port
            else None
        )
        external_url = (
            f"{scheme}://{external_host}:{external_port}/api/v1/stats"
            if external_port and external_host
            else None
        )
        ordered = (
            [external_url, internal_url]
            if prefer_external
            else [internal_url, external_url]
        )

        use_external = prefer_external and external_host
        node_host = external_host if use_external else internal_host
        mgmt_port = (
            external_ports.get("mgmt") if use_external else None
        ) or services.get("mgmt")

        nodes.append(
            {
                "node": f"{node_host}:{mgmt_port}",
                "stats_urls": [url for url in ordered if url],
            }
        )
    return nodes


def discover_index_nodes(
    cluster: Any,
    connection_string: str,
    username: str | None,
    password: str | None,
    ca_cert_path: str | None = None,
    client_cert_path: str | None = None,
    client_key_path: str | None = None,
    strict_cert_validation: bool = True,
    refresh: bool = False,
) -> list[dict[str, Any]]:
    """List the cluster's index-service nodes from the cached ``nodeServices``.

    ``nodeServices`` reports each node's real service ports, so the index port
    is read from the response rather than assumed. ``refresh`` asks the
    cluster again instead of using the cached answer.

    Returns:
        One dict per index node with ``node`` (``host:<management port>``, the
        form ``getIndexStatus`` and the UI use) and ``stats_urls`` (that node's
        Index Service base URLs, most likely reachable first).

    Raises:
        ValueError: If the connection string names no host.
        RuntimeError: If no node answers ``nodeServices``.
    """
    is_tls = connection_string.lower().startswith("couchbases://")
    verify_ssl, auth = rest_client_auth(
        {
            "connection_string": connection_string,
            "username": username,
            "password": password,
            "ca_cert_path": ca_cert_path,
            "strict_cert_validation": strict_cert_validation,
            "client_cert_path": client_cert_path,
            "client_key_path": client_key_path,
        }
    )
    payload, reached_host = _node_services(
        cluster, connection_string, verify_ssl, auth, refresh=refresh
    )
    nodes = _parse_index_nodes(
        payload,
        "https" if is_tls else "http",
        "indexHttps" if is_tls else "indexHttp",
        reached_host,
    )
    logger.info(f"Found {len(nodes)} index node(s) via {reached_host}")
    return nodes


def fetch_index_stats_from_rest_api(
    cluster: Any,
    connection_string: str,
    username: str | None,
    password: str | None,
    bucket_name: str | None = None,
    scope_name: str | None = None,
    collection_name: str | None = None,
    index_name: str | None = None,
    skip_empty: bool = False,
    ca_cert_path: str | None = None,
    timeout: int = 30,
    client_cert_path: str | None = None,
    client_key_path: str | None = None,
    strict_cert_validation: bool = True,
) -> tuple[dict[str, dict[str, Any]], list[str], list[dict[str, str]]]:
    """Fetch per-index statistics from every index node in the cluster.

    ``/api/v1/stats`` is served by an individual indexer and reports only the
    indexes that node holds, so one call never describes the cluster: an index
    on another node is absent with no error, and a partitioned index reports
    only the partitions stored locally. Every index node is therefore queried
    and the results are kept separate, keyed by node.

    Returns:
        ``(per_node, not_hosted, failures)`` — *per_node* maps each node that
        answered to its raw stats body, *not_hosted* names the nodes that
        answered but do not hold the requested keyspace or index, and
        *failures* holds ``{"node", "error"}`` for nodes that could not be
        reached. A node is reported rather than raised on so one unreachable
        indexer does not discard the others' results.

    Raises:
        RuntimeError: If discovery fails, if no index node could be reached, or
            if every node reported the keyspace or index as absent.
    """
    path = build_stats_path(bucket_name, scope_name, collection_name, index_name)
    # Booleans must be rendered lowercase for the Go-based index service.
    params = {"skipEmpty": "true"} if skip_empty else {}
    verify_ssl, auth = rest_client_auth(
        {
            "connection_string": connection_string,
            "username": username,
            "password": password,
            "ca_cert_path": ca_cert_path,
            "strict_cert_validation": strict_cert_validation,
            "client_cert_path": client_cert_path,
            "client_key_path": client_key_path,
        }
    )

    per_node: dict[str, dict[str, Any]] = {}
    not_hosted: list[str] = []
    failures: list[dict[str, str]] = []
    nodes: list[dict[str, Any]] = []
    # The cached node list first; if no node answered, whatever the reason, ask
    # the cluster for its nodes again and try once more.
    for refresh in (False, True):
        nodes = discover_index_nodes(
            cluster,
            connection_string,
            username,
            password,
            ca_cert_path,
            client_cert_path=client_cert_path,
            client_key_path=client_key_path,
            strict_cert_validation=strict_cert_validation,
            refresh=refresh,
        )
        per_node, not_hosted, failures = {}, [], []
        with httpx.Client(verify=verify_ssl, timeout=timeout) as client:
            for node in nodes:
                last_error: Exception | None = None
                absent = False
                for base_url in node["stats_urls"]:
                    url = f"{base_url}{path}"
                    try:
                        logger.info(f"Fetching index stats from: {url}")
                        response = client.get(url, params=params, auth=auth)
                        if response.status_code == httpx.codes.NOT_FOUND:
                            # The server answered: it does not hold this keyspace or
                            # index. That is a definitive reply, not a transport
                            # fault, so stop here — trying this node's other address
                            # could only replace it with a connection error.
                            logger.info(f"Not hosted on {node['node']}: {url}")
                            absent = True
                            last_error = None
                            break
                        response.raise_for_status()
                        per_node[node["node"]] = response.json()
                        last_error = None
                        break
                    except Exception as e:
                        logger.warning(f"Failed to fetch index stats from {url}: {e}")
                        last_error = e
                if absent:
                    not_hosted.append(node["node"])
                elif last_error is not None:
                    failures.append({"node": node["node"], "error": str(last_error)})
        if per_node or not_hosted:
            break

    if not nodes:
        raise RuntimeError(
            "No index-service nodes found in the cluster — nothing to query for "
            "index statistics."
        )

    if not per_node:
        if not_hosted and not failures:
            # Every reachable node denied it, so the name itself is wrong —
            # distinct from the cluster being unreachable.
            raise RuntimeError(
                f"No index node holds {path or 'any index'} — the bucket, scope, "
                f"collection or index name does not exist. Checked: {not_hosted}"
            )
        raise RuntimeError(
            f"Failed to fetch index stats from every index node: {failures}"
        )

    return per_node, not_hosted, failures
