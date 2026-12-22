"""Reusable Click option stacks shared by every server this package hosts.

Each stack is a group of related flags that can be applied to a command as a
single decorator. Splitting them this way means a second server reuses the
transport, logging, tool-gating and OAuth flags verbatim and only has to
declare the credentials that differ, instead of copying ~35 decorators.

Option *order* here is load-bearing: it determines the order of ``--help``, and
the existing grouping is deliberately interleaved (``--read-only-mode`` sits
between the credentials and the transport flags, and the tool-gating flags sit
between ``--port`` and the logging flags). The stacks below preserve that exact
order rather than regrouping thematically, so ``--help`` is unchanged.
"""

from collections.abc import Callable

import click

from ...utils.cli import (
    EnvAwareBool,
    validate_allowed_hosts,
    validate_allowed_origins,
    validate_log_level,
    validate_log_path,
    validate_log_sinks,
    validate_max_query_result_size,
    validate_scope_label,
)
from ...utils.constants import (
    ALLOWED_OAUTH_ALGORITHMS,
    ALLOWED_TRANSPORTS,
    DEFAULT_AUDIT_ENABLED,
    DEFAULT_AUDIT_FILE,
    DEFAULT_AUDIT_SINKS,
    DEFAULT_AUDIT_TOOL_ARGS,
    DEFAULT_HOST,
    DEFAULT_LOG_BACKUP_COUNT,
    DEFAULT_LOG_LEVEL,
    DEFAULT_LOG_SINKS,
    DEFAULT_MAX_QUERY_RESULT_SIZE,
    DEFAULT_OAUTH_ALGORITHM,
    DEFAULT_OTEL_ENABLED,
    DEFAULT_READ_ONLY_MODE,
    DEFAULT_TRANSPORT,
    DEFAULT_WORKERS,
    SCOPE_READ,
    SCOPE_WRITE,
)


def compose(*decorators: Callable) -> Callable:
    """Combine decorators so they apply as if stacked in source order.

    ``@compose(a, b)`` is equivalent to ``@a`` written above ``@b``. The
    reversal is deliberate: Click appends each option to ``__click_params__``
    and ``Command`` reverses that list, so the *topmost* decorator becomes
    ``params[0]`` and therefore the first row of ``--help``.
    """

    def wrap(f: Callable) -> Callable:
        for decorator in reversed(decorators):
            f = decorator(f)
        return f

    return wrap


credential_options = compose(
    click.option(
        "--connection-string",
        "connection_string",
        envvar="CB_CONNECTION_STRING",
        help="Couchbase connection string (required for operations)",
    ),
    click.option(
        "--username",
        "username",
        envvar="CB_USERNAME",
        help="Couchbase database user (required for operations)",
    ),
    click.option(
        "--password",
        "password",
        envvar="CB_PASSWORD",
        help="Couchbase database password (required for operations)",
    ),
    click.option(
        "--ca-cert-path",
        "ca_cert_path",
        envvar="CB_CA_CERT_PATH",
        help="Path to the server trust store (CA certificate) file. The certificate at this path is used to verify the server certificate during the authentication process.",
    ),
    click.option(
        "--disable-x509-strict",
        "disable_x509_strict",
        envvar="CB_TLS_DISABLE_X509_STRICT",
        type=EnvAwareBool(),
        is_flag=True,
        default=False,
        help="Turn off only the strict X.509 (RFC 5280) check of the server certificate chain on the REST calls; the chain and host name are still verified. Strict checking is on by default. A private CA whose Basic Constraints extension is not marked critical is rejected on Python 3.13 and later; the recommended fix is to reissue the CA. WARNING: setting this is NOT advisable and is entirely at your own risk, as it weakens TLS protection against forged certificates and man-in-the-middle attacks.",
    ),
    click.option(
        "--client-cert-path",
        "client_cert_path",
        envvar="CB_CLIENT_CERT_PATH",
        help="Path to the client certificate file used for mTLS authentication.",
    ),
    click.option(
        "--client-key-path",
        "client_key_path",
        envvar="CB_CLIENT_KEY_PATH",
        help="Path to the client certificate key file used for mTLS authentication. "
        "Must be an unencrypted key: passphrase-protected keys are not supported.",
    ),
)
"""Couchbase cluster credentials and TLS material. Per-server: a server backed by a different service should define its own rather than reuse these."""

