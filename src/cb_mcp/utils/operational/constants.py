"""Couchbase Server protocol constants used by this server's helpers.

These are facts about the *product* — which TCP port a service answers REST
calls on — rather than anything an operator configures or another server
could reuse. They lived in ``cb_mcp.utils.constants`` when there was only
one server and "shared" and "Couchbase" meant the same thing; with a second
server they are just noise in a module every server imports.

Kept here rather than in ``servers/operational/constants.py`` so the
dependency only ever points ``tools/operational`` and ``utils/operational``
at ``utils/operational`` — never from a helper package back up into a
``servers/`` package.
"""

from couchbase.durability import DurabilityLevel

#: Couchbase Server REST API ports. TLS/plaintext port pairs differ per
#: service — these are used to build request URLs once TLS-vs-plaintext is
#: decided from the connection string's scheme.
MANAGEMENT_REST_PORT_TLS = 18091
MANAGEMENT_REST_PORT_PLAIN = 8091
INDEX_REST_PORT_TLS = 19102
INDEX_REST_PORT_PLAIN = 9102

#: Upper bound, in seconds, on the pings that get_cluster_health_and_services
#: reports. A node that is down but still in the cluster map refuses connections, and the
#: SDK retries those until the operation times out — without this bound that
#: is the cluster's management/query timeout (120s under the wan_development
#: profile). Healthy nodes answer well within it; a node that does not is
#: reported with a "timeout" state rather than holding up the whole call.
ENDPOINT_PING_TIMEOUT_SECONDS = 8

#: How long to wait for one node to answer ``/pools/default/nodeServices`` before
#: asking the next. Short, so a node that is down does not hold up the others.
NODE_SERVICES_TIMEOUT_SECONDS = 8

#: Durability levels accepted by the ``durability`` parameter of the write
#: tools, mapped to the SDK enum. Exposed as strings because MCP tool
#: parameters are JSON-typed and LLM-generated; the mapping doubles as input
#: validation at the tool boundary.
DURABILITY_LEVELS: dict[str, DurabilityLevel] = {
    "NONE": DurabilityLevel.NONE,
    "MAJORITY": DurabilityLevel.MAJORITY,
    "MAJORITY_AND_PERSIST_TO_ACTIVE": DurabilityLevel.MAJORITY_AND_PERSIST_TO_ACTIVE,
    "PERSIST_TO_MAJORITY": DurabilityLevel.PERSIST_TO_MAJORITY,
}
