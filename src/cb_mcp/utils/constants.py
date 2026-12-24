# MCP Server Constants
#
# These two were historically one name doing three jobs. They are split because
# the jobs have different compatibility contracts:
#
# LOGGER_ROOT is the single logger the per-level rotating handlers attach to
# (see configure_logging). Every module's logger must be this or a descendant,
# or it receives no handlers. It is operator-facing — it appears as %(name)s in
# every log line and in support runbooks — and additional servers should nest
# *under* it rather than start a second tree, so one --log-file scheme keeps
# working.
LOGGER_ROOT = "couchbase"

# Namespace for this package's own loggers, a child of LOGGER_ROOT so the
# handlers attached at the root still see them. Shared modules log directly
# under it; a server's own modules nest one level further (see
# ServerSpec.logger_namespace).
LOGGER_NAMESPACE = f"{LOGGER_ROOT}.mcp"

# Root of FastMCP's own logger tree. FastMCP configures it at import time with
# its own handlers and propagate=False, so records there never reach the
# handlers attached under LOGGER_ROOT; logging.py reaches it by name to hold it
# to the same traceback rule.
FASTMCP_LOGGER_ROOT = "fastmcp"

# Default Configuration Values shared by every server. Anything that differs
# per server — the default port and log file — belongs in that server's own
# constants module (see ServerSpec.default_port / default_log_file), not here:
# a shared default for either would make a collision between two servers the
# silent path.
DEFAULT_READ_ONLY_MODE = True
DEFAULT_TRANSPORT = "stdio"
DEFAULT_HOST = "127.0.0.1"
# Server processes serving the streamable HTTP transport. One process is
# capped at about one CPU core by the GIL, so raising this is how a server
# uses more than one core; see cb_mcp.core.serving.
DEFAULT_WORKERS = 1

# Query result size budget (Operational Insights only)
#
# When set, the Operational Insights query tools stream rows from the cluster
# and stop once the serialized result reaches this many bytes, rather than
# buffering an unbounded result set (see cb_mcp.utils.query_limits). The budget
# is measured in *serialized JSON bytes* because what it protects is the payload
# sent to the MCP client and, through it, the model's context window — neither
# of which cares about Python's in-memory representation.
#
# There is deliberately NO default: unset means no truncation, matching the
# behaviour before the budget existed. Capping results is a decision an operator
# makes for their deployment, not something the server imposes — a silent 15 kB
# ceiling would have surprised anyone whose queries legitimately return more.
DEFAULT_MAX_QUERY_RESULT_SIZE: int | None = None

# Hard ceiling on a *configured* value. Above this it is clamped (with a
# warning) rather than rejected: these servers are usually configured through
# container environment variables, where a startup failure takes the whole
# deployment down while a clamp merely caps a result set.
MAX_MAX_QUERY_RESULT_SIZE = 4 * 1024 * 1024  # 4 MB

# No floor: 0 is a real budget of zero bytes, and any positive value is honoured
# as given. A budget smaller than a single row yields no rows, which is reported
# explicitly ("the first row alone exceeds the N-byte limit... matching rows
# exist but are too wide to return") rather than looking like an empty result.
MIN_MAX_QUERY_RESULT_SIZE = 0

# Upper bound on the length of an error message returned to the MCP client (see
# cb_mcp.utils.responses.error_message). A server error is ~100-200 characters;
# this only bites on unexpected non-SDK exceptions that embed large payloads.
# Longer text is cut and marked "... [truncated]".
MAX_ERROR_MESSAGE_LENGTH = 500

# Allowed Transport Types
ALLOWED_TRANSPORTS = ["stdio", "http", "sse"]
NETWORK_TRANSPORTS = ["http", "sse"]
NETWORK_TRANSPORTS_SDK_MAPPING = {
    "http": "streamable-http",
    "sse": "sse",
}

# Liveness endpoint served alongside the MCP endpoint on network transports,
# for container orchestrators and load balancers. See cb_mcp.core.app.
HEALTH_CHECK_PATH = "/health"

# The MCP spec ties OAuth to streamable-HTTP transport specifically (not SSE),
# so we gate the OAuth wiring strictly on this transport name. SSE is a
# network transport but is explicitly out of scope for OAuth in this build.
STREAMABLE_HTTP_TRANSPORT = "http"