read_only_option = compose(
    click.option(
        "--read-only-mode",
        "read_only_mode",
        envvar="CB_MCP_READ_ONLY_MODE",
        type=bool,
        default=DEFAULT_READ_ONLY_MODE,
        help="Enable read-only mode. When True, all write operations (KV and Query) are disabled and KV write tools are not loaded. Set to False to enable write operations.",
    ),
)
"""Whether write tools are loaded at all. Kept separate from the other gating flags to preserve the historical --help ordering."""


def transport_options(*, default_port: int) -> Callable:
    """Transport selection and the network bind address. Shared by every server.

    A factory because the default port is per-server: two servers left on one
    port cannot both bind. Parameterising here rather than resolving later
    keeps the correct value visible in each subcommand's ``--help``.

    Required, matching ``ServerSpec.default_port``: a default here would
    re-open the silent collision the required spec field exists to close.
    """
    return compose(
        click.option(
            "--transport",
            "transport",
            envvar=["CB_MCP_TRANSPORT"],
            type=click.Choice(ALLOWED_TRANSPORTS),
            default=DEFAULT_TRANSPORT,
            help="Transport mode for the server (stdio, http or sse). Default is stdio. OAuth is only honored with http (streamable-http).",
        ),
        click.option(
            "--host",
            "host",
            envvar="CB_MCP_HOST",
            default=DEFAULT_HOST,
            help="Host to run the server on.",
        ),
        click.option(
            "--port",
            "port",
            envvar="CB_MCP_PORT",
            default=default_port,
            help="Port to run the server on.",
        ),
        click.option(
            "--workers",
            "workers",
            envvar="CB_MCP_WORKERS",
            type=click.IntRange(min=1),
            default=DEFAULT_WORKERS,
            help="Number of server worker processes. One process is limited "
            "to about one CPU core by the Python GIL, so raise this to use "
            "more cores. Values above 1 require --transport=http, run in "
            "stateless HTTP mode, and cannot be combined with "
            "--confirmation-required-tools. Workers share one listening "
            "socket, so --host/--port are unchanged.",
        ),
        click.option(
            "--stateless-http",
            "stateless_http",
            envvar="CB_MCP_STATELESS_HTTP",
            type=bool,
            default=None,
            help="Handle each HTTP request with a fresh MCP transport instead "
            "of keeping per-session state. Defaults to true when --workers is "
            "above 1 (required, since sessions are not shared between "
            "processes) and false otherwise. Only honored with "
            "--transport=http; cannot be combined with "
            "--confirmation-required-tools.",
        ),
        click.option(
            "--allowed-origins",
            "allowed_origins",
            envvar="CB_MCP_ALLOWED_ORIGINS",
            show_envvar=True,
            default=None,
            callback=validate_allowed_origins,
            help="Comma-separated origins (scheme://host[:port], for example "
            "https://app.example.com) allowed to call the server over http or "
            "sse; a '*' in the host matches any text. Enforced by FastMCP's "
            "origin guard: a request whose Origin header is not listed is "
            "rejected, but one with no Origin header (most non-browser MCP "
            "clients) is admitted. Unset or empty adds no check. A lone '*' "
            "allows every origin and lets any web page read replies (CORS), "
            "which is risky. Ignored with --transport=stdio. This guards against "
            "malicious web pages, not other clients; it is not "
            "authentication.",
        ),
        click.option(
            "--allowed-hosts",
            "allowed_hosts",
            envvar="CB_MCP_ALLOWED_HOSTS",
            show_envvar=True,
            default=None,
            callback=validate_allowed_hosts,
            help="Comma-separated host names (no scheme or port, for example "
            "mcp.example.com) the server may be reached by over http or sse; a "
            "'*' matches any text. Enforced by FastMCP's Host guard: a request "
            "whose Host header is not listed gets 421, whatever the bind "
            "address. 127.0.0.1, localhost and ::1 are always allowed, and so "
            "is the local address the request arrived on (on a 0.0.0.0 bind, "
            "every address the server is reached on, so a request by IP "
            "gets through even if the IP is not listed); the port is ignored. "
            "It does not restrict Origin; use --allowed-origins for that. "
            "Unset, empty or a lone '*' adds no restriction: Host is not "
            "checked, even on a loopback bind, unless --allowed-origins lists "
            "origins (then, on a loopback bind, Host is limited to loopback "
            "names). Ignored with --transport=stdio. This is DNS-rebinding "
            "protection, not authentication.",
        ),
        # Deliberately hidden and undocumented: an internal tuning knob, not
        # yet part of the supported surface. See cb_mcp.core.serving.
        click.option(
            "--thread-pool-size",
            "thread_pool_size",
            envvar="CB_MCP_THREAD_POOL_SIZE",
            type=click.IntRange(min=1),
            default=None,
            hidden=True,
        ),
    )


