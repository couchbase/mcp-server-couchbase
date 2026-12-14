"""The provider contract for the Operational Insights server.

Lives here rather than in ``cb_mcp.core.contracts`` for the same reason the
helpers around it do: it names ``couchbase_operational_insights`` types, and
``core`` must stay free of both SDKs (see that module's docstring). ``core``
owns only the service-agnostic half, ``ProviderLifecycle``.

The practical gap this closes: ``get_operational_insights_cluster`` calls
``provider.get_cluster`` on a value the shared layer types as
``ProviderLifecycle``, which has no such member, and expects this SDK's
``Cluster`` back. Declaring it in a protocol makes that call checkable.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from fastmcp import Context

from ...core.contracts import ProviderLifecycle

if TYPE_CHECKING:
    from couchbase_operational_insights.cluster import Cluster


class OperationalInsightsProvider(ProviderLifecycle, Protocol):
    """Resolves an Operational Insights cluster.

    One member beyond ``ProviderLifecycle``, ``get_cluster``: same role as
    ``ClusterProvider.get_cluster``, different SDK — this ``Cluster`` is
    ``couchbase_operational_insights``', unrelated to the Couchbase one
    despite the shared name.
    """

    def get_cluster(self, ctx: Context) -> Cluster:
        """Return (or begin returning) a cluster for this request."""
        ...
