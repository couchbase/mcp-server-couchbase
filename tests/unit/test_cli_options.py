"""Targeted CLI option behavior tests.
These tests are about pinning
down specific user-visible CLI behaviors that integration tests don't
actively verify, like flag-over-env-var precedence.

Add tests sparingly here. If a behavior is already exercised end-to-end
by an integration test, prefer adding an assertion there instead of
adding an in-process Click test.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import ClassVar
from unittest.mock import MagicMock, patch

import couchbase
import pytest
from click.testing import CliRunner

import mcp_server
from cb_mcp.auth import OAuthConfigError, resolve_oauth
from cb_mcp.utils.cli_params import CliParams, CredentialProfile
from cb_mcp.utils.constants import (
    LOGGER_NAMESPACE,
    LOGGER_ROOT,
    SCOPE_READ,
    SCOPE_WRITE,
)


@pytest.fixture(autouse=True)
def mock_sdk_configure_logging():
    """Couchbase SDK ``configure_logging`` is one-shot per process.

    ``mcp_server.main`` reaches it through the operational spec's hook; without
    this patch the second test in the process raises
    ``InvalidArgumentException`` ("Another logger has already been
    initialized"). Patching at source works because the spec's hook looks the
    attribute up per call rather than binding it at import.
    """
    with patch.object(couchbase, "configure_logging"):
        yield


def _capture_lifespan(args: list[str], env: dict[str, str | None]):
    """Invoke ``mcp_server.main`` with FastMCP mocked and capture the
    lifespan closure for inspection.

    The lifespan closes over the resolved settings dict, so driving it
    lets the test assert which value (flag vs env var) actually won.

    The patch targets ``cb_mcp.core.app`` because that is where the server is
    assembled; ``mcp_server`` only resolves configuration and hands it to
    ``build_app``.
    """
    fake_instance = MagicMock()
    captured: dict = {}

    def capture(*args_, **kwargs):
        captured["lifespan"] = kwargs.get("lifespan")
        return fake_instance

    runner = CliRunner()
    with patch("cb_mcp.core.app.FastMCP", side_effect=capture):
        result = runner.invoke(mcp_server.main, args, env=env, catch_exceptions=False)

    assert result.exit_code == 0, result.output
    return captured["lifespan"], fake_instance


def test_command_line_flag_overrides_env_var() -> None:
    """A ``--connection-string`` flag must win over the
    ``CB_CONNECTION_STRING`` env var.

    This is Click's documented default precedence (CLI > env). The test
    exists so a future option-config refactor — e.g., adding an
    ``envvar=`` precedence override or switching to a custom resolver —
    can't silently flip the precedence without a failing test.
    """
    env = {
        **os.environ,
        "CB_CONNECTION_STRING": "couchbase://from-env",
    }

    lifespan_fn, fake_mcp = _capture_lifespan(
        ["--connection-string", "couchbase://from-flag"],
        env=env,
    )

    async def drive() -> None:
        async with lifespan_fn(fake_mcp) as app_context:
            assert app_context.settings["connection_string"] == "couchbase://from-flag"

    asyncio.run(drive())


def test_env_var_used_when_flag_absent() -> None:
    """When only the env var is set (no flag), the env var value must
    flow through to ``app_context.settings`` — i.e., env vars are still
    consulted, they just lose to explicit flags."""
    env = {
        **os.environ,
        "CB_CONNECTION_STRING": "couchbase://from-env",
    }

    lifespan_fn, fake_mcp = _capture_lifespan([], env=env)

    async def drive() -> None:
        async with lifespan_fn(fake_mcp) as app_context:
            assert app_context.settings["connection_string"] == "couchbase://from-env"

    asyncio.run(drive())


def test_host_wires_the_couchbase_sdk_log_hook() -> None:
    """The CLI must forward the operational spec's SDK hook to configure_logging.

    ``cb_mcp.utils.logging`` deliberately imports no SDK and forwards nothing by
    default, so this wiring is the only thing routing Couchbase SDK records into
    our logger tree. If the host stops passing ``sdk_log_hook``, SDK logs vanish
    silently — nothing else fails — which is exactly why this is pinned here.
    """
    calls: list[tuple[str, int]] = []

    with (
        patch.object(
            couchbase, "configure_logging", lambda root, lvl: calls.append((root, lvl))
        ),
        patch("cb_mcp.core.app.FastMCP", return_value=MagicMock()),
    ):
        result = CliRunner().invoke(
            mcp_server.main, ["--log-level", "DEBUG"], catch_exceptions=False
        )

    assert result.exit_code == 0, result.output
    assert calls, "the Couchbase SDK log hook was never invoked"
    root, level = calls[-1]
    assert root == LOGGER_ROOT
    assert level == logging.DEBUG


@pytest.mark.parametrize("value", ["-5", "-0.5", "nan", "inf", "1e400"])
def test_unusable_audit_rotation_size_does_not_abort_the_cli(value):
    """An unusable audit rotation size reaches the resolver, not Click.

    The option is ``click.FLOAT`` rather than ``FloatRange(min=0)`` so that a
    bad value is warned about and replaced by ``_resolve_size_mb`` instead of
    exiting 2 during argument parsing — a bad audit setting is reported without
    preventing startup. Pinned here because the guarantee lives in the option's
    *type*: restoring the range check would move the rejection back to Click
    and make the server refuse to start, which the unit tests for
    ``resolve_audit_config`` cannot see.
    """
    with patch("cb_mcp.core.app.FastMCP", return_value=MagicMock()):
        result = CliRunner().invoke(
            mcp_server.main,
            ["--audit-log-rotation-max-size-mb", value],
            catch_exceptions=False,
        )

    assert result.exit_code == 0, result.output
    assert "Invalid value" not in result.output


@pytest.mark.parametrize(
    "flag",
    [
        "--log-rotation-max-size-mb",
        "--log-error-rotation-max-size-mb",
        "--log-warning-rotation-max-size-mb",
        "--log-info-rotation-max-size-mb",
        "--log-debug-rotation-max-size-mb",
    ],
)
@pytest.mark.parametrize("value", ["-5", "nan", "inf", "1e400"])
def test_unusable_log_rotation_size_does_not_abort_the_cli(flag, value):
    """An unusable log rotation size reaches the resolver, not Click.

    Same contract as the audit option: these are ``click.FLOAT`` so a bad value
    is warned about and replaced rather than exiting 2 during argument parsing.
    Pinned because the guarantee lives in each option's *type* -- restoring the
    range check would move the rejection back to Click, which the resolver
    unit tests cannot see.
    """
    with patch("cb_mcp.core.app.FastMCP", return_value=MagicMock()):
        result = CliRunner().invoke(
            mcp_server.main, [flag, value], catch_exceptions=False
        )

    assert result.exit_code == 0, result.output
    assert "Invalid value" not in result.output


def _resolve_oauth_kwargs(**overrides):
    """Minimal OAuth-enabled kwargs for ``resolve_oauth`` (http + all JWT
    fields present), so only the scope-label behavior under test varies."""
    base = {
        "transport": "http",
        "jwks_uri": "https://idp.example.com/.well-known/jwks.json",
        "issuer": "https://idp.example.com",
        "audience": "mcp-couchbase",
        "algorithm": "RS256",
        "base_url": None,
    }
    base.update(overrides)
    return base


class TestResolveOauthScopeLabelCollision:
    """``resolve_oauth`` must reject read/write scope labels that collapse to
    the same string — otherwise the alias map loses one canonical scope and a
    whole tool class becomes unreachable."""

    def test_identical_custom_labels_rejected(self):
        with pytest.raises(OAuthConfigError, match="must be distinct"):
            resolve_oauth(
                **_resolve_oauth_kwargs(
                    scope_read="couchbase-mcp:access",
                    scope_write="couchbase-mcp:access",
                )
            )

    def test_read_override_equal_to_write_canonical_rejected(self):
        """A single override that equals the *other* scope's canonical default
        also collides (read label == canonical write, write left default)."""
        with pytest.raises(OAuthConfigError, match="must be distinct"):
            resolve_oauth(**_resolve_oauth_kwargs(scope_read=SCOPE_WRITE))

    def test_distinct_labels_reach_build_oauth(self):
        sentinel = object()
        with patch("cb_mcp.auth.build_oauth", return_value=sentinel) as m:
            result = resolve_oauth(
                **_resolve_oauth_kwargs(scope_read="idp-read", scope_write="idp-write")
            )
        assert result is sentinel
        m.assert_called_once()

    def test_defaults_do_not_collide(self):
        """Both labels unset (None) → canonical defaults, which differ; must
        not trip the guard."""
        sentinel = object()
        with patch("cb_mcp.auth.build_oauth", return_value=sentinel):
            result = resolve_oauth(**_resolve_oauth_kwargs())
        assert result is sentinel
        # Sanity: the defaults the guard compares against are genuinely distinct.
        assert SCOPE_READ != SCOPE_WRITE

    def test_cli_translates_oauth_config_error_to_usage_error(self):
        """The CLI layer converts ``OAuthConfigError`` into a click usage error
        (exit code 2), not an uncaught traceback."""
        result = CliRunner().invoke(
            mcp_server.main,
            [
                "--transport",
                "http",
                "--connection-string",
                "couchbase://example",
                "--username",
                "u",
                "--password",
                "p",
                "--oauth-jwks-uri",
                "https://idp.example.com/.well-known/jwks.json",
                "--oauth-issuer",
                "https://idp.example.com",
                "--oauth-audience",
                "mcp-couchbase",
                "--oauth-scope-read-label",
                "couchbase-mcp:access",
                "--oauth-scope-write-label",
                "couchbase-mcp:access",
            ],
        )
        assert result.exit_code == 2
        assert "must be distinct" in result.output


class TestAuditOptions:
    """The six audit flags, through Click, to a resolved configuration.

    Audit settings do not appear in ``app_context.settings`` — deliberately, so
    they are not duplicated into the env-info snapshot — so these assert on the
    ``ResolvedAuditConfig`` the entrypoint hands to ``build_app`` instead.
    """

    @staticmethod
    def _resolved(args: list[str], env: dict | None = None):
        captured: dict = {}
        real = mcp_server.build_app

        def capture(*a, **kw):
            captured["audit"] = kw.get("audit_config")
            return real(*a, **kw)

        with (
            patch("cb_mcp.core.app.FastMCP", return_value=MagicMock()),
            patch("mcp_server.build_app", side_effect=capture),
            patch("mcp_server.run_app"),
        ):
            result = CliRunner().invoke(
                mcp_server.main,
                ["--connection-string", "couchbase://localhost", *args],
                env={**os.environ, **(env or {})},
                catch_exceptions=False,
            )
        assert result.exit_code == 0, result.output
        return captured["audit"]

    def test_auditing_is_off_by_default(self):
        config = self._resolved([])
        assert config.enabled is False
        assert config.file is None
        assert config.tool_args is False

    def test_flags_reach_the_resolved_configuration(self, tmp_path):
        config = self._resolved(
            [
                "--audit-log-enabled",
                "true",
                "--audit-log-sinks",
                "console,file",
                "--audit-log-file-path",
                str(tmp_path / "audit.log"),
                "--audit-log-rotation-max-size-mb",
                "4",
                "--audit-log-rotation-interval",
                "2w",
                "--audit-log-retention-max-backups",
                "7",
                "--audit-log-tool-args",
                "true",
                "--audit-log-disabled-events",
                "61490,61492",
            ]
        )
        assert config.enabled is True
        assert config.sinks == ("console", "file")
        assert config.file == str(tmp_path / "audit.log")
        assert config.rotation_max_size_mb == 4.0
        assert config.rotation_interval == "2w"
        assert config.rotation_interval_seconds == 2 * 604_800
        assert config.max_backups == 7
        assert config.tool_args is True
        assert config.disabled_events == (61490, 61492)
        # The process-scoped path is resolved once, here, so startup can log
        # the exact file and an operator is never left guessing.
        assert config.process_file and config.process_file.endswith(".log")

    def test_env_vars_are_honoured(self, tmp_path):
        config = self._resolved(
            [],
            env={
                "CB_MCP_AUDIT_LOG_ENABLED": "true",
                "CB_MCP_AUDIT_LOG_SINKS": "file",
                "CB_MCP_AUDIT_LOG_FILE_PATH": str(tmp_path / "from-env.log"),
                "CB_MCP_AUDIT_LOG_ROTATION_INTERVAL": "30d",
                "CB_MCP_AUDIT_LOG_RETENTION_MAX_BACKUPS": "3",
                "CB_MCP_AUDIT_LOG_TOOL_ARGS": "true",
            },
        )
        assert config.enabled is True
        assert config.sinks == ("file",)
        assert config.file == str(tmp_path / "from-env.log")
        assert config.rotation_interval == "30d"
        assert config.max_backups == 3
        assert config.tool_args is True

    def test_enabling_the_file_sink_without_a_path_still_starts_the_server(self):
        """Per the PRD this is reported, not fatal: the server still starts."""
        config = self._resolved(
            ["--audit-log-enabled", "true", "--audit-log-sinks", "file"]
        )
        assert config.enabled is False

    def test_enabling_without_a_file_defaults_to_the_console_sink(self):
        """The default sink needs no path, so this is a working configuration."""
        config = self._resolved(["--audit-log-enabled", "true"])
        assert config.enabled is True
        assert config.sinks == ("console",)
        assert config.writes_file is False

    def test_both_subcommands_accept_the_audit_flags(self):
        for command in ("operational", "operational-insights"):
            result = CliRunner().invoke(
                mcp_server.main, [command, "--help"], catch_exceptions=False
            )
            assert result.exit_code == 0
            for flag in (
                "--audit-log-enabled",
                "--audit-log-sinks",
                "--audit-log-file-path",
                "--audit-log-rotation-max-size-mb",
                "--audit-log-rotation-interval",
                "--audit-log-retention-max-backups",
                "--audit-log-tool-args",
                "--audit-log-disabled-events",
            ):
                assert flag in result.output, f"{flag} missing from {command} --help"


class TestAuditDiagnosticOrdering:
    """Audit diagnostics must reach the operator's configured log sinks.

    ``README`` and ``DOCKER.md`` both promise "an error in the log" when the
    file sink is selected without a path. Resolving the audit configuration
    inside ``from_click`` emitted that error two lines before
    ``cli.logging.apply()`` ran, so it went to ``logging.lastResort`` on raw
    stderr while the per-level log files stayed empty — the documented
    behaviour was simply not happening.
    """

    @staticmethod
    def _params(**overrides) -> dict:
        """A complete Click params mapping, as the real entrypoint receives it."""
        captured: dict = {}

        def capture(params, *, credentials):
            captured["params"] = dict(params)
            raise SystemExit(0)

        with patch.object(CliParams, "from_click", side_effect=capture):
            CliRunner().invoke(
                mcp_server.main,
                [
                    "operational",
                    "--connection-string",
                    "couchbase://localhost",
                    "--username",
                    "u",
                    "--password",
                    "p",
                ],
                env=dict(os.environ),
                catch_exceptions=True,
            )
        params = captured["params"]
        params.update(overrides)
        return params

    def test_resolution_is_deferred_until_first_access(self):
        emitted: list[str] = []

        class Capture(logging.Handler):
            def emit(self, record):
                emitted.append(record.getMessage())

        params = self._params(
            audit_log_enabled=True,
            audit_log_sinks="file",
            audit_log_file_path=None,
        )
        handler = Capture()
        audit_logger = logging.getLogger(f"{LOGGER_NAMESPACE}.audit.config")
        audit_logger.addHandler(handler)
        try:
            cli = CliParams.from_click(
                params,
                credentials=CredentialProfile(options=lambda f: f, settings_keys=()),
            )
            # Nothing logged yet: this is the window in which the real startup
            # path configures logging.
            assert emitted == [], emitted

            config = cli.audit
        finally:
            audit_logger.removeHandler(handler)

        assert config.enabled is False
        assert any("no audit file path is configured" in m for m in emitted), emitted

    def test_the_resolved_configuration_is_cached(self):
        params = self._params(audit_log_enabled=True, audit_log_sinks="console")
        cli = CliParams.from_click(
            params, credentials=CredentialProfile(options=lambda f: f, settings_keys=())
        )
        # Resolution warns; repeating it per access would duplicate every
        # diagnostic and re-derive the process-scoped path. Two named locals
        # rather than `cli.audit is cli.audit`: the latter reads as a comparison
        # of identical expressions, which static analysis flags and a reader has
        # to pause over.
        first = cli.audit
        second = cli.audit
        assert first is second


class TestOperationalInsightsAsyncQueryResultTimeout:
    """``CB_MCP_OPERATIONAL_INSIGHTS_ASYNC_QUERY_RESULT_TIMEOUT`` reaches settings.

    The provider reads the value from settings and passes it to the SDK as
    ``handle_request_timeout``, so settings is where it has to land.
    """

    ENV_VAR = "CB_MCP_OPERATIONAL_INSIGHTS_ASYNC_QUERY_RESULT_TIMEOUT"
    KEY = "operational_insights_async_query_result_timeout"

    def _settings(self, args: list[str], env: dict[str, str] | None = None) -> dict:
        # CliRunner overlays env on the process environment, so a key left out
        # is still inherited; None is what unsets it for the invocation.
        lifespan_fn, fake_mcp = _capture_lifespan(
            ["operational-insights", *args],
            env={self.ENV_VAR: None, **(env or {})},
        )
        captured: dict = {}

        async def drive() -> None:
            async with lifespan_fn(fake_mcp) as app_context:
                captured.update(app_context.settings)

        asyncio.run(drive())
        return captured

    def test_defaults_to_30_seconds(self):
        assert self._settings([])[self.KEY] == 30

    def test_env_var_is_honoured(self):
        assert self._settings([], env={self.ENV_VAR: "90"})[self.KEY] == 90

    def test_flag_overrides_env_var(self):
        settings = self._settings(
            ["--operational-insights-async-query-result-timeout", "45"],
            env={self.ENV_VAR: "90"},
        )
        assert settings[self.KEY] == 45

    @pytest.mark.parametrize("value", ["0", "-5", "abc", "1.5", ""])
    def test_invalid_values_fall_back_to_the_default(self, value):
        """A bad value must not stop the server: it starts with the default."""
        assert self._settings([], env={self.ENV_VAR: value})[self.KEY] == 30

    @pytest.mark.parametrize("value", ["600", "1"])
    def test_bounds_are_accepted_as_given(self, value):
        assert self._settings([], env={self.ENV_VAR: value})[self.KEY] == int(value)

    @pytest.mark.parametrize("value", ["601", "1000000000", "9" * 30])
    def test_values_above_the_maximum_are_clamped_to_600(self, value):
        assert self._settings([], env={self.ENV_VAR: value})[self.KEY] == 600

    def test_clamp_is_warned_about_once(self):
        with patch("cb_mcp.servers.operational_insights.cli.logger") as cli_logger:
            self._settings([], env={self.ENV_VAR: "1000"})
        cli_logger.warning.assert_called_once()
        message = cli_logger.warning.call_args.args[0]
        assert self.ENV_VAR in message
        assert "1000" in message
        assert "600" in message

    def test_invalid_value_is_warned_about_once_after_logging_is_up(self):
        """The warning comes from the post-logging step, not the settings build.

        Emitted while settings are built, it would go to logging.lastResort
        instead of the operator's configured sinks.
        """
        with (
            patch("cb_mcp.servers.operational_insights.cli.logger") as cli_logger,
            patch("mcp_server.CliParams.from_click", wraps=CliParams.from_click),
            patch("cb_mcp.utils.cli_params.LoggingParams.apply") as apply,
        ):
            apply.side_effect = lambda **_: cli_logger.warning.assert_not_called()
            settings = self._settings([], env={self.ENV_VAR: "0"})

        assert settings[self.KEY] == 30
        cli_logger.warning.assert_called_once()
        message = cli_logger.warning.call_args.args[0]
        assert self.ENV_VAR in message
        assert "'0'" in message
        assert "30" in message

    def test_valid_value_logs_no_warning(self):
        with patch("cb_mcp.servers.operational_insights.cli.logger") as cli_logger:
            self._settings([], env={self.ENV_VAR: " 45 "})
        cli_logger.warning.assert_not_called()


class TestClusterJwtCli:
    """Cluster-side JWT flags at the command boundary.

    The exclusivity rule is the one that matters here: a deployment that
    configured both cluster auth modes must be refused at startup rather than
    silently preferring one, because the choice decides which identity every
    cluster operation runs as.
    """

    _BASE: ClassVar[list[str]] = [
        "--connection-string",
        "couchbase://example",
        "--username",
        "u",
        "--cluster-jwt-token-url",
        "https://auth.example.com/oauth/token",
        "--cluster-jwt-client-id",
        "mcp-server",
        "--cluster-jwt-client-secret",
        "s3cret",
        "--cluster-jwt-audience",
        "couchbase-cluster",
    ]

    def test_combining_with_a_static_password_is_a_usage_error(self):
        result = CliRunner().invoke(
            mcp_server.main, [*self._BASE, "--password", "hunter2"]
        )
        assert result.exit_code == 2
        assert "cannot be combined" in result.output

    def test_partial_configuration_is_a_usage_error(self):
        result = CliRunner().invoke(
            mcp_server.main,
            [
                "--connection-string",
                "couchbase://example",
                "--username",
                "u",
                "--cluster-jwt-token-url",
                "https://auth.example.com/oauth/token",
            ],
        )
        assert result.exit_code == 2
        assert "Incomplete cluster JWT configuration" in result.output

    def test_the_secret_is_not_echoed_in_the_usage_error(self):
        result = CliRunner().invoke(
            mcp_server.main, [*self._BASE, "--password", "hunter2"]
        )
        assert "s3cret" not in result.output


class TestClusterJwtIsOperationalOnly:
    """Only the operational server can authenticate to its cluster with a JWT.

    Regression (PR #389 review): the flags were composed for every server, so
    Operational Insights listed them, and a shared environment carrying
    ``CB_MCP_CLUSTER_JWT_*`` next to a password stopped it at startup with
    "cannot be combined", although it never uses cluster JWT.
    """

    _JWT_ENV: ClassVar[dict[str, str]] = {
        "CB_MCP_CLUSTER_JWT_TOKEN_URL": "https://auth.example.com/oauth/token",
        "CB_MCP_CLUSTER_JWT_CLIENT_ID": "mcp-server",
        "CB_MCP_CLUSTER_JWT_CLIENT_SECRET": "s3cret",
        "CB_MCP_CLUSTER_JWT_AUDIENCE": "couchbase-cluster",
    }

    #: CliRunner overlays ``env`` on the process environment, so static
    #: credentials set there (CI exports CB_PASSWORD) would leak in; None
    #: unsets them so each test states its own credentials.
    _NO_STATIC_CREDENTIALS: ClassVar[dict[str, None]] = {
        "CB_PASSWORD": None,
        "CB_CLIENT_CERT_PATH": None,
        "CB_CLIENT_KEY_PATH": None,
    }

    @classmethod
    def _settings(cls, argv: list[str], env: dict[str, str]) -> dict:
        lifespan_fn, fake_mcp = _capture_lifespan(
            argv, env={**cls._NO_STATIC_CREDENTIALS, **env}
        )
        captured: dict = {}

        async def drive() -> None:
            async with lifespan_fn(fake_mcp) as app_context:
                captured.update(app_context.settings)

        asyncio.run(drive())
        return captured

    def test_operational_lists_the_flags(self):
        result = CliRunner().invoke(mcp_server.main, ["operational", "--help"])
        assert "--cluster-jwt-token-url" in result.output

    def test_operational_insights_does_not_list_the_flags(self):
        result = CliRunner().invoke(mcp_server.main, ["operational-insights", "--help"])
        assert result.exit_code == 0
        assert "--cluster-jwt" not in result.output

    def test_operational_insights_rejects_the_flags(self):
        result = CliRunner().invoke(
            mcp_server.main,
            ["operational-insights", "--cluster-jwt-token-url", "https://x"],
        )
        assert result.exit_code == 2
        assert "No such option" in result.output

    def test_operational_insights_ignores_the_env_vars_next_to_a_password(self):
        settings = self._settings(
            ["operational-insights", "--username", "u", "--password", "hunter2"],
            env=self._JWT_ENV,
        )
        assert settings["password"] == "hunter2"  # noqa: S105 - test fixture
        assert not any(key.startswith("cluster_jwt") for key in settings)

    def test_operational_still_reads_the_env_vars(self):
        settings = self._settings(
            ["operational", "--connection-string", "couchbases://example"],
            env=self._JWT_ENV,
        )
        assert settings["cluster_jwt_enabled"] is True
        assert settings["cluster_jwt_client_id"] == "mcp-server"


class TestDisableX509StrictOption:
    """``CB_TLS_DISABLE_X509_STRICT`` / ``--disable-x509-strict`` reach settings.

    ``rest_client_tls`` reads ``disable_x509_strict`` from settings, so
    settings is where the value has to land. The unit tests on that function
    pass the boolean directly, which does not cover env-var parsing or the
    forwarding through ``CLUSTER_CREDENTIALS``. Strict checking must stay on
    unless the operator explicitly turns it off.
    """

    ENV_VAR = "CB_TLS_DISABLE_X509_STRICT"
    KEY = "disable_x509_strict"

    def _settings(self, args: list[str], env: dict[str, str] | None = None) -> dict:
        # CliRunner overlays env on the process environment, so a key left out
        # is still inherited; None is what unsets it for the invocation.
        lifespan_fn, fake_mcp = _capture_lifespan(
            args, env={self.ENV_VAR: None, **(env or {})}
        )
        captured: dict = {}

        async def drive() -> None:
            async with lifespan_fn(fake_mcp) as app_context:
                captured.update(app_context.settings)

        asyncio.run(drive())
        return captured

    def test_strict_checking_stays_on_when_unset(self):
        assert self._settings([])[self.KEY] is False

    def test_flag_turns_strict_checking_off(self):
        assert self._settings(["--disable-x509-strict"])[self.KEY] is True

    @pytest.mark.parametrize(("value", "expected"), [("true", True), ("false", False)])
    def test_env_var_is_honoured(self, value, expected):
        assert self._settings([], env={self.ENV_VAR: value})[self.KEY] is expected

    def test_flag_overrides_env_var(self):
        settings = self._settings(
            ["--disable-x509-strict"], env={self.ENV_VAR: "false"}
        )
        assert settings[self.KEY] is True

    def test_invalid_env_value_names_the_env_var(self):
        """A bad value from the environment must name the variable it came
        from, not only the CLI flag the operator never passed (DA-2577)."""
        result = CliRunner().invoke(
            mcp_server.main, [], env={self.ENV_VAR: "maybe"}, catch_exceptions=False
        )
        assert result.exit_code == 2
        assert self.ENV_VAR in result.output
        assert "'maybe' is not a valid boolean" in result.output
