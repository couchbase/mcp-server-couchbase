"""Tests for cluster-side JWT authentication (client-credentials mode).

Two properties carry most of the weight here and are asserted directly rather
than implied:

* **Fail closed.** Every failure path must raise and must leave no usable
  token cached. A silent fallback would reach the cluster as the static user,
  which is the behaviour this feature exists to remove.
* **No secret leakage.** The client secret travels in a request body and must
  never appear in a repr, a log record or a raised message.
"""

from __future__ import annotations

import logging

import httpx
import pytest

from cb_mcp.cluster_auth import (
    ClusterAuthConfigError,
    ClusterJwtConfig,
    ClusterTokenError,
    ClusterTokenSource,
    resolve_cluster_jwt,
)
from cb_mcp.utils.constants import (
    CLUSTER_JWT_ASSUMED_TTL_SECONDS,
    CLUSTER_JWT_REFRESH_SKEW_SECONDS,
)

CONFIG = ClusterJwtConfig(
    token_url="https://auth.example.com/oauth/token",
    client_id="mcp-server",
    client_secret="s3cret",
    audience="couchbase-cluster",
)


class _FakeClient:
    """Minimal httpx.Client stand-in recording the posts it was given."""

    def __init__(self, responses: list[object]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    def post(self, url: str, data: dict) -> httpx.Response:
        self.calls.append((url, data))
        outcome = self._responses.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def close(self) -> None:
        self.closed = True


def _response(payload: object, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status_code=status,
        json=payload,
        request=httpx.Request("POST", CONFIG.token_url),
    )


def _source(responses: list[object]) -> tuple[ClusterTokenSource, _FakeClient]:
    client = _FakeClient(responses)
    return ClusterTokenSource(CONFIG, http_client=client), client  # type: ignore[arg-type]


# --- configuration resolution ------------------------------------------------


class TestResolveClusterJwt:
    def test_absent_configuration_leaves_the_mode_off(self) -> None:
        assert (
            resolve_cluster_jwt(
                token_url=None, client_id=None, client_secret=None, audience=None
            )
            is None
        )

    def test_partial_configuration_raises_and_names_what_is_missing(self) -> None:
        with pytest.raises(ClusterAuthConfigError) as excinfo:
            resolve_cluster_jwt(
                token_url="https://auth.example.com/oauth/token",
                client_id="mcp-server",
                client_secret=None,
                audience=None,
            )
        message = str(excinfo.value)
        assert "CB_MCP_CLUSTER_JWT_CLIENT_SECRET" in message
        assert "CB_MCP_CLUSTER_JWT_AUDIENCE" in message

    def test_combining_with_a_static_password_raises(self) -> None:
        """JWT-F12: the two cluster auth modes cannot be combined."""
        with pytest.raises(ClusterAuthConfigError, match="cannot be combined"):
            resolve_cluster_jwt(
                token_url=CONFIG.token_url,
                client_id=CONFIG.client_id,
                client_secret=CONFIG.client_secret,
                audience=CONFIG.audience,
                password="hunter2",
            )

    def test_combining_with_client_certificates_raises(self) -> None:
        with pytest.raises(ClusterAuthConfigError, match="client-cert-path"):
            resolve_cluster_jwt(
                token_url=CONFIG.token_url,
                client_id=CONFIG.client_id,
                client_secret=CONFIG.client_secret,
                audience=CONFIG.audience,
                client_cert_path="/etc/ssl/client.pem",
            )

    def test_complete_configuration_resolves(self) -> None:
        config = resolve_cluster_jwt(
            token_url=CONFIG.token_url,
            client_id=CONFIG.client_id,
            client_secret=CONFIG.client_secret,
            audience=CONFIG.audience,
            scope="couchbase",
        )
        assert config == ClusterJwtConfig(
            token_url=CONFIG.token_url,
            client_id=CONFIG.client_id,
            client_secret=CONFIG.client_secret,
            audience=CONFIG.audience,
            scope="couchbase",
        )

    def test_repr_does_not_carry_the_secret(self) -> None:
        assert "s3cret" not in repr(CONFIG)
        assert "client_secret='***'" in repr(CONFIG)


# --- token acquisition, caching and renewal ----------------------------------


class TestClusterTokenSource:
    def test_first_call_requests_a_token_and_sends_the_grant(self) -> None:
        source, client = _source(
            [_response({"access_token": "t1", "expires_in": 3600})]
        )

        assert source.token() == "t1"

        url, data = client.calls[0]
        assert url == CONFIG.token_url
        assert data["grant_type"] == "client_credentials"
        assert data["audience"] == "couchbase-cluster"
        assert "scope" not in data

    def test_scope_is_sent_only_when_configured(self) -> None:
        config = ClusterJwtConfig(**{**CONFIG.__dict__, "scope": "couchbase"})
        client = _FakeClient([_response({"access_token": "t1", "expires_in": 3600})])
        source = ClusterTokenSource(config, http_client=client)  # type: ignore[arg-type]

        source.token()

        assert client.calls[0][1]["scope"] == "couchbase"

    def test_audience_is_left_out_when_not_configured(self) -> None:
        """Keycloak and Entra ID set ``aud`` themselves (Agent Memory hop 2)."""
        config = ClusterJwtConfig(**{**CONFIG.__dict__, "audience": None})
        client = _FakeClient([_response({"access_token": "t1", "expires_in": 3600})])
        source = ClusterTokenSource(config, http_client=client)  # type: ignore[arg-type]

        source.token()

        assert "audience" not in client.calls[0][1]

    def test_token_is_reused_until_it_nears_expiry(self, monkeypatch) -> None:
        source, client = _source(
            [_response({"access_token": "t1", "expires_in": 3600})]
        )
        now = 1000.0
        monkeypatch.setattr("cb_mcp.cluster_auth.time.time", lambda: now)

        assert source.token() == "t1"
        assert source.token() == "t1"
        assert len(client.calls) == 1

    def test_token_is_renewed_inside_the_refresh_skew(self, monkeypatch) -> None:
        source, client = _source(
            [
                _response({"access_token": "t1", "expires_in": 3600}),
                _response({"access_token": "t2", "expires_in": 3600}),
            ]
        )
        now = 1000.0
        monkeypatch.setattr("cb_mcp.cluster_auth.time.time", lambda: now)
        assert source.token() == "t1"

        # One second inside the skew window: the old token is still valid to the
        # authorization server but must no longer be handed out.
        now = 1000.0 + 3600 - CLUSTER_JWT_REFRESH_SKEW_SECONDS + 1
        assert source.token() == "t2"
        assert len(client.calls) == 2

    def test_invalidate_forces_a_fresh_request(self) -> None:
        source, _ = _source(
            [
                _response({"access_token": "t1", "expires_in": 3600}),
                _response({"access_token": "t2", "expires_in": 3600}),
            ]
        )
        assert source.token() == "t1"
        source.invalidate()
        assert source.token() == "t2"

    def test_missing_expires_in_falls_back_to_the_assumed_lifetime(
        self, monkeypatch
    ) -> None:
        source, _ = _source(
            [
                _response({"access_token": "t1"}),
                _response({"access_token": "t2"}),
            ]
        )
        now = 1000.0
        monkeypatch.setattr("cb_mcp.cluster_auth.time.time", lambda: now)
        assert source.token() == "t1"

        now = 1000.0 + CLUSTER_JWT_ASSUMED_TTL_SECONDS
        assert source.token() == "t2"

    def test_a_lifetime_inside_the_skew_does_not_spin_the_renewal_path(
        self, monkeypatch
    ) -> None:
        """A tiny expires_in would otherwise make every token stale on arrival."""
        source, client = _source([_response({"access_token": "t1", "expires_in": 5})])
        now = 1000.0
        monkeypatch.setattr("cb_mcp.cluster_auth.time.time", lambda: now)

        assert source.token() == "t1"
        assert source.token() == "t1"
        assert len(client.calls) == 1


# --- failure paths: every one of these must fail closed ----------------------


class TestFailsClosed:
    def test_http_error_status_raises_and_caches_nothing(self) -> None:
        source, client = _source(
            [
                _response({"error": "invalid_client"}, status=401),
                _response({"access_token": "t1", "expires_in": 3600}),
            ]
        )
        with pytest.raises(ClusterTokenError, match="HTTP 401"):
            source.token()

        # The next call must retry rather than serve anything stale.
        assert source.token() == "t1"
        assert len(client.calls) == 2

    def test_transport_failure_raises(self) -> None:
        source, _ = _source([httpx.ConnectError("refused")])
        with pytest.raises(ClusterTokenError, match="Could not reach"):
            source.token()

    def test_response_without_an_access_token_raises(self) -> None:
        source, _ = _source([_response({"token_type": "Bearer"})])
        with pytest.raises(ClusterTokenError, match="no access_token"):
            source.token()

    def test_non_json_response_raises(self) -> None:
        response = httpx.Response(
            status_code=200,
            content=b"<html>not json</html>",
            request=httpx.Request("POST", CONFIG.token_url),
        )
        source, _ = _source([response])
        with pytest.raises(ClusterTokenError, match="non-JSON"):
            source.token()

    def test_a_malformed_success_response_also_clears_the_cache(
        self, monkeypatch
    ) -> None:
        """A 200 carrying no token is as unusable as an error status."""
        source, _ = _source(
            [
                _response({"access_token": "t1", "expires_in": 3600}),
                _response({"token_type": "Bearer"}),
            ]
        )
        now = 1000.0
        monkeypatch.setattr("cb_mcp.cluster_auth.time.time", lambda: now)
        assert source.token() == "t1"

        now = 1000.0 + 3600
        with pytest.raises(ClusterTokenError):
            source.token()
        assert source._token is None

    def test_a_cached_token_is_dropped_when_renewal_fails(self, monkeypatch) -> None:
        """A failed renewal must not leave the previous token in service."""
        source, _ = _source(
            [
                _response({"access_token": "t1", "expires_in": 3600}),
                httpx.ConnectError("refused"),
            ]
        )
        now = 1000.0
        monkeypatch.setattr("cb_mcp.cluster_auth.time.time", lambda: now)
        assert source.token() == "t1"

        now = 1000.0 + 3600
        with pytest.raises(ClusterTokenError):
            source.token()
        assert source._token is None


class TestSecretHandling:
    def test_the_secret_is_sent_but_never_logged_or_raised(self, caplog) -> None:
        source, client = _source([_response({"error": "invalid_client"}, status=401)])

        with (
            caplog.at_level(logging.DEBUG),
            pytest.raises(ClusterTokenError) as excinfo,
        ):
            source.token()

        assert client.calls[0][1]["client_secret"] == "s3cret"  # noqa: S105
        assert "s3cret" not in str(excinfo.value)
        assert "s3cret" not in caplog.text

    def test_an_error_body_is_not_echoed(self) -> None:
        """A token endpoint can echo the request, secret included, in its error body."""
        source, _ = _source(
            [_response({"error_description": "secret was s3cret"}, status=400)]
        )
        with pytest.raises(ClusterTokenError) as excinfo:
            source.token()
        assert "s3cret" not in str(excinfo.value)

    def test_close_closes_an_owned_client_only(self) -> None:
        source, client = _source([])
        source.close()
        assert client.closed is False
