"""Typed views over this host's parsed Click parameters.

``mcp_server.py`` declares the flags; this module is the mechanical half of
turning them into configuration. Click hands a command body a flat
``dict[str, Any]`` of ~33 entries keyed by long strings. Read straight, that
mapping is unreadable at the point of use and unverifiable anywhere: a typo in
``params["log_warning_retention_backup_count"]`` is a KeyError at startup, and
nothing says which flags belong together.

So each option stack in ``cb_mcp.core.cli.options`` gets exactly one frozen
dataclass here, with a ``from_click`` classmethod that performs every lookup
for that stack in one place. The grouping mirrors the option stacks one-to-one
on purpose: if a flag is added to a stack, the class that has to learn about it
is the one named after that stack.

This module also owns the two other mechanical jobs: composing the seven stacks
into one ``server_options`` decorator, and assembling the ``settings`` mapping.
``settings`` is a wire contract — the env-info diagnostic record, the
``get_server_configuration_status`` tool and every provider read it by key — so
the assembly is written as one literal whose keys can be diffed at a glance,
not accumulated across the file.

A deliberate, named exception to CONTRIBUTING.md's "Host-agnostic design"
rule: "don't read CLI/env configuration inside ``cb_mcp``; that belongs to the
host (``src/mcp_server.py`` and ``src/providers/``)." This module's whole job
is turning parsed CLI params into configuration, which is exactly that. It
lives here instead of in ``src/providers/`` anyway, by deliberate choice, so
that "helper code should be grouped with other helper code" wins over the
host/library boundary for this one file. Consequence to hold onto: nothing
under ``cb_mcp`` other than ``mcp_server.py`` (the host) may import this
module — it is not part of the reusable surface a managed host can rely on,
and it must never be re-exported from ``cb_mcp/utils/__init__.py``, or every
other ``cb_mcp`` consumer would inherit a dependency on Click.

Deliberately not here: anything a reader needs in order to understand *what
the servers are*. That story stays in ``mcp_server.py``.
"""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import click
from fastmcp.server.auth import AuthProvider

from ..audit.config import ResolvedAuditConfig, resolve_audit_config
from ..auth import OAuthConfigError, resolve_oauth
from ..cluster_auth import ClusterAuthConfigError, ClusterJwtConfig, resolve_cluster_jwt
from ..core.cli.options import (
    audit_options,
    cluster_jwt_options,
    compose,
    credential_options,
    embedding_options,
    logging_options,
    oauth_options,
    otel_options,
    read_only_option,
    tool_gating_options,
    transport_options,
)
from ..core.origin_guard import parse_allowed_hosts, parse_allowed_origins
from ..core.serving import ServingConfig
from ..core.spec import Deployment, ServerSpec
from ..servers.agent_memory.cli import (
    agent_memory_credential_options,
    resolve_agent_memory_settings,
)
from ..servers.operational_insights.cli import (
    operational_insights_credential_options,
    resolve_operational_insights_settings,
    warn_about_operational_insights_settings,
)
from ..tool_registration import prepare_tools_for_registration
from .logging import (
    ParsedLogLevel,
    ParsedLogSinks,
    configure_logging,
    get_resolved_logging_config,
)
from .query_limits import clamp_max_query_result_size

__all__ = [
    "AGENT_MEMORY_CREDENTIALS",
    "CLUSTER_CREDENTIALS",
    "INSIGHTS_CREDENTIALS",
    "CliParams",
    "CredentialProfile",
    "EmbeddingParams",
    "GatedTools",
    "build_settings",
    "decode_worker_config",
    "encode_worker_config",
    "gate_tools",
    "resolve_deployment_for",
    "resolved_logging_snapshot",
    "server_options",
]