tool_gating_options = compose(
    click.option(
        "--disabled-tools",
        "disabled_tools",
        envvar="CB_MCP_DISABLED_TOOLS",
        help="Tools to disable. Accepts comma-separated tool or category names "
        "(e.g., 'tool_1,document-kv') or a file path containing one name per line. "
        "A category name disables every tool in that category.",
    ),
    click.option(
        "--confirmation-required-tools",
        "confirmation_required_tools",
        envvar="CB_MCP_CONFIRMATION_REQUIRED_TOOLS",
        help="Comma-separated tool or category names that require user confirmation "
        "before execution. Also accepts a file path containing one name per line. "
        "Requires the MCP client to support elicitation.",
    ),
    click.option(
        "--operational-insights-query-result-max-size",
        "operational_insights_query_result_max_size",
        envvar="CB_MCP_OPERATIONAL_INSIGHTS_QUERY_RESULT_MAX_SIZE",
        callback=validate_max_query_result_size,
        type=int,
        default=DEFAULT_MAX_QUERY_RESULT_SIZE,
        help="Maximum size, in bytes, of an Operational Insights query "
        "tool's result. Unset means no limit: the full result is returned. "
        "When set, rows are streamed and reading stops once the budget is "
        "reached; the response then reports truncated: true. Values above "
        "4194304 (4 MiB) are clamped to 4 MiB with a warning.",
    ),
)
"""Per-tool opt-outs, confirmation requirements, and the query result budget. Shared by every server."""


