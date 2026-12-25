"""Cluster-side JWT authentication for the Couchbase MCP Server.

This module owns the *second* authentication hop. ``cb_mcp.auth`` governs how
MCP clients authenticate to this server (OAuth bearer JWTs validated against a
customer JWKS); this module governs how this server authenticates to the
Couchbase cluster.

It implements two modes. Which one runs follows from MCP OAuth; it is not
configured separately:

* **client credentials** (MCP OAuth off: stdio, or HTTP without OAuth). The
  server obtains a single cluster-audienced JWT from the customer's
  authorization server with the OAuth ``client_credentials`` grant, presents
  it to the cluster in place of a static username/password, and renews it
  before it expires. One *application* identity, managed in the IdP.
* **token exchange** (RFC 8693; MCP OAuth on). The server exchanges each
  caller's validated MCP OAuth token (JWT1) for a cluster-audienced token
  (JWT2) with the same subject, so the cluster sees and authorizes the *end
  user*.

Two consequences follow from that and are enforced here rather than left to
documentation:

* The mode is all-or-nothing. If it is configured it must be configured
  completely, and it cannot be combined with static cluster credentials.
* It fails closed. A server that cannot obtain a token does not fall back to
  any other credential; it raises.

Provider-agnostic: any authorization server that implements the
``client_credentials`` grant with ``client_secret_post`` client authentication
and can mint a token audienced for the cluster works.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import threading
import time
from collections.abc import Hashable
from dataclasses import dataclass
from typing import Any

import httpx

from .utils.constants import (
    CLUSTER_JWT_ASSUMED_TTL_SECONDS,
    CLUSTER_JWT_GRANT_CLIENT_CREDENTIALS,
    CLUSTER_JWT_GRANT_TOKEN_EXCHANGE,
    CLUSTER_JWT_LOCK_STRIPES,
    CLUSTER_JWT_MODE_CLIENT_CREDENTIALS,
    CLUSTER_JWT_MODE_TOKEN_EXCHANGE,
    CLUSTER_JWT_REFRESH_SKEW_SECONDS,
    CLUSTER_JWT_TOKEN_REQUEST_TIMEOUT_SECONDS,
    CLUSTER_JWT_TOKEN_TYPE_ACCESS_TOKEN,
    LOGGER_NAMESPACE,
)

logger = logging.getLogger(f"{LOGGER_NAMESPACE}.cluster_auth")


class ClusterAuthConfigError(Exception):
    """Invalid or incomplete cluster-JWT settings.

    Framework-agnostic; the CLI layer re-raises it as a ``click.UsageError``.
    """


class ClusterTokenError(Exception):
    """A cluster token could not be obtained.

    Raised instead of returning ``None`` so that no caller can mistake a failed
    token request for "no authentication configured" and quietly continue with
    another credential.
    """


@dataclass(frozen=True)
class ClusterJwtConfig:
    """Resolved client-credentials coordinates for the cluster hop.

    ``client_secret`` is a secret. ``__repr__`` is overridden so it cannot
    reach a log line, a traceback frame summary or a crash report by accident.
    """

    token_url: str
    client_id: str
    client_secret: str
    # None: send no ``audience`` parameter. Some identity providers take the
    # audience from the request (Auth0); others ignore the parameter and set
    # ``aud`` from their own configuration (Keycloak's audience mapper, Entra
    # from the scope). The cluster-JWT settings still require one.
    audience: str | None
    scope: str | None = None
    mode: str = CLUSTER_JWT_MODE_CLIENT_CREDENTIALS

    def __repr__(self) -> str:
        return (
            f"ClusterJwtConfig(token_url={self.token_url!r}, "
            f"client_id={self.client_id!r}, client_secret='***', "
            f"audience={self.audience!r}, scope={self.scope!r}, "
            f"mode={self.mode!r})"
        )


class ClusterTokenSource:
    """Supplies a currently-valid cluster-audienced JWT.

    One instance per server process. ``token()`` returns a cached token until
    it is within :data:`CLUSTER_JWT_REFRESH_SKEW_SECONDS` of expiry, then
    requests a fresh one.

    Expiry is tracked on the wall clock, the same clock the token's ``exp``
    claim and the cluster's validation use. Not the monotonic clock: on macOS
    (and Linux, for CLOCK_MONOTONIC) it stops while the host is suspended, so
    after a laptop sleep or a VM/container pause a token that expired in the
    meantime would still look fresh and keep being sent — the cluster then
    rejects every request with "auth stale" until the process restarts. A
    wall-clock step (NTP correction) at worst renews a token early or once
    late; the refresh skew absorbs ordinary corrections.

    Tool handlers run in FastMCP's thread pool, so concurrent callers coalesce
    on a ``threading.Lock`` rather than an ``asyncio.Lock`` — matching
    ``OperationalClusterProvider``.
    """

    def __init__(
        self,
        config: ClusterJwtConfig,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._config = config
        self._client = http_client or httpx.Client(
            timeout=CLUSTER_JWT_TOKEN_REQUEST_TIMEOUT_SECONDS
        )
        self._owns_client = http_client is None
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = threading.Lock()

    @property
    def audience(self) -> str | None:
        return self._config.audience

    @property
    def client_id(self) -> str:
        return self._config.client_id

    def token(self) -> str:
        """Return a valid cluster token, requesting a new one when needed.

        Raises:
            ClusterTokenError: when a token cannot be obtained. The caller must
                not fall back to another credential.
        """
        with self._lock:
            if self._token is not None and not self._is_stale():
                return self._token
            return self._request_token()

    def current_token(self) -> str | None:
        """The token currently held, or ``None``. Never requests one.

        For reporting (the audit record's cluster identity): reading must not
        cause a network call or renew a token as a side effect.
        """
        with self._lock:
            return self._token

    def invalidate(self) -> None:
        """Drop the cached token so the next ``token()`` call requests a fresh one.

        For callers that learn from the cluster that the token is no longer
        accepted — the SDK's ``auth stale`` signal, or a 401 from a REST
        endpoint — before this source's own expiry estimate says so.
        """
        with self._lock:
            self._token = None
            self._expires_at = 0.0

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _is_stale(self) -> bool:
        return time.time() >= self._expires_at - CLUSTER_JWT_REFRESH_SKEW_SECONDS

    def _request_token(self) -> str:
        """Perform the client-credentials request. Caller holds the lock."""
        renewal = self._token is not None
        payload: dict[str, str] = {
            "grant_type": CLUSTER_JWT_GRANT_CLIENT_CREDENTIALS,
            "client_id": self._config.client_id,
            "client_secret": self._config.client_secret,
        }
        if self._config.audience:
            payload["audience"] = self._config.audience
        if self._config.scope:
            payload["scope"] = self._config.scope

        try:
            response = self._client.post(self._config.token_url, data=payload)
        except httpx.HTTPError as e:
            self._token = None
            self._expires_at = 0.0
            logger.error(
                "Cluster token request failed: could not reach the authorization "
                "server at %s (%s)",
                self._config.token_url,
                type(e).__name__,
            )
            raise ClusterTokenError(
                f"Could not reach the authorization server at "
                f"{self._config.token_url}: {type(e).__name__}"
            ) from e

        if response.status_code != httpx.codes.OK:
            self._token = None
            self._expires_at = 0.0
            # The body is deliberately not logged or raised: an error response
            # from a token endpoint can echo the request, secret included.
            logger.error(
                "Cluster token request rejected with HTTP %s by %s (client_id=%s, "
                "audience=%s)",
                response.status_code,
                self._config.token_url,
                self._config.client_id,
                self._config.audience,
            )
            raise ClusterTokenError(
                f"Authorization server returned HTTP {response.status_code} for "
                f"the cluster token request (client_id={self._config.client_id}, "
                f"audience={self._config.audience})."
            )

        try:
            token, lifetime = self._parse_token_response(response)
        except ClusterTokenError:
            # A malformed 200 clears the cache for the same reason an
            # error status does: nothing usable was obtained.
            self._token = None
            self._expires_at = 0.0
            raise
        self._token = token
        self._expires_at = time.time() + lifetime
        logger.info(
            "Cluster token %s (client_id=%s, audience=%s, lifetime=%ss)",
            "renewed" if renewal else "acquired",
            self._config.client_id,
            self._config.audience,
            lifetime,
        )
        return token

    def _parse_token_response(self, response: httpx.Response) -> tuple[str, float]:
        """Extract ``(access_token, lifetime_seconds)`` from a token response."""
        return _parse_token_response(response)


def _parse_token_response(response: httpx.Response) -> tuple[str, float]:
    """Extract ``(access_token, lifetime_seconds)`` from a token response.

    Shared by both grants: client credentials and token exchange return the
    same RFC 6749 token-response shape.
    """
    try:
        body: Any = response.json()
    except ValueError as e:
        raise ClusterTokenError(
            "Authorization server returned a non-JSON token response."
        ) from e

    if not isinstance(body, dict):
        raise ClusterTokenError(
            "Authorization server returned a token response that is not a JSON object."
        )

    token = body.get("access_token")
    if not isinstance(token, str) or not token:
        raise ClusterTokenError(
            "Authorization server's token response carried no access_token."
        )

    return token, _lifetime_seconds(body.get("expires_in"))


class LockStripes:
    """A fixed pool of locks, one chosen per key by hash.

    Gives per-key mutual exclusion without a lock per key: a registry of one
    lock per user grows for the life of the process, and entries cannot be
    deleted safely while other callers may hold or wait on them. Distinct keys
    can share a lock, which only makes them wait for each other.
    """

    def __init__(self, size: int = CLUSTER_JWT_LOCK_STRIPES) -> None:
        self._locks = tuple(threading.Lock() for _ in range(size))

    def __call__(self, key: Hashable) -> threading.Lock:
        return self._locks[hash(key) % len(self._locks)]

    def __len__(self) -> int:
        return len(self._locks)


@dataclass
class _ExchangedToken:
    token: str
    expires_at: float  # wall clock (Unix seconds), like the token's exp


class TokenExchangeSource:
    """Exchanges an end user's MCP token (JWT1) for a cluster token (JWT2).

    RFC 8693 token exchange, performed by this server as a confidential client
    of the authorization server. JWT2 keeps the user's subject and is audienced
    for the cluster, so the cluster resolves *that user's* identity and roles.
    The server adds no claims and performs no scope-to-role translation: what
    JWT2 grants is decided by the authorization server and the cluster.

    One instance per server process. An exchanged token is cached for the
    exact JWT1 it was exchanged from (subject plus a SHA-256 digest of JWT1)
    and reused until it nears expiry. Keying by subject alone would hand a
    JWT2 obtained with one token to a different token for the same user, one
    from another client, with narrower scopes or from a new session, and so
    bypass whatever the authorization server would decide for that token. A
    cached JWT2 never outlives the JWT1 it was exchanged from.

    Fails closed exactly like :class:`ClusterTokenSource`: a failed exchange
    raises and leaves nothing cached for that subject.
    """

    def __init__(
        self,
        config: ClusterJwtConfig,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._config = config
        self._client = http_client or httpx.Client(
            timeout=CLUSTER_JWT_TOKEN_REQUEST_TIMEOUT_SECONDS
        )
        self._owns_client = http_client is None
        self._cache: dict[tuple[str, str], _ExchangedToken] = {}
        # A lock per subject (from a fixed pool), so one user's slow exchange
        # does not block every other user's tool call. _guard protects _cache.
        self._locks = LockStripes()
        self._guard = threading.Lock()

    @property
    def audience(self) -> str:
        return self._config.audience

    @property
    def client_id(self) -> str:
        return self._config.client_id

    def token_for(
        self,
        subject_token: str,
        subject: str,
        subject_expires_at: float | None = None,
    ) -> str:
        """Return a cluster token for ``subject``, exchanging when needed.

        Args:
            subject_token: The caller's validated MCP access token (JWT1).
                With ``subject``, the cache key (as a digest; never stored).
            subject: Its ``sub`` claim.
            subject_expires_at: JWT1's ``exp`` (Unix seconds), when known. The
                cached JWT2 is capped at this time.

        Raises:
            ClusterTokenError: when the exchange fails. The caller must not
                fall back to another credential.
        """
        key = (subject, _digest(subject_token))
        with self._lock_for(subject):
            cached = self._cache.get(key)
            if cached is not None and not _stale(cached.expires_at):
                return cached.token
            return self._exchange(subject_token, key, subject_expires_at)

    def cached_token_for(self, subject_token: str, subject: str) -> str | None:
        """The JWT2 cached for exactly this JWT1, or ``None``. Never exchanges.

        For reporting (the audit record's cluster identity), like
        :meth:`ClusterTokenSource.current_token`.
        """
        with self._guard:
            cached = self._cache.get((subject, _digest(subject_token)))
        return cached.token if cached is not None else None

    def invalidate(self, subject: str, subject_token: str | None = None) -> None:
        """Drop cached tokens so the next call exchanges again.

        With ``subject_token``, only the JWT2 exchanged from that JWT1;
        without it, every JWT2 cached for ``subject``.
        """
        with self._guard:
            if subject_token is not None:
                self._cache.pop((subject, _digest(subject_token)), None)
                return
            for key in [k for k in self._cache if k[0] == subject]:
                del self._cache[key]

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _lock_for(self, subject: str) -> threading.Lock:
        return self._locks(subject)

    def _exchange(
        self,
        subject_token: str,
        key: tuple[str, str],
        subject_expires_at: float | None,
    ) -> str:
        """Perform the exchange. Caller holds the subject's lock."""
        subject = key[0]
        with self._guard:
            renewal = any(k[0] == subject for k in self._cache)
        payload: dict[str, str] = {
            "grant_type": CLUSTER_JWT_GRANT_TOKEN_EXCHANGE,
            "client_id": self._config.client_id,
            "client_secret": self._config.client_secret,
            "subject_token": subject_token,
            "subject_token_type": CLUSTER_JWT_TOKEN_TYPE_ACCESS_TOKEN,
            "requested_token_type": CLUSTER_JWT_TOKEN_TYPE_ACCESS_TOKEN,
            "audience": self._config.audience,
        }
        if self._config.scope:
            payload["scope"] = self._config.scope

        try:
            response = self._client.post(self._config.token_url, data=payload)
        except httpx.HTTPError as e:
            self.invalidate(subject, subject_token)
            logger.error(
                "Cluster token exchange failed for subject=%s: could not reach "
                "the authorization server at %s (%s)",
                subject,
                self._config.token_url,
                type(e).__name__,
            )
            raise ClusterTokenError(
                f"Could not reach the authorization server at "
                f"{self._config.token_url}: {type(e).__name__}"
            ) from e

        if response.status_code != httpx.codes.OK:
            self.invalidate(subject, subject_token)
            # As for client credentials, the body is not logged or raised: it
            # can echo the request, which carries the user's token and the
            # client secret.
            logger.error(
                "Cluster token exchange rejected with HTTP %s by %s (subject=%s, "
                "client_id=%s, audience=%s)",
                response.status_code,
                self._config.token_url,
                subject,
                self._config.client_id,
                self._config.audience,
            )
            raise ClusterTokenError(
                f"Authorization server returned HTTP {response.status_code} for "
                f"the cluster token exchange (client_id={self._config.client_id}, "
                f"audience={self._config.audience})."
            )

        try:
            token, lifetime = _parse_token_response(response)
        except ClusterTokenError:
            self.invalidate(subject, subject_token)
            raise

        expires_at = time.time() + lifetime
        if subject_expires_at is not None:
            expires_at = min(expires_at, subject_expires_at)

        with self._guard:
            self._prune()
            self._cache[key] = _ExchangedToken(token, expires_at)
        logger.info(
            "Cluster token %s by exchange (subject=%s, client_id=%s, "
            "audience=%s, lifetime=%ss)",
            "renewed" if renewal else "acquired",
            subject,
            self._config.client_id,
            self._config.audience,
            lifetime,
        )
        return token

    def _prune(self) -> None:
        """Drop expired entries so the cache does not grow with every user ever
        seen. Caller holds ``_guard``."""
        now = time.time()
        for key in [k for k, v in self._cache.items() if v.expires_at <= now]:
            del self._cache[key]


def _digest(token: str) -> str:
    """Cache key for a JWT1: identifies it without keeping the token itself."""
    return hashlib.sha256(token.encode()).hexdigest()


def _stale(expires_at: float) -> bool:
    return time.time() >= expires_at - CLUSTER_JWT_REFRESH_SKEW_SECONDS


def _lifetime_seconds(expires_in: object) -> float:
    """Return a usable token lifetime from an ``expires_in`` field.

    Falls back to :data:`CLUSTER_JWT_ASSUMED_TTL_SECONDS` when the field is
    absent or unusable. A value at or below the refresh skew would make every
    token stale on arrival and spin the renewal path, so it is floored.
    """
    if isinstance(expires_in, bool) or not isinstance(expires_in, int | float | str):
        return float(CLUSTER_JWT_ASSUMED_TTL_SECONDS)
    try:
        lifetime = float(expires_in)
    except (TypeError, ValueError):
        return float(CLUSTER_JWT_ASSUMED_TTL_SECONDS)
    if lifetime <= 0:
        return float(CLUSTER_JWT_ASSUMED_TTL_SECONDS)
    return max(lifetime, CLUSTER_JWT_REFRESH_SKEW_SECONDS + 1.0)


#: CLI flag / env-var pairs for the required client-credentials settings, in
#: the order they are reported when some are missing.
_REQUIRED_FIELDS = (
    ("--cluster-jwt-token-url / CB_MCP_CLUSTER_JWT_TOKEN_URL", "token_url"),
    ("--cluster-jwt-client-id / CB_MCP_CLUSTER_JWT_CLIENT_ID", "client_id"),
    ("--cluster-jwt-client-secret / CB_MCP_CLUSTER_JWT_CLIENT_SECRET", "client_secret"),
    ("--cluster-jwt-audience / CB_MCP_CLUSTER_JWT_AUDIENCE", "audience"),
)


def cluster_username(token: str | None) -> str | None:
    """The username the cluster sees for ``token``: its ``preferred_username``
    claim, else ``sub``. ``None`` when there is no token or it cannot be read.

    Only decodes the payload; the signature is not checked. The token came
    straight from the authorization server to this process, and the value is
    reported (in the audit record), never trusted for an access decision.

    Couchbase takes the username from the claim its JWT settings name in
    ``subClaim``. ``preferred_username`` is the usual choice; a cluster
    configured with another claim will not match this value.
    """
    if not token:
        return None
    try:
        payload = token.split(".")[1]
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
    except (IndexError, ValueError, binascii.Error):
        return None
    if not isinstance(claims, dict):
        return None
    for claim in ("preferred_username", "sub"):
        value = claims.get(claim)
        if isinstance(value, str) and value:
            return value
    return None


def resolve_cluster_jwt(
    *,
    token_url: str | None,
    client_id: str | None,
    client_secret: str | None,
    audience: str | None,
    scope: str | None = None,
    password: str | None = None,
    client_cert_path: str | None = None,
    client_key_path: str | None = None,
    oauth_enabled: bool = False,
) -> ClusterJwtConfig | None:
    """Resolve cluster-JWT settings into a config, or ``None`` when not configured.

    The grant is not configured separately; it follows from MCP OAuth:

      - ``oauth_enabled``: token exchange. Each caller's validated MCP token
        (JWT1) is exchanged for a cluster token (JWT2) with the same subject,
        so the cluster authorizes the end user.
      - otherwise (stdio, or HTTP without OAuth): client credentials. There is
        no user token to exchange, so the server uses one application
        identity.

    Contract:
      - None of the four required settings given: cluster JWT is off. Returns
        ``None`` silently, leaving static credentials in charge.
      - Some but not all given: raises, so a half-configured deployment fails
        at startup rather than silently authenticating as the static user.
      - All given *and* a static cluster credential also given: raises. The two
        cannot be combined, and preferring one silently would make the server's
        cluster identity depend on which branch happened to win.

    The same four settings serve both grants: the token endpoint, this server's
    own client id and secret, and the audience the cluster token is minted for.
    ``scope`` is optional: some authorization servers key the cluster claims
    off a requested scope, others off the audience alone.

    Raises:
        ClusterAuthConfigError: on incomplete or conflicting configuration. The
            CLI layer translates this into a ``click.UsageError``.
    """
    values = {
        "token_url": token_url,
        "client_id": client_id,
        "client_secret": client_secret,
        "audience": audience,
    }
    provided = {name for name, value in values.items() if value}

    if not provided:
        return None

    resolved_mode = (
        CLUSTER_JWT_MODE_TOKEN_EXCHANGE
        if oauth_enabled
        else CLUSTER_JWT_MODE_CLIENT_CREDENTIALS
    )

    if len(provided) != len(values):
        missing = [label for label, name in _REQUIRED_FIELDS if name not in provided]
        raise ClusterAuthConfigError(
            "Incomplete cluster JWT configuration. To authenticate to the "
            f"cluster with {resolved_mode.replace('_', ' ')}, set all of: "
            + ", ".join(label for label, _ in _REQUIRED_FIELDS)
            + f". Missing: {missing}."
        )

    conflicts = []
    if password:
        conflicts.append("--password / CB_PASSWORD")
    if client_cert_path or client_key_path:
        conflicts.append("--client-cert-path / --client-key-path")
    if conflicts:
        raise ClusterAuthConfigError(
            "Cluster JWT settings cannot be combined with static cluster "
            f"credentials. Remove either the cluster JWT settings or: "
            f"{', '.join(conflicts)}."
        )

    return ClusterJwtConfig(
        token_url=token_url,  # type: ignore[arg-type]
        client_id=client_id,  # type: ignore[arg-type]
        client_secret=client_secret,  # type: ignore[arg-type]
        audience=audience,  # type: ignore[arg-type]
        scope=scope,
        mode=resolved_mode,
    )