class CredentialProfile(NamedTuple):
    """One server's credential flags: the Click stack, and the settings keys it fills.

    The two halves are bound together because they must agree and there is no
    type that can enforce it: ``options`` decides which ``params`` keys exist,
    ``settings_keys`` decides which of them reach ``settings``. Naming a key
    the stack does not declare is a KeyError at startup; *omitting* one is
    worse — silent, and it drops a field out of the support-bundle diagnostic.
    Declaring both in one constant makes them a single edit.
    """

    options: Callable
    settings_keys: tuple[str, ...]
    #: Optional: replaces raw values in the slice with the ones the server
    #: uses. Must not log — it runs before logging is configured.
    resolve: Callable[[Mapping[str, Any]], dict[str, Any]] | None = None
    #: Optional: logs what ``resolve`` replaced. Called once logging is up.
    log_warnings: Callable[[Mapping[str, Any]], None] | None = None
    #: Whether this server can authenticate to its cluster with a JWT instead
    #: of these credentials. Only then does it get the ``--cluster-jwt-*``
    #: flags; a server that cannot use them never sees them, so a shared
    #: environment carrying ``CB_MCP_CLUSTER_JWT_*`` cannot affect it.
    cluster_jwt: bool = False

    def _raw_settings(self, params: Mapping[str, Any]) -> dict[str, Any]:
        return {key: params[key] for key in self.settings_keys}

    def settings_from(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """The credential slice of ``settings``, in declaration order."""
        settings = self._raw_settings(params)
        return self.resolve(settings) if self.resolve else settings

    def warn_about(self, params: Mapping[str, Any]) -> None:
        """Log the warnings ``settings_from`` held back. Call after ``LoggingParams.apply``."""
        if self.log_warnings:
            self.log_warnings(self._raw_settings(params))


CLUSTER_CREDENTIALS = CredentialProfile(
    options=credential_options,
    settings_keys=(
        "connection_string",
        "username",
        "password",
        "ca_cert_path",
        "disable_x509_strict",
        "client_cert_path",
        "client_key_path",
    ),
    cluster_jwt=True,
)

#: Operational Insights speaks HTTP(S) rather than ``couchbase://``, but
#: supports the same mTLS client-certificate material as the operational
#: cluster (plus a password for encrypted keys/PKCS#12 bundles, which the
#: operational SDK's ``CertificateAuthenticator`` has no equivalent of).
#: ``ServerSpec.secret_settings_keys`` for this server classifies
#: ``client_cert_path``/``client_key_path``/``client_cert_password``, so
#: adding a key here without also adding it there would be an unclassified
#: settings key (test_settings_classification).
INSIGHTS_CREDENTIALS = CredentialProfile(
    options=operational_insights_credential_options,
    settings_keys=(
        "connection_string",
        "username",
        "password",
        "ca_cert_path",
        "client_cert_path",
        "client_key_path",
        "client_cert_password",
        "operational_insights_async_query_result_timeout",
    ),
    resolve=resolve_operational_insights_settings,
    log_warnings=warn_about_operational_insights_settings,
)

#: The Agent Memory server's backend endpoint and hop-2 credential (an API
#: key, or client credentials), plus how it turns the caller's OAuth token
#: into an Agent Memory user. ``resolve`` checks the credential settings at
#: startup and adds the resolved ``agent_memory_auth_mode``. The spec
#: classifies every key here (the API key and client secret as secrets), so
#: adding a key means classifying it there too (test_settings_classification).
AGENT_MEMORY_CREDENTIALS = CredentialProfile(
    options=agent_memory_credential_options,
    settings_keys=(
        "agent_memory_url",
        "agent_memory_api_key",
        "agent_memory_token_url",
        "agent_memory_client_id",
        "agent_memory_client_secret",
        "agent_memory_audience",
        "agent_memory_scope",
        "agent_memory_user_claim",
        "agent_memory_jit_user_creation",
    ),
    resolve=resolve_agent_memory_settings,
)


@dataclass(frozen=True)
class TransportParams:
    """Where the server listens, if it listens, and how it is served.

    ``stateless_http`` is ``None`` when the operator did not set it, meaning
    "decide from the worker count"; ``cb_mcp.core.serving.resolve_serving``
    turns it into a concrete bool. ``thread_pool_size`` comes from a hidden
    flag and is ``None`` unless set.
    """

    transport: str
    host: str
    port: int
    workers: int
    stateless_http: bool | None
    thread_pool_size: int | None
    #: Normalized origin allow-list; empty means every origin is admitted.
    allowed_origins: tuple[str, ...] = ()
    #: Normalized Host allow-list; empty means no host restriction is added.
    allowed_hosts: tuple[str, ...] = ()

    @classmethod
    def from_click(cls, params: Mapping[str, Any]) -> "TransportParams":
        return cls(
            transport=params["transport"],
            host=params["host"],
            port=params["port"],
            workers=params["workers"],
            stateless_http=params["stateless_http"],
            thread_pool_size=params["thread_pool_size"],
            # Already validated by the Click callback, so this cannot raise.
            allowed_origins=parse_allowed_origins(params["allowed_origins"]),
            allowed_hosts=parse_allowed_hosts(params["allowed_hosts"]),
        )


@dataclass(frozen=True)
class GatingParams:
    """What the server will let a tool do: read-only mode, the opt-out lists, and the result budget.

    The two lists stay as the operator typed them (comma-separated names or a
    file path); ``prepare_tools_for_registration`` parses and validates them
    against the tools that actually loaded.

    ``max_query_result_size`` rides here rather than in its own params class
    because it shares the others' role — a limit on what a registered tool may
    do — and because it is declared in the same Click stack. It arrives already
    clamped here, silently: ``from_click`` runs before logging is configured,
    so the clamp warning is emitted by :meth:`warn_if_clamped` once it is.
    """

    read_only_mode: bool
    disabled_tools: str | None
    confirmation_required_tools: str | None
    max_query_result_size: int | None
    #: The value as the operator gave it, before clamping; only used to warn.
    max_query_result_size_requested: int | None = None

    def warn_if_clamped(self) -> None:
        """Log the clamp warning through the configured sinks.

        Call after ``LoggingParams.apply``. A no-op when nothing was clamped.
        """
        if self.max_query_result_size_requested is not None:
            clamp_max_query_result_size(self.max_query_result_size_requested)

    @classmethod
    def from_click(cls, params: Mapping[str, Any]) -> "GatingParams":
        requested = params["operational_insights_query_result_max_size"]
        return cls(
            read_only_mode=params["read_only_mode"],
            disabled_tools=params["disabled_tools"],
            confirmation_required_tools=params["confirmation_required_tools"],
            max_query_result_size=(
                None
                if requested is None
                else clamp_max_query_result_size(requested, warn=False)
            ),
            max_query_result_size_requested=requested,
        )


@dataclass(frozen=True)
class OAuthParams:
    """OAuth resource-server coordinates. Non-secret: JWTs are verified against a public JWKS.

    Field names follow the *settings* keys, not the Click param names, because
    two of them disagree: the flags are ``--oauth-scope-read-label`` /
    ``--oauth-scope-write-label`` while Click stores them as ``oauth_scope_read``
    / ``oauth_scope_write``. ``from_click`` below is the single place that
    translation happens.
    """

    jwks_uri: str | None
    issuer: str | None
    audience: str | None
    algorithm: str
    mcp_base_url: str | None
    scope_read_label: str
    scope_write_label: str

    @classmethod
    def from_click(cls, params: Mapping[str, Any]) -> "OAuthParams":
        return cls(
            jwks_uri=params["oauth_jwks_uri"],
            issuer=params["oauth_issuer"],
            audience=params["oauth_audience"],
            algorithm=params["oauth_algorithm"],
            mcp_base_url=params["oauth_mcp_base_url"],
            scope_read_label=params["oauth_scope_read"],
            scope_write_label=params["oauth_scope_write"],
        )

    def as_settings(self, *, enabled: bool) -> dict[str, Any]:
        """The OAuth slice of ``settings``.

        ``enabled`` is passed in rather than derived from these fields:
        ``resolve_oauth`` returns ``None`` for non-http transports even when
        every JWT setting is present, and the diagnostic record must report
        whether OAuth is *active*, not whether it was configured.
        """
        return {
            "oauth_enabled": enabled,
            "oauth_jwks_uri": self.jwks_uri,
            "oauth_issuer": self.issuer,
            "oauth_audience": self.audience,
            "oauth_algorithm": self.algorithm,
            "oauth_mcp_base_url": self.mcp_base_url,
            "oauth_scope_read_label": self.scope_read_label,
            "oauth_scope_write_label": self.scope_write_label,
        }


@dataclass(frozen=True)
class ClusterJwtParams:
    """Coordinates for the cluster hop's JWT (client credentials or token exchange).

    Unlike :class:`OAuthParams` this carries a real secret, so ``as_settings``
    is the only place the value is handed on and
    ``cb_mcp.utils.environment`` classifies it presence-only.
    """

    token_url: str | None
    client_id: str | None
    client_secret: str | None
    audience: str | None
    scope: str | None

    @classmethod
    def from_click(cls, params: Mapping[str, Any]) -> "ClusterJwtParams":
        return cls(
            token_url=params["cluster_jwt_token_url"],
            client_id=params["cluster_jwt_client_id"],
            client_secret=params["cluster_jwt_client_secret"],
            audience=params["cluster_jwt_audience"],
            scope=params["cluster_jwt_scope"],
        )

    def as_settings(self, *, enabled: bool, mode: str | None) -> dict[str, Any]:
        """The cluster-JWT slice of ``settings``.

        ``enabled`` and ``mode`` come from :meth:`CliParams.resolve_cluster_auth`,
        which decides whether cluster JWT is active and, from whether MCP OAuth
        is on, which grant it uses; the raw fields alone cannot say either.
        """
        return {
            "cluster_jwt_enabled": enabled,
            "cluster_jwt_token_url": self.token_url,
            "cluster_jwt_client_id": self.client_id,
            "cluster_jwt_client_secret": self.client_secret,
            "cluster_jwt_audience": self.audience,
            "cluster_jwt_scope": self.scope,
            "cluster_jwt_mode": mode,
        }


@dataclass(frozen=True)
class EmbeddingParams:
    """The seven CB_MCP_EMBEDDING_MODEL_* flags, resolved. All optional — see embedding_options
    in core/cli/options.py; validated at tool-call time, not CLI-parse time,
    since embedding config is unused unless run_vector_query /
    run_vector_search are actually called.
    """

    provider: str | None
    model: str | None
    api_key: str | None
    endpoint: str | None
    aws_access_key_id: str | None
    aws_secret_access_key: str | None
    aws_region: str | None

    @classmethod
    def from_click(cls, params: Mapping[str, Any]) -> "EmbeddingParams":
        return cls(
            provider=params["embedding_provider"],
            model=params["embedding_model"],
            api_key=params["embedding_api_key"],
            endpoint=params["embedding_endpoint"],
            aws_access_key_id=params["embedding_aws_access_key_id"],
            aws_secret_access_key=params["embedding_aws_secret_access_key"],
            aws_region=params["embedding_aws_region"],
        )

    def as_settings(self) -> dict[str, Any]:
        """The embedding slice of ``settings``."""
        return {
            "embedding_provider": self.provider,
            "embedding_model": self.model,
            "embedding_api_key": self.api_key,
            "embedding_endpoint": self.endpoint,
            "embedding_aws_access_key_id": self.aws_access_key_id,
            "embedding_aws_secret_access_key": self.aws_secret_access_key,
            "embedding_aws_region": self.aws_region,
        }


@dataclass(frozen=True)
class OtelParams:
    """The ``CB_MCP_OTEL_*`` flags, resolved. Metrics are off unless ``enabled``;
    every other field is ``None`` when the operator did not set it, so the
    standard ``OTEL_*`` variables apply; see
    ``cb_mcp.otel.provider`` for the precedence rules.
    """

    enabled: bool
    endpoint: str | None
    headers: str | None
    service_name: str | None
    export_interval: int | None
    export_timeout: int | None

    @classmethod
    def from_click(cls, params: Mapping[str, Any]) -> "OtelParams":
        return cls(
            enabled=params["otel_enabled"],
            endpoint=params["otel_exporter_otlp_endpoint"],
            headers=params["otel_exporter_otlp_headers"],
            service_name=params["otel_service_name"],
            export_interval=params["otel_metric_export_interval"],
            export_timeout=params["otel_metric_export_timeout"],
        )

    def as_settings(self) -> dict[str, Any]:
        """The OpenTelemetry slice of ``settings``."""
        return {
            "otel_enabled": self.enabled,
            "otel_exporter_otlp_endpoint": self.endpoint,
            "otel_exporter_otlp_headers": self.headers,
            "otel_service_name": self.service_name,
            "otel_metric_export_interval": self.export_interval,
            "otel_metric_export_timeout": self.export_timeout,
        }


#: Levels that have their own rotating file and therefore their own optional
#: size/retention override. Ordered as they appear in ``--help``.
_OVERRIDABLE_LEVELS = ("ERROR", "WARNING", "INFO", "DEBUG")


def _per_level(params: Mapping[str, Any], *, suffix: str) -> dict[str, Any]:
    """Collect ``--log-<level>-<suffix>`` into ``{"ERROR": value, ...}``.

    Only levels the operator set explicitly appear; the rest are absent, which
    is how ``configure_logging`` is told to inherit the global for them. That
    is why ``None`` is filtered rather than passed through: ``None`` in the
    mapping would be a value, not an absence.
    """
    return {
        level: value
        for level in _OVERRIDABLE_LEVELS
        if (value := params[f"log_{level.lower()}_{suffix}"]) is not None
    }


@dataclass(frozen=True)
class LoggingParams:
    """The 14 logging flags, resolved.

    ``level`` and ``sinks`` are not strings: their Click callbacks return
    ``ParsedLogLevel``/``ParsedLogSinks``, each carrying the resolved value
    *plus* whatever input was rejected. The rejected tokens are carried all the
    way into ``configure_logging`` rather than warned about here, because there
    are no handlers to warn through until it runs.
    """

    level: ParsedLogLevel
    sinks: ParsedLogSinks
    log_file: str
    rotation_max_size_mb: float | None
    max_bytes: int | None
    backup_count: int
    rotation_size_overrides: Mapping[str, float]
    backup_count_overrides: Mapping[str, int]

    @classmethod
    def from_click(cls, params: Mapping[str, Any]) -> "LoggingParams":
        return cls(
            level=params["log_level"],
            sinks=params["log_sinks"],
            log_file=params["log_file"],
            rotation_max_size_mb=params["log_rotation_max_size_mb"],
            max_bytes=params["log_max_bytes"],
            backup_count=params["log_retention_backup_count"],
            rotation_size_overrides=_per_level(params, suffix="rotation_max_size_mb"),
            backup_count_overrides=_per_level(params, suffix="retention_backup_count"),
        )

    def apply(self, *, sdk_log_hook: Callable[[str, int], None] | None) -> None:
        """Install handlers. The first thing a server does, so everything after it is logged.

        ``sdk_log_hook`` comes from the server's spec: which SDK's logs join
        our hierarchy is the server's business, not the logging module's.
        """
        configure_logging(
            level=self.level.level,
            sinks=self.sinks.sinks,
            log_file=self.log_file,
            log_rotation_max_size_mb=self.rotation_max_size_mb,
            log_max_bytes=self.max_bytes,
            log_backup_count=self.backup_count,
            log_rotation_size_overrides=self.rotation_size_overrides,
            log_backup_count_overrides=self.backup_count_overrides,
            invalid_level=self.level.invalid_token,
            invalid_sinks=self.sinks.invalid_tokens,
            sdk_log_hook=sdk_log_hook,
        )


#: The Click destinations :attr:`CliParams.audit` resolves from. Listed
#: explicitly so the raw params mapping — which also holds the cluster password
#: — is not retained wholesale.
_AUDIT_PARAM_KEYS = (
    "audit_log_enabled",
    "audit_log_sinks",
    "audit_log_file_path",
    "audit_log_rotation_max_size_mb",
    "audit_log_rotation_interval",
    "audit_log_retention_max_backups",
    "audit_log_tool_args",
    "audit_log_disabled_events",
)


@dataclass(frozen=True)
class CliParams:
    """Everything one invocation configured, grouped by the flag stack it came from.

    Built once at the top of a run so nothing downstream touches the raw
    mapping again. ``credentials`` is already the settings slice rather than a
    typed group: credentials are the one thing that genuinely differs per
    server, and nothing but ``settings`` ever reads them.
    """

    credentials: Mapping[str, Any]
    logging: LoggingParams
    transport: TransportParams
    gating: GatingParams
    oauth: OAuthParams
    #: ``None`` for a server whose credentials do not support cluster JWT
    #: (``CredentialProfile.cluster_jwt``): it has no such flags.
    cluster_jwt: ClusterJwtParams | None
    embedding: EmbeddingParams
    otel: OtelParams
    #: Raw audit flags, resolved lazily by :attr:`audit`.
    audit_params: Mapping[str, Any] = field(default_factory=dict, repr=False)
    #: One-slot cache for :attr:`audit`. A list because this dataclass is
    #: frozen: the list is mutated, the field is not reassigned.
    _audit_cache: list[ResolvedAuditConfig] = field(
        default_factory=list, repr=False, compare=False
    )

    @property
    def audit(self) -> ResolvedAuditConfig:
        """The resolved audit configuration, computed on **first access**.

        Deliberately not resolved in :meth:`from_click`. Resolution is where
        the "file sink selected without a path" error and the tool-args warning
        are emitted, and ``from_click`` runs two lines before
        ``cli.logging.apply()`` in ``_start_server`` — so eager resolution sent
        every one of those diagnostics to ``logging.lastResort`` instead of the
        operator's configured sinks, while README and DOCKER.md both promised
        "an error in the log". Resolving on first access puts them where they
        were documented to be, because the first access is after logging is up.
        """
        if not self._audit_cache:
            self._audit_cache.append(
                resolve_audit_config(
                    enabled=self.audit_params.get("audit_log_enabled"),
                    sinks=self.audit_params.get("audit_log_sinks"),
                    file=self.audit_params.get("audit_log_file_path"),
                    rotation_max_size_mb=self.audit_params.get(
                        "audit_log_rotation_max_size_mb"
                    ),
                    rotation_interval=self.audit_params.get(
                        "audit_log_rotation_interval"
                    ),
                    max_backups=self.audit_params.get(
                        "audit_log_retention_max_backups"
                    ),
                    tool_args=self.audit_params.get("audit_log_tool_args"),
                    disabled_events=self.audit_params.get("audit_log_disabled_events"),
                )
            )
        return self._audit_cache[0]

    @classmethod
    def from_click(
        cls, params: Mapping[str, Any], *, credentials: CredentialProfile
    ) -> "CliParams":
        return cls(
            credentials=credentials.settings_from(params),
            logging=LoggingParams.from_click(params),
            transport=TransportParams.from_click(params),
            gating=GatingParams.from_click(params),
            oauth=OAuthParams.from_click(params),
            cluster_jwt=(
                ClusterJwtParams.from_click(params) if credentials.cluster_jwt else None
            ),
            embedding=EmbeddingParams.from_click(params),
            otel=OtelParams.from_click(params),
            # Carried raw, not resolved: see :attr:`audit` for why resolution
            # must happen after logging is configured. Narrowed to the audit
            # flags rather than the whole mapping, which would keep the cluster
            # password alive on this object for the life of the process.
            audit_params={
                key: params.get(key) for key in _AUDIT_PARAM_KEYS if key in params
            },
        )

    def resolve_auth(self, spec: ServerSpec) -> AuthProvider | None:
        """The OAuth provider, or ``None`` when OAuth is off or not honored.

        Needs the transport as well as the OAuth flags, which is why it lives
        here rather than on ``OAuthParams``. Misconfiguration is translated
        into a Click error so the operator gets a usage message, not a
        traceback.
        """
        try:
            return resolve_oauth(
                transport=self.transport.transport,
                jwks_uri=self.oauth.jwks_uri,
                issuer=self.oauth.issuer,
                audience=self.oauth.audience,
                algorithm=self.oauth.algorithm,
                base_url=self.oauth.mcp_base_url,
                scope_read=self.oauth.scope_read_label,
                scope_write=self.oauth.scope_write_label,
                resource_name=spec.display_name,
            )
        except OAuthConfigError as e:
            raise click.UsageError(str(e)) from e

    def resolve_cluster_auth(
        self, *, oauth_enabled: bool = False
    ) -> ClusterJwtConfig | None:
        """The cluster-JWT config, or ``None`` when the mode is not configured.

        Needs the credential slice as well as the cluster-JWT flags, because
        the two modes are mutually exclusive and that is checked here rather
        than at connection time — a deployment that configured both should
        fail at startup, not on its first tool call.

        ``oauth_enabled`` is whether MCP OAuth resolved to an auth provider. It
        selects the grant: with OAuth the caller's token is exchanged (per-user
        identity); without it the server uses client credentials.

        Always ``None`` for a server that does not support cluster JWT.
        """
        if self.cluster_jwt is None:
            return None
        try:
            return resolve_cluster_jwt(
                token_url=self.cluster_jwt.token_url,
                client_id=self.cluster_jwt.client_id,
                client_secret=self.cluster_jwt.client_secret,
                audience=self.cluster_jwt.audience,
                scope=self.cluster_jwt.scope,
                password=self.credentials.get("password"),
                client_cert_path=self.credentials.get("client_cert_path"),
                client_key_path=self.credentials.get("client_key_path"),
                oauth_enabled=oauth_enabled,
            )
        except ClusterAuthConfigError as e:
            raise click.UsageError(str(e)) from e


class GatedTools(NamedTuple):
    """What survived gating, and what the operator gated.

    Field order matches ``prepare_tools_for_registration``'s return tuple; the
    names are the point — the bare 3-tuple reads identically whichever way the
    last two are bound.
    """

    tools: list[Callable]
    confirmation_required: set[str]
    disabled: set[str]


def resolve_deployment_for(
    spec: ServerSpec, credentials: Mapping[str, Any]
) -> Deployment | None:
    """Which deployment this run is pointed at, as far as the spec can tell.

    The host does not know what a deployment looks like for any particular
    service — it asks the spec, which names a resolver only if its service has
    tools that care. Servers without one, and connection strings a resolver
    cannot place, both come back ``None`` and gate nothing.

    What was resolved is logged by ``prepare_tools_for_registration``, which
    owns every other line about tool gating; this module stays free of a
    logger of its own, where a stdlib ``logging`` import would sit confusingly
    beside the relative ``.logging`` import above.
    """
    if spec.deployment_resolver is None:
        return None
    return spec.deployment_resolver(credentials.get("connection_string"))


def gate_tools(
    spec: ServerSpec,
    gating: GatingParams,
    *,
    enforce_scopes: bool,
    deployment: Deployment | None = None,
) -> GatedTools:
    """Apply read-only mode, the operator's opt-out lists, and the deployment.

    ``deployment`` defaults to ``None`` — "gate nothing on this axis" — so a
    caller that has not resolved one, or a server with no deployment-specific
    tools, behaves exactly as before this gate existed.
    """
    return GatedTools(
        *prepare_tools_for_registration(
            spec,
            read_only_mode=gating.read_only_mode,
            disabled_tools=gating.disabled_tools,
            confirmation_required_tools=gating.confirmation_required_tools,
            enforce_scopes=enforce_scopes,
            deployment=deployment,
        )
    )


def build_settings(
    cli: CliParams,
    *,
    gated: GatedTools,
    oauth_enabled: bool,
    cluster_jwt_enabled: bool,
    cluster_jwt_mode: str | None = None,
    serving: ServingConfig,
) -> dict[str, Any]:
    """Assemble the ``settings`` mapping the whole runtime reads.

    This mapping is a contract, not a convenience bag: it is what
    ``AppContext`` carries, what ``log_environment_info`` redacts into the
    support bundle, what ``get_server_configuration_status`` reports, and what
    the provider factory receives. A key added here and not classified on the
    ``ServerSpec`` is dropped from the diagnostic *silently* — see
    ``tests/unit/test_settings_classification.py``.

    Note the gated-tool entries are the *resolved name sets*, not the raw
    strings the operator typed: the record should say what was actually
    disabled, not what was requested. The serving entries are likewise the
    resolved topology; ``thread_pool_size`` is replaced during lifespan
    startup with the limit that actually took effect.
    """
    settings = dict(cli.credentials)
    settings.update(
        {
            "read_only_mode": cli.gating.read_only_mode,
            "transport": cli.transport.transport,
            "host": cli.transport.host,
            "port": cli.transport.port,
            "workers": serving.workers,
            "stateless_http": serving.stateless_http,
            "thread_pool_size": serving.thread_pool_size,
            "allowed_origins": list(cli.transport.allowed_origins),
            "allowed_hosts": list(cli.transport.allowed_hosts),
            **cli.oauth.as_settings(enabled=oauth_enabled),
            **(
                cli.cluster_jwt.as_settings(
                    enabled=cluster_jwt_enabled, mode=cluster_jwt_mode
                )
                if cli.cluster_jwt is not None
                else {}
            ),
            **cli.embedding.as_settings(),
            **cli.otel.as_settings(),
            "disabled_tools": gated.disabled,
            "confirmation_required_tools": gated.confirmation_required,
            "operational_insights_query_result_max_size": cli.gating.max_query_result_size,
        }
    )
    return settings


def resolved_logging_snapshot() -> dict[str, Any] | None:
    """What logging actually ended up doing, for the app to report.

    Reads the singleton ``configure_logging`` records, so it is only valid
    after ``LoggingParams.apply``. Returns ``None`` before that, which is also
    what ``build_app`` expects when a host has its own logging stack.
    """
    resolved = get_resolved_logging_config()
    return resolved.as_dict() if resolved else None


def server_options(
    *,
    credentials: CredentialProfile,
    default_port: int,
    default_log_file: str,
) -> Callable:
    """Every flag one server accepts, as a single decorator.

    Order is the whole point. It is what ``--help`` prints, it is deliberately
    interleaved rather than thematic (``--read-only-mode`` between credentials
    and transport; tool gating between ``--port`` and the logging flags), and
    before this factory it was retyped per server — so the second server's
    ``--help`` could drift from the first's with nobody noticing. Defining it
    once here means the only per-server inputs are the three that genuinely
    differ: whose credentials, which default port, which default log file.
    The credentials also decide whether the ``--cluster-jwt-*`` flags are
    included (``CredentialProfile.cluster_jwt``), since cluster JWT is an
    alternative way to authenticate with those credentials.

    Apply this *above* ``@click.version_option``, as the seven stacks were:
    ``--version`` is an eager option and its position in the list is asserted.
    """
    return compose(
        credentials.options,
        read_only_option,
        transport_options(default_port=default_port),
        tool_gating_options,
        logging_options(default_log_file=default_log_file),
        oauth_options,
        *((cluster_jwt_options,) if credentials.cluster_jwt else ()),
        audit_options,
        embedding_options,
        otel_options,
    )


# Click params whose callback results are not JSON-native.
_LOG_LEVEL_KEY = "log_level"
_LOG_SINKS_KEY = "log_sinks"


def encode_worker_config(server_id: str, params: Mapping[str, Any]) -> str:
    """Serialise one run's raw Click params for a ``--workers`` child process.

    Uvicorn spawns each worker as a fresh interpreter that never parsed the
    CLI, so the supervisor hands over the params it parsed and the worker
    replays the exact same startup path from them. ``server_id`` says which
    server to rebuild.

    The two parsed-log params are ``NamedTuple`` callback results that
    ``json`` would flatten into anonymous arrays, so they are written as
    explicit objects. Every other param is a JSON-native scalar or ``None``;
    anything else raises ``TypeError`` here rather than reaching a worker
    half-configured.

    The payload carries secrets (database password, embedding API keys) when
    configured. It travels through the child's environment, the same
    exposure as the already-supported ``CB_PASSWORD``-style variables.
    """
    payload = dict(params)
    level: ParsedLogLevel = payload[_LOG_LEVEL_KEY]
    payload[_LOG_LEVEL_KEY] = {
        "level": level.level,
        "invalid_token": level.invalid_token,
    }
    sinks: ParsedLogSinks = payload[_LOG_SINKS_KEY]
    payload[_LOG_SINKS_KEY] = {
        "sinks": sorted(sinks.sinks),
        "invalid_tokens": list(sinks.invalid_tokens),
    }
    return json.dumps({"server_id": server_id, "params": payload})


def decode_worker_config(raw: str) -> tuple[str, dict[str, Any]]:
    """Rebuild ``(server_id, params)`` from :func:`encode_worker_config`.

    ``params`` comes back shaped exactly like the Click params the supervisor
    parsed, so the worker runs the same startup code rather than a second,
    worker-only path.
    """
    payload = json.loads(raw)
    params = payload["params"]
    level = params[_LOG_LEVEL_KEY]
    params[_LOG_LEVEL_KEY] = ParsedLogLevel(level["level"], level["invalid_token"])
    sinks = params[_LOG_SINKS_KEY]
    params[_LOG_SINKS_KEY] = ParsedLogSinks(
        set(sinks["sinks"]), list(sinks["invalid_tokens"])
    )
    return payload["server_id"], params