def logging_options(*, default_log_file: str) -> Callable:
    """Log level, sinks, and per-level rotation/retention. Shared by every server.

    A factory because the default log file is per-server: two servers sharing
    one base path put two RotatingFileHandlers on the same files, and
    rotation is not multi-process safe.

    Required, matching ``ServerSpec.default_log_file``, for the same reason.
    """
    return compose(
        click.option(
            "--log-level",
            "log_level",
            envvar="CB_MCP_LOG_LEVEL",
            default=DEFAULT_LOG_LEVEL,
            callback=validate_log_level,
            help="Logging level for MCP server and Couchbase SDK. Allowed values: "
            "off, debug, info, warning, error. Use 'off' to disable logging entirely. Invalid values fall "
            "back to the default with an error log entry.",
        ),
        click.option(
            "--log-sinks",
            "log_sinks",
            envvar="CB_MCP_LOG_SINKS",
            default=DEFAULT_LOG_SINKS,
            callback=validate_log_sinks,
            help="Comma-separated list of log sinks. Allowed values: stderr, file. "
            "Include 'file' (optionally with --log-file) to write per-level files; "
            "include 'stderr' to write to the console.",
        ),
        click.option(
            "--log-file",
            "log_file",
            envvar="CB_MCP_LOG_FILE",
            default=default_log_file,
            callback=validate_log_path,
            help="Base file path for the per-level log files. One rotating file is written "
            "per level, derived by inserting the level name: e.g. mcp_server.log -> "
            "mcp_server.debug.log, mcp_server.info.log, mcp_server.warning.log, "
            "mcp_server.error.log (the error file also captures CRITICAL). Only active "
            "when 'file' is in --log-sinks.",
        ),
        click.option(
            "--log-rotation-max-size-mb",
            "log_rotation_max_size_mb",
            envvar="CB_MCP_LOG_ROTATION_MAX_SIZE_MB",
            # Default None so the 1 MB default is applied only when neither this nor the
            # deprecated --log-max-bytes is set.
            #
            # click.FLOAT, not FloatRange(min=0), here and on the four per-level
            # overrides below: an unusable size is warned about and replaced in
            # cb_mcp.utils.logging rather than aborting startup, which is what 0
            # already does. The range check never caught nan or inf anyway --
            # NaN fails every comparison and infinity satisfies >= 0 -- so both
            # reached round() and killed the server (DA-2230).
            type=click.FLOAT,
            default=None,
            help="Global maximum size in MB per-level log file before it rotates, "
            "inherited by every level unless overridden. Default is 1 MB. 0 is invalid "
            "and falls back to the default with a startup warning.",
        ),
        click.option(
            "--log-max-bytes",
            "log_max_bytes",
            envvar="CB_MCP_LOG_MAX_BYTES",
            # DEPRECATED: superseded by --log-rotation-max-size-mb (MB). Still honored in
            # bytes for backward compatibility. Default None so it's only applied when
            # explicitly set; if set alongside --log-rotation-max-size-mb it is ignored.
            type=click.IntRange(min=0),
            default=None,
            help="[DEPRECATED] Global rotation size in bytes; use --log-rotation-max-size-mb "
            "(MB) instead. Still honored for backward compatibility. Ignored when "
            "--log-rotation-max-size-mb is also set. 0 is invalid and falls back to the "
            "default with a startup warning.",
        ),
        click.option(
            "--log-error-rotation-max-size-mb",
            "log_error_rotation_max_size_mb",
            envvar="CB_MCP_LOG_ERROR_ROTATION_MAX_SIZE_MB",
            type=click.FLOAT,
            default=None,
            help="Rotation size in MB for the ERROR log file. Overrides "
            "--log-rotation-max-size-mb for ERROR; inherits it when unset. 0 is invalid and "
            "falls back to the inherited global with a startup warning.",
        ),
        click.option(
            "--log-warning-rotation-max-size-mb",
            "log_warning_rotation_max_size_mb",
            envvar="CB_MCP_LOG_WARNING_ROTATION_MAX_SIZE_MB",
            type=click.FLOAT,
            default=None,
            help="Rotation size in MB for the WARNING log file. Overrides "
            "--log-rotation-max-size-mb for WARNING; inherits it when unset. 0 is invalid "
            "and falls back to the inherited global with a startup warning.",
        ),
        click.option(
            "--log-info-rotation-max-size-mb",
            "log_info_rotation_max_size_mb",
            envvar="CB_MCP_LOG_INFO_ROTATION_MAX_SIZE_MB",
            type=click.FLOAT,
            default=None,
            help="Rotation size in MB for the INFO log file. Overrides "
            "--log-rotation-max-size-mb for INFO; inherits it when unset. 0 is invalid and "
            "falls back to the inherited global with a startup warning.",
        ),
        click.option(
            "--log-debug-rotation-max-size-mb",
            "log_debug_rotation_max_size_mb",
            envvar="CB_MCP_LOG_DEBUG_ROTATION_MAX_SIZE_MB",
            type=click.FLOAT,
            default=None,
            help="Rotation size in MB for the DEBUG log file. Overrides "
            "--log-rotation-max-size-mb for DEBUG; inherits it when unset. 0 is invalid and "
            "falls back to the inherited global with a startup warning.",
        ),
        click.option(
            "--log-retention-backup-count",
            "log_retention_backup_count",
            envvar="CB_MCP_LOG_RETENTION_BACKUP_COUNT",
            # 0 keeps no rotated backups (only the live file); negative is rejected.
            type=click.IntRange(min=0),
            default=DEFAULT_LOG_BACKUP_COUNT,
            help="Number of rotated backup files kept per-level log file, excluding "
            "the live file. Applies to every level unless overridden per level. Set to 0 "
            "to keep only the live file.",
        ),
        click.option(
            "--log-error-retention-backup-count",
            "log_error_retention_backup_count",
            envvar="CB_MCP_LOG_ERROR_RETENTION_BACKUP_COUNT",
            type=click.IntRange(min=0),
            default=None,
            help="Rotated backups kept for the ERROR log file. Overrides "
            "--log-retention-backup-count for ERROR; inherits it when unset.",
        ),
        click.option(
            "--log-warning-retention-backup-count",
            "log_warning_retention_backup_count",
            envvar="CB_MCP_LOG_WARNING_RETENTION_BACKUP_COUNT",
            type=click.IntRange(min=0),
            default=None,
            help="Rotated backups kept for the WARNING log file. Overrides "
            "--log-retention-backup-count for WARNING; inherits it when unset.",
        ),
        click.option(
            "--log-info-retention-backup-count",
            "log_info_retention_backup_count",
            envvar="CB_MCP_LOG_INFO_RETENTION_BACKUP_COUNT",
            type=click.IntRange(min=0),
            default=None,
            help="Rotated backups kept for the INFO log file. Overrides "
            "--log-retention-backup-count for INFO; inherits it when unset.",
        ),
        click.option(
            "--log-debug-retention-backup-count",
            "log_debug_retention_backup_count",
            envvar="CB_MCP_LOG_DEBUG_RETENTION_BACKUP_COUNT",
            type=click.IntRange(min=0),
            default=None,
            help="Rotated backups kept for the DEBUG log file. Overrides "
            "--log-retention-backup-count for DEBUG; inherits it when unset.",
        ),
    )


