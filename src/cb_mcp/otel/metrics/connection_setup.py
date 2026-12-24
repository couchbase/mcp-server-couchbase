"""``couchbase.mcp.data_source.connection.setup.duration``: how long opening a connection takes.

Recorded by each cluster provider, in the ``get_cluster`` call that opens a
connection, and it times that whole call: waiting for the provider's lock, the
token request or exchange with JWT authentication, and the connect. That is the
first call for a shared connection, and each user's first call with token
exchange. Calls that find an open connection, including ones that only renew a
token, are not recorded, and neither is a setup that fails.
"""

from opentelemetry import metrics
from opentelemetry.metrics import Histogram

from ..metrics_catalog import CONNECTION_SETUP_DURATION

#: Bucket edges in seconds: a connect, plus one HTTP call to the identity provider
#: when a token is requested or exchanged. Not measured against a remote cluster
#: or with JWT authentication yet.
CONNECTION_SETUP_BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)


def register_connection_setup() -> Histogram:
    """The histogram a cluster provider records its setup time in.

    A no-op until metrics are started. Takes nothing: it is called by the code
    that records, not by ``build_app`` or ``start_metrics``.
    """
    return metrics.get_meter("cb_mcp").create_histogram(
        CONNECTION_SETUP_DURATION.name,
        unit=CONNECTION_SETUP_DURATION.unit,
        description=CONNECTION_SETUP_DURATION.description,
        explicit_bucket_boundaries_advisory=CONNECTION_SETUP_BUCKETS,
    )
