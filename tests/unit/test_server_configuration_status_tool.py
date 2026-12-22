"""Unit tests for the shared ``get_server_configuration_status`` payload.

Stays at the cross-server tier rather than moving into ``operational/``:
the tool is registered by every server (see
``tests/unit/test_server_specs.py::test_shared_tools_are_registered_by_every_server``),
and its body reads only the lifespan context and the service-agnostic half
of the provider contract, so nothing here is Couchbase-specific.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

from fastmcp import Context

from cb_mcp.audit import emitter
from cb_mcp.audit.config import resolve_audit_config
from cb_mcp.audit.emitter import AuditLogger, shutdown_audit
from cb_mcp.tools.status import get_server_configuration_status


class _FakeSink:
    """A sink that only has to report counters."""

    def __init__(self, *, written: int, dropped: int, write_errors: int) -> None:
        self._stats = {
            "written": written,
            "dropped": dropped,
            "write_errors": write_errors,
        }

    def start(self) -> None:
        pass

    def emit(self, line: str) -> None:
        pass

    def close(self, timeout: float = 5.0) -> None:
        pass

    @property
    def stats(self) -> dict[str, int]:
        return dict(self._stats)


def init_audit_for_test(config, sink) -> None:
    """Install an active logger without touching the filesystem."""
    emitter._active = AuditLogger(config, sink=sink)


def _make_ctx(
    settings=None, cluster_provider=None, logging_config=None, audit_config=None
) -> Context:
    # SimpleNamespace duck-types the bits get_server_configuration_status
    # actually reads (request_context.lifespan_context.{settings,
    # cluster_provider, logging_config}); the cast tells pyright that's
    # fine for these tests — building a real fastmcp Context would mean
    # standing up a server and a request, which is far more setup than
    # the assertions warrant.
    return cast(
        Context,
        SimpleNamespace(
            request_context=SimpleNamespace(
                lifespan_context=SimpleNamespace(
                    cluster_provider=cluster_provider,
                    settings=settings if settings is not None else {},
                    logging_config=logging_config,
                    audit_config=audit_config,
                )
            )
        ),
    )


def test_configuration_status_exposes_tool_lists():
    ctx = _make_ctx(
        {
            "connection_string": "couchbases://example",
            "username": "test-user",
            "read_only_mode": True,
            "disabled_tools": {"z_tool", "a_tool"},
            "confirmation_required_tools": {
                "delete_document_by_id",
                "replace_document_by_id",
            },
        }
    )

    payload = get_server_configuration_status(ctx)
    config = payload["configuration"]

    assert config["disabled_tools"] == ["a_tool", "z_tool"]
    assert config["confirmation_required_tools"] == [
        "delete_document_by_id",
        "replace_document_by_id",
    ]


def test_configuration_status_defaults_tool_lists_to_empty():
    payload = get_server_configuration_status(_make_ctx())
    config = payload["configuration"]

    assert config["disabled_tools"] == []
    assert config["confirmation_required_tools"] == []


def test_configuration_status_exposes_oauth_config():
    """OAuth resource-server config surfaces (non-secret IdP coordinates).

    Mirrors the env-info diagnostic record so support sees the same OAuth
    state in both the log file and the MCP tool response.
    """
    ctx = _make_ctx(
        {
            "oauth_enabled": True,
            "oauth_jwks_uri": "https://auth.example.com/.well-known/jwks.json",
            "oauth_issuer": "https://auth.example.com/",
            "oauth_audience": "couchbase-mcp",
            "oauth_algorithm": "RS256",
            "oauth_mcp_base_url": "https://mcp.example.com",
            "oauth_scope_read_label": "couchbase-mcp/read",
            "oauth_scope_write_label": "couchbase-mcp/write",
        }
    )

    config = get_server_configuration_status(ctx)["configuration"]

    assert config["oauth_enabled"] is True
    assert config["oauth_jwks_uri"] == "https://auth.example.com/.well-known/jwks.json"
    assert config["oauth_issuer"] == "https://auth.example.com/"
    assert config["oauth_audience"] == "couchbase-mcp"
    assert config["oauth_algorithm"] == "RS256"
    assert config["oauth_mcp_base_url"] == "https://mcp.example.com"
    assert config["oauth_scope_read_label"] == "couchbase-mcp/read"
    assert config["oauth_scope_write_label"] == "couchbase-mcp/write"


def test_configuration_status_oauth_defaults_when_unset():
    """With no OAuth settings, enabled is False and coordinates are None."""
    config = get_server_configuration_status(_make_ctx())["configuration"]

    assert config["oauth_enabled"] is False
    assert config["oauth_jwks_uri"] is None
    assert config["oauth_issuer"] is None
    assert config["oauth_audience"] is None
    assert config["oauth_mcp_base_url"] is None


def test_configuration_status_reports_the_metrics_settings():
    """The CB_MCP_OTEL_* settings are reported, and the headers never are."""
    ctx = _make_ctx(
        {
            "otel_enabled": True,
            "otel_exporter_otlp_endpoint": "http://collector:4318",
            "otel_exporter_otlp_headers": "authorization=Bearer s3cr3t",
            "otel_service_name": "mcp-prod",
            "otel_metric_export_interval": 15000,
            "otel_metric_export_timeout": 5000,
        }
    )

    payload = get_server_configuration_status(ctx)
    config = payload["configuration"]

    assert config["otel_enabled"] is True
    assert config["otel_exporter_otlp_endpoint"] == "http://collector:4318"
    assert config["otel_service_name"] == "mcp-prod"
    assert config["otel_metric_export_interval"] == 15000
    assert config["otel_metric_export_timeout"] == 5000
    assert config["otel_exporter_otlp_headers_configured"] is True
    assert "s3cr3t" not in str(payload)


def test_configuration_status_metrics_default_to_off():
    config = get_server_configuration_status(_make_ctx())["configuration"]

    assert config["otel_enabled"] is False
    assert config["otel_exporter_otlp_endpoint"] is None
    assert config["otel_exporter_otlp_headers_configured"] is False


def test_logging_block_passed_through_from_lifespan_context():
    """The tool surfaces whatever shape AppContext.logging_config carries.

    The tool itself has no dependency on the logging module — it just reads
    the dict the host server entrypoint placed on the lifespan context. This
    keeps the tool reusable across MCP server implementations that may use
    different logging stacks.
    """
    logging_snapshot = {
        "level": "DEBUG",
        "sinks": ["file", "stderr"],
        "log_files": {
            "DEBUG": "/var/log/mcp.debug.log",
            "INFO": "/var/log/mcp.info.log",
            "WARNING": "/var/log/mcp.warning.log",
            "ERROR": "/var/log/mcp.error.log",
        },
        "max_bytes": {
            "DEBUG": 1048576,
            "INFO": 1048576,
            "WARNING": 1048576,
            "ERROR": 1048576,
        },
    }
    payload = get_server_configuration_status(
        _make_ctx(logging_config=logging_snapshot)
    )
    assert payload["logging"] == logging_snapshot


def test_logging_block_is_none_when_lifespan_omits_it():
    """A host server that doesn't populate logging_config gets a clean ``None``.

    Decoupling check: a third-party implementation using a different logging
    stack may use a lifespan-context type that doesn't even *declare* a
    ``logging_config`` attribute. ``get_logging_config()`` uses ``getattr``
    with a default, so the tool degrades to ``"logging": null`` without
    raising ``AttributeError``.
    """
    # Build a lifespan_context with no logging_config attribute at all —
    # this exercises the missing-attribute path, not just the value-is-None
    # path. _make_ctx() always sets the field, so we build the ctx by hand.
    lifespan = SimpleNamespace(cluster_provider=None, settings={})
    assert not hasattr(lifespan, "logging_config")
    ctx = cast(
        Context,
        SimpleNamespace(request_context=SimpleNamespace(lifespan_context=lifespan)),
    )

    payload = get_server_configuration_status(ctx)
    assert payload["logging"] is None


def test_logging_block_alongside_existing_configuration_keys():
    """The new logging block is a peer of configuration/connections, not nested."""
    payload = get_server_configuration_status(
        _make_ctx(
            settings={"read_only_mode": True},
            logging_config={"level": "INFO", "sinks": ["stderr"]},
        )
    )
    assert "logging" in payload
    assert "configuration" in payload
    assert "connections" in payload
    # logging is NOT inside configuration — it's a top-level peer.
    assert "logging" not in payload["configuration"]


# ---------------------------------------------------------------------------
# the audit block
# ---------------------------------------------------------------------------


def test_audit_block_reports_the_configuration_and_the_loss_counters():
    """The counters here are the only way an operator learns records were lost.

    README and DOCKER.md both document ``written`` / ``dropped`` /
    ``write_errors`` as that signal, and the whole block was untested:
    dropping ``audit_config`` from the lifespan context, or making
    ``get_audit_config`` return ``None``, passed the entire suite while the
    status tool silently stopped reporting auditing at all.
    """
    config = resolve_audit_config(
        enabled=True,
        sinks="file",
        file="/var/log/cb-mcp/audit.log",
        rotation_max_size_mb=10,
        rotation_interval="1d",
        max_backups=7,
        tool_args=None,
        disabled_events=None,
    )
    ctx = _make_ctx({}, audit_config=config.as_dict())

    sink = _FakeSink(written=10427, dropped=3, write_errors=1)
    try:
        init_audit_for_test(config, sink)
        payload = get_server_configuration_status(ctx)
    finally:
        shutdown_audit()

    audit = payload["audit"]
    assert audit["enabled"] is True
    assert audit["sinks"] == ["file"]
    assert audit["rotation_interval"] == "1d"
    assert audit["max_backups"] == 7
    assert audit["active"] is True
    # The number that matters: a non-zero ``dropped`` is a gap in the trail.
    assert audit["stats"] == {"written": 10427, "dropped": 3, "write_errors": 1}


def test_audit_block_says_inactive_when_nothing_is_being_written():
    config = resolve_audit_config(
        enabled=True,
        sinks="file",
        file="/var/log/cb-mcp/audit.log",
        rotation_max_size_mb=None,
        rotation_interval="0",
        max_backups=1,
        tool_args=None,
        disabled_events=None,
    )
    ctx = _make_ctx({}, audit_config=config.as_dict())

    payload = get_server_configuration_status(ctx)
    audit = payload["audit"]

    # No logger installed: enabled by configuration, inactive in fact. An
    # operator must be able to tell those apart.
    assert audit["enabled"] is True
    assert audit["active"] is False


def test_a_server_without_auditing_reports_a_null_audit_block():
    """``None`` is the right answer both for auditing off and for a host that
    never adopted it: in neither case is anything being recorded."""
    payload = get_server_configuration_status(_make_ctx({}))
    assert payload["audit"] is None