oauth_options = compose(
    click.option(
        "--oauth-jwks-uri",
        "oauth_jwks_uri",
        envvar="CB_MCP_OAUTH_JWT_JWKS_URI",
        default=None,
        help="JWKS endpoint of the upstream identity provider, used to verify "
        "bearer JWT signatures (e.g. https://auth.example.com/.well-known/jwks.json). "
        "Required to enable OAuth (along with --oauth-issuer and --oauth-audience). "
        "Only honored when --transport=http.",
    ),
    click.option(
        "--oauth-issuer",
        "oauth_issuer",
        envvar="CB_MCP_OAUTH_JWT_ISSUER",
        default=None,
        help="Expected JWT 'iss' claim value. Also advertised as the authorization "
        "server in the protected-resource metadata when --oauth-mcp-base-url is set. "
        "Required to enable OAuth.",
    ),
    click.option(
        "--oauth-audience",
        "oauth_audience",
        envvar="CB_MCP_OAUTH_JWT_AUDIENCE",
        default=None,
        help="Expected JWT 'aud' claim value. Required to enable OAuth.",
    ),
    click.option(
        "--oauth-algorithm",
        "oauth_algorithm",
        envvar="CB_MCP_OAUTH_JWT_ALGORITHM",
        type=click.Choice(ALLOWED_OAUTH_ALGORITHMS),
        default=DEFAULT_OAUTH_ALGORITHM,
        show_default=True,
        help="JWT signing algorithm. One of RS256/384/512, ES256/384/512, PS256/384/512.",
    ),
    click.option(
        "--oauth-mcp-base-url",
        "oauth_mcp_base_url",
        envvar="CB_MCP_OAUTH_MCP_BASE_URL",
        default=None,
        help="Public base URL of this MCP server (e.g. https://api.yourcompany.com). "
        "When set, the server publishes RFC 9728 Protected Resource Metadata at "
        "<base_url>/.well-known/oauth-protected-resource/mcp so PRM-aware clients "
        "can discover the authorization server and perform DCR directly against it. "
        "Optional — omit to run as a JWT-validating resource server only.",
    ),
    click.option(
        "--oauth-scope-read-label",
        "oauth_scope_read",
        envvar="CB_MCP_OAUTH_SCOPE_READ_LABEL",
        default=SCOPE_READ,
        callback=validate_scope_label,
        help="Override the OAuth scope label the server treats as 'read' access. "
        "Use this when your IdP cannot emit the canonical scope form. "
        "The configured value is advertised in PRM and accepted in the token "
        "'scope'/'scp' claims. A blank/invalid value warns and falls back to the "
        "default.",
    ),
    click.option(
        "--oauth-scope-write-label",
        "oauth_scope_write",
        envvar="CB_MCP_OAUTH_SCOPE_WRITE_LABEL",
        default=SCOPE_WRITE,
        callback=validate_scope_label,
        help="Override the OAuth scope label for 'write' access. "
        "Same semantics as --oauth-scope-read-label.",
    ),
)
"""OAuth resource-server configuration. Shared by every server; scope label defaults are per-server."""