# Logging Configuration
# Change this to DEBUG, WARNING, ERROR as needed
DEFAULT_LOG_LEVEL = "INFO"
# Rotation sizes are configured in MB and converted to bytes with this factor.
BYTES_PER_MB = 1024 * 1024
# Effective rotation size when no size variable is set, and the fallback for an
# invalid 0.
DEFAULT_LOG_MAX_BYTES = 1 * BYTES_PER_MB  # 1 MB
# Rotated backups kept per level when no retention variable is set; 0 keeps only
# the live file.
DEFAULT_LOG_BACKUP_COUNT = 1
ALLOWED_LOG_LEVELS = ("OFF", "TRACE", "DEBUG", "INFO", "WARNING", "ERROR")
DEFAULT_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
# ISO 8601 local time with UTC offset (e.g. 2026-06-09T18:08:49+0530).
# Milliseconds are intentionally omitted; we can switch to a sub-second
# format later via a custom Formatter if support diagnostics need it.
DEFAULT_LOG_DATEFMT = "%Y-%m-%dT%H:%M:%S%z"
ALLOWED_LOG_SINKS = ("stderr", "file")
DEFAULT_LOG_SINKS = "stderr"
# Last-resort filename when file logging is active but no path reached
# configure_logging at all. The per-level files derive from it by inserting
# the level name (mcp_server.log -> mcp_server.info.log, ...).
#
# This is NOT any server's default. Each server declares its own via
# ServerSpec.default_log_file, and the CLI wires that as the --log-file
# Click default, so this value is only reached by a host that calls
# configure_logging directly without one. Named for that role rather than
# "DEFAULT_" so it cannot be mistaken for the operational server's default
# again — it shares that value by history, not by contract.
FALLBACK_LOG_FILE = "mcp_server.log"

# OpenTelemetry metrics are opt-in: nothing is exported unless an operator
# turns them on with CB_MCP_OTEL_ENABLED.
DEFAULT_OTEL_ENABLED = False

# Audit Logging Configuration
# Audit is a separate sink from the CB_MCP_LOG_* operational logs: it
# guarantees a stable schema, completeness for non-filterable events, and is
# sensitive by default. Opt-in — an operator must enable it, and name a file if
# the file sink is selected.
DEFAULT_AUDIT_ENABLED = False
# Where audit records go. Comma-separated, same shape as CB_MCP_LOG_SINKS.
# "console" is the default because it needs no configuration and makes an
# enabled audit visible immediately; "file" is what a real deployment uses.
#
# "console" writes to **stderr**, never stdout: under the stdio transport
# stdout carries the JSON-RPC protocol, and a single audit line written there
# would corrupt the client's stream. The name follows the PRD; the stream
# follows the protocol.
ALLOWED_AUDIT_SINKS = ("console", "file")
DEFAULT_AUDIT_SINKS = "console"
# No default path: selecting the file sink without naming a file is a
# configuration error that is reported at startup, leaving the file sink off
# rather than aborting.
DEFAULT_AUDIT_FILE = None
# Rotation size per audit file, in MB. 0 is valid and turns size-based rotation
# off entirely.
DEFAULT_AUDIT_ROTATION_MAX_SIZE_MB = 10.0
# Age the live audit file may reach before it rotates, as <value><unit> where
# the unit is "d" (24 hours) or "w" (7 days). 0 is valid and turns
# interval-based rotation off entirely. Size and interval rotation are
# independent: either, both, or neither may be active.
DEFAULT_AUDIT_ROTATION_INTERVAL = "1d"
# Rotated backups retained per audit file, excluding the live file. 0 is valid
# and keeps only the live file.
DEFAULT_AUDIT_MAX_BACKUPS = 10
# Tool argument values are sensitive: document-write tools carry entire
# document bodies. There is no redaction capability in this release, so the
# default is off and enabling it emits a startup warning.
DEFAULT_AUDIT_TOOL_ARGS = False
# Seconds per interval unit. "d" is 24 hours and "w" is 7 days, exactly as the
# PRD defines them; no month or year unit exists, because neither has a fixed
# length and an audit retention window must be arithmetic, not calendrical.
AUDIT_INTERVAL_UNIT_SECONDS = {"d": 86_400, "w": 604_800}

# QE / development escape hatch. Setting this environment variable to a
# positive number of seconds replaces the resolved rotation interval, so a
# rotation that is documented in days can be observed in a test run that lasts
# a minute. Deliberately environment-only and deliberately not a CLI flag: it
# is not a supported operator setting, it does not appear in --help, and
# enabling it emits a WARNING on every startup that names it. "0" and anything
# unparseable leave the configured interval untouched.
DEBUG_AUDIT_ROTATION_INTERVAL_SECONDS_ENV = (
    "_CB_MCP_AUDIT_LOG_ROTATION_INTERVAL_SECONDS"
)

