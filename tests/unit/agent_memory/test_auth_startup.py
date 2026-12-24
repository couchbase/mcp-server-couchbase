"""Startup checks for the Agent Memory server's two auth hops.

Hop 1 (caller to this server): the server must run on Streamable HTTP with
OAuth, because every memory is keyed to the user in the caller's token (AM-F2,
"Hop 1 is always OAuth").

Hop 2 (this server to Agent Memory): exactly one service credential, an API
key (managed, AM-F8) or client credentials (self-managed, AM-F9).

SDK-free: these run on Python 3.11 too.
"""

import logging
from unittest.mock import MagicMock, patch

import pytest
from _all_specs import AGENT_MEMORY_STARTUP_ARGS, ALL_SPECS
from click.testing import CliRunner

import cb_mcp.utils.logging as logmod
import mcp_server
from cb_mcp.utils.agent_memory.backend_auth import (
    AgentMemoryAuthConfigError,
    client_credentials_config,
    resolve_auth_mode,
)
from cb_mcp.utils.constants import LOGGER_ROOT

#: The three required client-credential settings; audience and scope are optional.
CC = {
    "agent_memory_token_url": "https://idp.example/token",
    "agent_memory_client_id": "mcp-server",
    "agent_memory_client_secret": "cc-secret",
}


@pytest.fixture(autouse=True)
def _reset_logging_state():
    """Undo the logging setup each CLI start performs.

    Starting a server configures the ``couchbase`` logger tree; left in place,
    it changes which records later tests' ``caplog`` sees. Same reset as
    test_configure_logging.py.
    """
    yield
    logger = logging.getLogger(LOGGER_ROOT)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
    logger.propagate = True
    logger.setLevel(logging.NOTSET)
    logmod._resolved_config = None


def _start(args, env=None):
    """Run ``agent-memory`` with serving patched out; return the result."""
    with (
        patch("cb_mcp.core.app.FastMCP", return_value=MagicMock()),
        patch("mcp_server.run_app"),
        patch("mcp_server.send_install_ping"),
    ):
        return CliRunner().invoke(mcp_server.main, ["agent-memory", *args], env=env)


# --- hop 1: Streamable HTTP with OAuth only ----------------------------------


@pytest.mark.parametrize("transport", ["stdio", "sse"])
def test_refuses_transports_that_cannot_carry_oauth(transport):
    result = _start(["--transport", transport])
    assert result.exit_code == 2, result.output
    assert "Streamable HTTP only" in result.output


def test_stdio_is_refused_even_with_oauth_settings():
    """OAuth settings are ignored off HTTP, so they must not make stdio pass."""
    args = [*AGENT_MEMORY_STARTUP_ARGS[2:], "--transport", "stdio"]
    result = _start(args)
    assert result.exit_code == 2, result.output
    assert "Streamable HTTP only" in result.output


def test_refuses_http_without_oauth():
    result = _start(["--transport", "http"])
    assert result.exit_code == 2, result.output
    assert "requires MCP OAuth" in result.output
    assert "CB_MCP_OAUTH_JWT_JWKS_URI" in result.output


def test_starts_on_http_with_oauth():
    result = _start(AGENT_MEMORY_STARTUP_ARGS)
    assert result.exit_code == 0, result.output


def test_only_agent_memory_requires_an_authenticated_caller():
    """The requirement is per server: the others keep their stdio default.

    Checked on the specs rather than by starting the other servers, which
    would configure their logging and leak it into later tests.
    """
    required = {spec.id for spec in ALL_SPECS if spec.requires_authenticated_caller}
    assert required == {"agent-memory"}


# --- hop 2: exactly one service credential ------------------------------------


def test_no_credential_is_allowed_at_startup():
    """Fails on the first tool call instead, so --help and tool listing work."""
    assert resolve_auth_mode({}) is None
    assert _start(AGENT_MEMORY_STARTUP_ARGS).exit_code == 0


def test_api_key_selects_managed():
    assert resolve_auth_mode({"agent_memory_api_key": "k"}) == "api_key"


@pytest.mark.parametrize(
    "optional",
    [
        {},  # Keycloak: aud comes from an audience mapper
        {"agent_memory_audience": "agentmemory"},  # Auth0
        {"agent_memory_scope": "api://agentmemory/.default"},  # Entra ID, Okta
        {"agent_memory_audience": "agentmemory", "agent_memory_scope": "ams"},
    ],
)
def test_complete_client_credentials_select_self_managed(optional):
    assert resolve_auth_mode({**CC, **optional}) == "client_credentials"


def test_both_credentials_conflict():
    with pytest.raises(AgentMemoryAuthConfigError, match="not both"):
        resolve_auth_mode({"agent_memory_api_key": "k", **CC})


@pytest.mark.parametrize("key", ["agent_memory_scope", "agent_memory_audience"])
def test_an_optional_setting_next_to_an_api_key_is_reported_not_ignored(key):
    with pytest.raises(AgentMemoryAuthConfigError, match="not both"):
        resolve_auth_mode({"agent_memory_api_key": "k", key: "s"})


def test_audience_alone_is_incomplete():
    with pytest.raises(AgentMemoryAuthConfigError, match="Incomplete"):
        resolve_auth_mode({"agent_memory_audience": "agentmemory"})


@pytest.mark.parametrize("missing", sorted(CC))
def test_partial_client_credentials_name_what_is_missing(missing):
    partial = {k: v for k, v in CC.items() if k != missing}
    with pytest.raises(AgentMemoryAuthConfigError) as raised:
        resolve_auth_mode(partial)
    flag = "--" + missing.replace("_", "-")
    assert f"Missing: {flag}" in str(raised.value)


def test_credential_errors_stop_the_server_with_a_usage_error():
    result = _start(
        AGENT_MEMORY_STARTUP_ARGS,
        env={
            "CB_AGENT_MEMORY_API_KEY": "k",
            "CB_AGENT_MEMORY_CLIENT_ID": "mcp-server",
        },
    )
    assert result.exit_code == 2, result.output
    assert "not both" in result.output


def test_client_credentials_config_keeps_the_secret_out_of_repr():
    config = client_credentials_config({**CC, "agent_memory_scope": ""})
    assert config.client_secret == "cc-secret"  # noqa: S105 - test value
    assert config.scope is None
    assert config.audience is None
    assert "cc-secret" not in repr(config)
