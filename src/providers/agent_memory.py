from collections.abc import Mapping
from typing import Any

from fastmcp import Context


class AgentMemoryProvider:
    """Provider for the standalone host, Agent Memory server.

    A skeleton: it holds no backend connection and no credentials, so there
    is nothing to open, close or report. Satisfies
    ``cb_mcp.core.contracts.ProviderLifecycle``, which is all the shared
    machinery calls. When the server gains tools that reach Agent Memory,
    declare a protocol extending ``ProviderLifecycle`` next to this server's
    helpers for whatever they need beyond these three methods.
    """

    def __init__(self, settings: Mapping[str, Any]) -> None:
        self._settings = settings

    def close(self) -> None:
        """Nothing to release: no backend connection is held."""

    def get_configuration(
        self, ctx: Context
    ) -> Mapping[str, Any]:  # ctx unused; settings come from init
        """Return provider-specific configuration. Never includes secrets.

        Empty: the server has no backend settings yet.
        """
        return {}

    def is_connected(
        self, ctx: Context
    ) -> bool:  # ctx unused; no backend connection exists
        """Always False: this server does not connect to a backend yet."""
        return False
