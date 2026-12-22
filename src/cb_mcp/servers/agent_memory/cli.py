"""CLI option stack specific to the Agent Memory server.

Lives here rather than ``core/cli/options.py`` for the same reason as the
Operational Insights server's ``cli.py``: the shared ``credential_options``
there describe a Couchbase cluster, and this server talks to an Agent Memory
HTTP endpoint instead. This module imports only ``click`` and SDK-free
``cb_mcp`` modules, so ``src/mcp_server.py`` can import it at module scope
without loading the Agent Memory SDK.

Env var names are ``CB_AGENT_MEMORY_*``, not ``CB_*``: ``CB_CONNECTION_STRING``
and friends already mean the operational cluster, and several subcommands can
run from one shell or ``.env``.

Options are optional (no ``required=True``) so ``--help`` and tool discovery
work without a backend. The provider checks them when it first connects.
"""

import click

from ...core.cli.options import compose
from .constants import DEFAULT_USER_CLAIM

agent_memory_credential_options = compose(
    click.option(
        "--agent-memory-url",
        "agent_memory_url",
        envvar="CB_AGENT_MEMORY_URL",
        help="Agent Memory endpoint URL, e.g. http://localhost:8000 for a "
        "self-managed server or the https:// endpoint of a Capella-managed one.",
    ),
    click.option(
        "--agent-memory-token",
        "agent_memory_token",
        envvar="CB_AGENT_MEMORY_TOKEN",
        help="Bearer credential this server presents to Agent Memory: a Capella "
        "API key for managed Agent Memory, or an access token for self-managed. "
        "Needs the ams_rw role when Agent Memory enforces authorization.",
    ),
    click.option(
        "--agent-memory-user-claim",
        "agent_memory_user_claim",
        envvar="CB_AGENT_MEMORY_USER_CLAIM",
        default=DEFAULT_USER_CLAIM,
        show_default=True,
        help="Claim in the caller's OAuth access token whose value is used as "
        "the Agent Memory user_id.",
    ),
    click.option(
        "--agent-memory-jit-user-creation",
        "agent_memory_jit_user_creation",
        envvar="CB_AGENT_MEMORY_JIT_USER_CREATION",
        type=bool,
        default=False,
        show_default=True,
        help="Create the caller's user in Agent Memory on first use. When False, "
        "a caller with no Agent Memory user gets a user-not-found error.",
    ),
)