# OAuth Scopes
# Tokens carrying SCOPE_READ may call read-only tools (including SQL++ query,
# which is classified read-only at startup and runtime-gated by
# read_only_mode). Tokens carrying SCOPE_WRITE may call write tools (KV
# mutations and index management) only. Both scopes are required for full
# access; the model is deliberately strict — SCOPE_WRITE alone cannot reach
# read tools or SQL++.
SCOPE_READ = "couchbase-mcp:read"
SCOPE_WRITE = "couchbase-mcp:write"

# JWT signing algorithms permitted by JWTVerifier (FastMCP supports HS* too,
# but we restrict to asymmetric per spec since JWKS-based verification is the
# intended deployment).
ALLOWED_OAUTH_ALGORITHMS = [
    "RS256",
    "RS384",
    "RS512",
    "ES256",
    "ES384",
    "ES512",
    "PS256",
    "PS384",
    "PS512",
]
DEFAULT_OAUTH_ALGORITHM = "RS256"

# Clock-skew tolerance applied to the nbf and iat checks in
# CouchbaseJWTVerifier. Matches FastMCP 4.x's own nbf tolerance. Not operator-
# configurable: a knob here would let a deployment widen the window in which a
# not-yet-valid token is accepted. Host clocks are an NTP problem.
OAUTH_CLOCK_SKEW_LEEWAY_SECONDS = 30

# --- Cluster-side JWT authentication ----------------------------------------
# These govern the second auth hop: how this server authenticates *to the
# Couchbase cluster*, as distinct from the OAuth settings above, which govern
# how MCP clients authenticate to this server.

# Seconds before a cluster token's `exp` at which it is treated as expired and
# renewed. Covers clock skew between this host and the authorization server
# plus the round trip of the renewal itself.
CLUSTER_JWT_REFRESH_SKEW_SECONDS = 60

# Assumed lifetime when an authorization server omits `expires_in`. Short on
# purpose: an over-long guess would keep a dead token in use, while an early
# renewal costs one extra token request.
CLUSTER_JWT_ASSUMED_TTL_SECONDS = 300

# How long to wait on the authorization server's token endpoint.
CLUSTER_JWT_TOKEN_REQUEST_TIMEOUT_SECONDS = 10

CLUSTER_JWT_GRANT_CLIENT_CREDENTIALS = "client_credentials"

# RFC 8693 token exchange: the incoming MCP token (JWT1) is exchanged for a
# cluster-audienced token (JWT2) carrying the same subject.
CLUSTER_JWT_GRANT_TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"  # noqa: S105 - protocol identifier, not a secret
CLUSTER_JWT_TOKEN_TYPE_ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"  # noqa: S105 - protocol identifier, not a secret

# How the cluster token is obtained. Not configured directly: it follows from
# MCP OAuth. With OAuth on, each caller's token is exchanged (token_exchange,
# one identity per end user). With OAuth off there is no user token, so the
# server uses client credentials (one application identity).
CLUSTER_JWT_MODE_CLIENT_CREDENTIALS = "client_credentials"
CLUSTER_JWT_MODE_TOKEN_EXCHANGE = "token_exchange"  # noqa: S105 - protocol identifier, not a secret

# Token exchange keeps one cluster connection per user. These bound them.
# Fixed values for now, deliberately not exposed as settings.
#
# A user's connection is closed once it has gone unused this long. Longer than
# the pauses inside an agent session (a person reading or thinking); a user
# who returns after it pays one reconnect, about a second.
CLUSTER_JWT_CONNECTION_IDLE_TIMEOUT_SECONDS = 1800
# At most this many per-user connections per process. When a new user would
# exceed it, the least recently used connection is closed. Each connection is
# a full SDK cluster (sockets to every node, I/O threads, buffers: a few MB),
# so 100 keeps a process to a few hundred MB, well within a cluster's
# per-node connection limits.
CLUSTER_JWT_MAX_CONNECTIONS = 100
# The cap only evicts a connection unused for at least this long. The provider
# hands a connection to a tool but is not told when the tool finishes, so a
# recently used connection may still be serving a query; when every candidate
# is that recent, the cap is exceeded (with a warning) rather than closing one.
CLUSTER_JWT_EVICTION_MIN_IDLE_SECONDS = 300
# Idle connections are looked for at most this often, on an incoming call: no
# background thread. A new user arriving at the cap is checked immediately.
CLUSTER_JWT_CONNECTION_SWEEP_INTERVAL_SECONDS = 60
# Per-user locks are drawn from a fixed pool of this many, by hash, so memory
# does not grow with every user ever seen. Two users sharing a lock only
# serialize their token exchange / connection setup, never their queries.
CLUSTER_JWT_LOCK_STRIPES = 64
