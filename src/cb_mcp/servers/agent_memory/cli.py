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
work without a backend. A conflicting or half-set credential fails at startup;
a missing one fails on the first tool call (see ``backend_auth``).
"""

from collections.abc import Mapping
from typing import Any

import click

from ...core.cli.options import compose
from ...utils.agent_memory.backend_auth import (
    AgentMemoryAuthConfigError,
    resolve_auth_mode,
)
from .constants import DEFAULT_USER_CLAIM

agent_memory_credential_options = compose(
    click.option(
        "--agent-memory-url",
        "agent_memory_url",
        envvar="CB_AGENT_MEMORY_URL",
        help="Agent Memory endpoint URL, e.g. http://localhost:8000 for a "
        "self-managed server or the https:// endpoint of a Capella-managed one.",
    ),
    # Hop 2 credential. Set exactly one of: the API key (managed), or the
    # client-credential settings (self-managed: token URL, client id and
    # secret, plus an optional audience and scope). See
    # cb_mcp.utils.agent_memory.backend_auth for the rules.
    click.option(
        "--agent-memory-api-key",
        "agent_memory_api_key",
        envvar="CB_AGENT_MEMORY_API_KEY",
        help="Managed (Capella) Agent Memory: the API key this server presents. "
        "Do not combine with the client-credential options.",
    ),
    click.option(
        "--agent-memory-token-url",
        "agent_memory_token_url",
        envvar="CB_AGENT_MEMORY_TOKEN_URL",
        help="Self-managed Agent Memory: the identity provider's token endpoint, "
        "where this server gets its own access token (client-credentials grant).",
    ),
    click.option(
        "--agent-memory-client-id",
        "agent_memory_client_id",
        envvar="CB_AGENT_MEMORY_CLIENT_ID",
        help="Self-managed Agent Memory: this server's OAuth client id.",
    ),
    click.option(
        "--agent-memory-client-secret",
        "agent_memory_client_secret",
        envvar="CB_AGENT_MEMORY_CLIENT_SECRET",
        help="Self-managed Agent Memory: this server's OAuth client secret.",
    ),
    click.option(
        "--agent-memory-audience",
        "agent_memory_audience",
        envvar="CB_AGENT_MEMORY_AUDIENCE",
        help="Self-managed Agent Memory, optional: the audience parameter to "
        "send with the token request, for identity providers that take it "
        "(Auth0). Keycloak ignores it; set the audience with a mapper instead. "
        "The token's aud must match Agent Memory's OIDC_AUDIENCE.",
    ),
    click.option(
        "--agent-memory-scope",
        "agent_memory_scope",
        envvar="CB_AGENT_MEMORY_SCOPE",
        help="Self-managed Agent Memory, optional: the scope to request, for "
        "identity providers that need one (Entra ID: api://<app>/.default; "
        "Okta: a custom scope).",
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
        help="Create the caller's user in Agent Memory on their first "
        "add_memory call. search_memory never creates a user: for one that does "
        "not exist it returns no results when this is True and read-only mode is "
        "off, and a user-not-found error otherwise. When False, an administrator "
        "must create each user beforehand.",
    ),
)


def resolve_agent_memory_settings(settings: Mapping[str, Any]) -> dict[str, Any]:
    """The credential settings slice, plus the hop-2 auth mode it configures.

    Runs at startup, so a conflicting or half-set credential stops the server
    with a usage error instead of failing on every tool call. Adds
    ``agent_memory_auth_mode`` (``"api_key"``, ``"client_credentials"`` or
    ``None``) so the status tool and the startup log show which one is in use.
    """
    try:
        mode = resolve_auth_mode(settings)
    except AgentMemoryAuthConfigError as e:
        raise click.UsageError(str(e)) from e
    return {**settings, "agent_memory_auth_mode": mode}