cluster_jwt_options = compose(
    click.option(
        "--cluster-jwt-token-url",
        "cluster_jwt_token_url",
        envvar="CB_MCP_CLUSTER_JWT_TOKEN_URL",
        default=None,
        help="Token endpoint of the authorization server the server asks for a "
        "cluster-audienced JWT (e.g. https://auth.example.com/oauth/token). "
        "Setting this, --cluster-jwt-client-id, --cluster-jwt-client-secret and "
        "--cluster-jwt-audience makes the server authenticate to Couchbase with "
        "a JWT obtained via the client-credentials grant instead of a static "
        "username and password. Requires Couchbase Server with JWT "
        "authentication configured for this issuer.",
    ),
    click.option(
        "--cluster-jwt-client-id",
        "cluster_jwt_client_id",
        envvar="CB_MCP_CLUSTER_JWT_CLIENT_ID",
        default=None,
        help="OAuth client id the server authenticates to the authorization "
        "server with. This identity, not a database user, is what the cluster "
        "attributes operations to.",
    ),
    click.option(
        "--cluster-jwt-client-secret",
        "cluster_jwt_client_secret",
        envvar="CB_MCP_CLUSTER_JWT_CLIENT_SECRET",
        default=None,
        help="OAuth client secret for --cluster-jwt-client-id. Prefer the "
        "environment variable over the flag so the secret does not reach the "
        "process table or shell history.",
    ),
    click.option(
        "--cluster-jwt-audience",
        "cluster_jwt_audience",
        envvar="CB_MCP_CLUSTER_JWT_AUDIENCE",
        default=None,
        help="Audience the cluster token is minted for. Must match an audience "
        "configured for this issuer in the cluster's JWT settings.",
    ),
    click.option(
        "--cluster-jwt-scope",
        "cluster_jwt_scope",
        envvar="CB_MCP_CLUSTER_JWT_SCOPE",
        default=None,
        help="Optional scope to request alongside the audience, for "
        "authorization servers that key the cluster token's claims off a "
        "requested scope rather than the audience alone.",
    ),
)
"""Cluster-side JWT configuration: how this server authenticates *to the
cluster*, as distinct from oauth_options above, which is how MCP clients
authenticate to this server. Composed only for servers whose credential
profile sets ``cluster_jwt`` (today: operational), so other servers neither
show these flags nor read the ``CB_MCP_CLUSTER_JWT_*`` variables."""


otel_options = compose(
    click.option(
        "--otel-enabled",
        "otel_enabled",
        envvar="CB_MCP_OTEL_ENABLED",
        type=bool,
        default=DEFAULT_OTEL_ENABLED,
        help="Export OpenTelemetry metrics over OTLP. Off by default. When true, "
        "it also overrides OTEL_SDK_DISABLED, with a warning.",
    ),
    click.option(
        "--otel-exporter-otlp-endpoint",
        "otel_exporter_otlp_endpoint",
        envvar="CB_MCP_OTEL_EXPORTER_OTLP_ENDPOINT",
        default=None,
        help="OTLP/HTTP collector base URL; '/v1/metrics' is appended. Overrides "
        "OTEL_EXPORTER_OTLP_ENDPOINT and OTEL_EXPORTER_OTLP_METRICS_ENDPOINT, "
        "with a warning when they differ.",
    ),
    click.option(
        "--otel-exporter-otlp-headers",
        "otel_exporter_otlp_headers",
        envvar="CB_MCP_OTEL_EXPORTER_OTLP_HEADERS",
        default=None,
        help="Extra headers for the OTLP export request, 'key1=value1,key2=value2' "
        "(typically an API key). Overrides OTEL_EXPORTER_OTLP_HEADERS and "
        "OTEL_EXPORTER_OTLP_METRICS_HEADERS as a whole, with a warning when they "
        "differ. Never logged.",
    ),
    click.option(
        "--otel-service-name",
        "otel_service_name",
        envvar="CB_MCP_OTEL_SERVICE_NAME",
        default=None,
        help="The service.name reported with every metric. Overrides "
        "OTEL_SERVICE_NAME, with a warning when they differ. Default: "
        "couchbase-mcp-server.",
    ),
    click.option(
        "--otel-metric-export-interval",
        "otel_metric_export_interval",
        envvar="CB_MCP_OTEL_METRIC_EXPORT_INTERVAL",
        type=click.IntRange(min=1),
        default=None,
        help="Milliseconds between metric exports. Overrides "
        "OTEL_METRIC_EXPORT_INTERVAL, with a warning when they differ. "
        "Default: 60000.",
    ),
    click.option(
        "--otel-metric-export-timeout",
        "otel_metric_export_timeout",
        envvar="CB_MCP_OTEL_METRIC_EXPORT_TIMEOUT",
        type=click.IntRange(min=1),
        default=None,
        help="Milliseconds allowed for one metric export. Overrides "
        "OTEL_METRIC_EXPORT_TIMEOUT, with a warning when they differ. "
        "Default: 30000.",
    ),
)
"""OpenTelemetry metrics configuration. Each ``CB_MCP_`` name is the standard
OpenTelemetry variable with that prefix, except the on/off switch, which has no
standard equivalent. Metrics are off by default, and every other option
defaults to unset so that, left alone, the standard ``OTEL_*`` variables apply
unchanged. See ``cb_mcp.utils.otel_metrics``."""


audit_options = compose(
    click.option(
        "--audit-log-enabled",
        "audit_log_enabled",
        envvar="CB_MCP_AUDIT_LOG_ENABLED",
        type=bool,
        default=DEFAULT_AUDIT_ENABLED,
        help="Enable audit logging. Applies to both stdio and http transports; the "
        "set of applicable events differs by transport (authorization events are "
        "http-only). Audit output is a separate sink from the --log-* operational "
        "logs, with a stable schema and its own retention. Honored only by servers "
        "that declare an audit package; on a server that does not, the flag "
        "resolves and is reported but nothing is recorded.",
    ),
    click.option(
        "--audit-log-sinks",
        "audit_log_sinks",
        envvar="CB_MCP_AUDIT_LOG_SINKS",
        default=DEFAULT_AUDIT_SINKS,
        help="Comma-separated list of audit sinks. Allowed values: console, file. "
        "Default is console. 'console' writes to stderr — never stdout, which "
        "carries the JSON-RPC protocol under the stdio transport. Include 'file' "
        "with --audit-log-file-path for a deployment that retains records.",
    ),
    click.option(
        "--audit-log-file-path",
        "audit_log_file_path",
        envvar="CB_MCP_AUDIT_LOG_FILE_PATH",
        default=DEFAULT_AUDIT_FILE,
        help="Path to the audit log file. Required when 'file' is in "
        "--audit-log-sinks; if it is missing the server still starts, with the "
        "file sink dropped and an error recorded. Each server process writes its "
        "own file with the host and process id inserted before the extension "
        "(audit.log -> audit.myhost.1234.log), because a single stdio deployment "
        "runs one server process per client and sharing one file between them "
        "would corrupt records.",
    ),
    click.option(
        "--audit-log-rotation-max-size-mb",
        "audit_log_rotation_max_size_mb",
        envvar="CB_MCP_AUDIT_LOG_ROTATION_MAX_SIZE_MB",
        # Deliberately click.FLOAT rather than FloatRange(min=0): a bad audit
        # setting is reported and replaced, never fatal, so the range check is
        # left to _resolve_size_mb, which warns and falls back to the default.
        # FloatRange would reject a negative here with exit 2, before any audit
        # code runs -- and it never caught nan or inf anyway, since NaN fails
        # every comparison and infinity satisfies >= 0 (DA-2230).
        type=click.FLOAT,
        default=None,
        help="Maximum size in MB the live audit file may reach before it rotates. "
        "Default is 10 MB. 0 turns size-based rotation off; combined with an "
        "interval of 0 that gives a single unbounded file. An unusable value "
        "falls back to the default with a startup warning.",
    ),
    click.option(
        "--audit-log-rotation-interval",
        "audit_log_rotation_interval",
        envvar="CB_MCP_AUDIT_LOG_ROTATION_INTERVAL",
        default=None,
        help="Age the live audit file may reach before it rotates, as "
        "<value><unit> where the unit is 'd' (24 hours) or 'w' (7 days) — e.g. "
        "1d, 30d, 1w, 8w. Default is 1d. 0 turns interval-based rotation off. "
        "Size and interval are independent: whichever falls due first rotates "
        "the file.",
    ),
    click.option(
        "--audit-log-retention-max-backups",
        "audit_log_retention_max_backups",
        envvar="CB_MCP_AUDIT_LOG_RETENTION_MAX_BACKUPS",
        type=click.IntRange(min=0),
        default=None,
        help="Number of rotated audit files retained, excluding the live file. "
        "Default is 10. Rotated files are gzipped and named with the UTC rotation "
        "time. Set to 0 to keep no backups at all: the live file is truncated at "
        "each rotation, so it stays bounded and nothing older is kept.",
    ),
    click.option(
        "--audit-log-tool-args",
        "audit_log_tool_args",
        envvar="CB_MCP_AUDIT_LOG_TOOL_ARGS",
        type=bool,
        default=DEFAULT_AUDIT_TOOL_ARGS,
        help="Record tool argument values in the audit log. Off by default: there "
        "is no redaction capability in this release, so enabling this writes "
        "arguments verbatim, including the full document bodies passed to "
        "document-write tools. Review the audit file's retention and access "
        "controls before enabling it.",
    ),
    click.option(
        "--audit-log-disabled-events",
        "audit_log_disabled_events",
        envvar="CB_MCP_AUDIT_LOG_DISABLED_EVENTS",
        default=None,
        help="Audit events to suppress. Accepts comma-separated numeric event "
        "ids (e.g. '61490,61492'), or a file path with one id per line. Ids are "
        "listed in the audit descriptor. Only filterable events can be "
        "suppressed: write and security events are always recorded, and an "
        "attempt to disable one is refused with a warning.",
    ),
)
"""Audit sink configuration. Shared by every server; honored where a spec declares an audit package."""
embedding_options = compose(
    click.option(
        "--embedding-model-provider",
        "embedding_provider",
        envvar="CB_MCP_EMBEDDING_MODEL_PROVIDER",
        type=click.Choice(
            ["capella", "openai", "cohere", "voyage", "bedrock"], case_sensitive=False
        ),
        default=None,
        help="Embedding provider for run_vector_query / run_vector_search. "
        "Unset disables both tools' embedding step until configured (they stay "
        "registered and fail with an actionable error at call time, not at startup).",
    ),
    click.option(
        "--embedding-model",
        "embedding_model",
        envvar="CB_MCP_EMBEDDING_MODEL",
        default=None,
        help="Model name/ID for the configured embedding provider.",
    ),
    click.option(
        "--embedding-model-api-key",
        "embedding_api_key",
        envvar="CB_MCP_EMBEDDING_MODEL_API_KEY",
        default=None,
        help="API key for the configured embedding provider. Not used by bedrock "
        "(uses the AWS credential chain / --embedding-model-aws-* instead).",
    ),
    click.option(
        "--embedding-model-endpoint",
        "embedding_endpoint",
        envvar="CB_MCP_EMBEDDING_MODEL_ENDPOINT",
        default=None,
        help="Base URL override for the configured embedding provider (e.g. an "
        "OpenAI-compatible local server, or a Capella Model Service deployment's "
        "own URL — required when --embedding-model-provider=capella).",
    ),
    click.option(
        "--embedding-model-aws-access-key-id",
        "embedding_aws_access_key_id",
        envvar="CB_MCP_EMBEDDING_MODEL_AWS_ACCESS_KEY_ID",
        default=None,
        help="AWS access key ID, bedrock provider only. Omit to use the default "
        "AWS credential chain.",
    ),
    click.option(
        "--embedding-model-aws-secret-access-key",
        "embedding_aws_secret_access_key",
        envvar="CB_MCP_EMBEDDING_MODEL_AWS_SECRET_ACCESS_KEY",
        default=None,
        help="AWS secret access key, bedrock provider only.",
    ),
    click.option(
        "--embedding-model-aws-region",
        "embedding_aws_region",
        envvar="CB_MCP_EMBEDDING_MODEL_AWS_REGION",
        default=None,
        help="AWS region, bedrock provider only. Falls back to the AWS SDK's own "
        "region resolution if unset.",
    ),
)
"""Embedding-provider configuration for the vector search tools. Server-agnostic
(unlike credential_options), so it is composed the same way for every server even
though only the operational server currently registers tools that read it."""
