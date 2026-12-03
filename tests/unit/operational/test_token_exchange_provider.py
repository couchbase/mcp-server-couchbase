"""Behaviour of the token-exchange cluster provider.

The property under test is that every cluster call runs as the user behind
the current MCP request: each subject has its own connection and JWT2, a
renewed JWT2 reaches that user's connection, and a request without an
authenticated user is refused rather than served under some other identity.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cb_mcp.cluster_auth import ClusterTokenError
from cb_mcp.utils.constants import CLUSTER_JWT_MODE_TOKEN_EXCHANGE
from providers.operational import build_operational_provider
from providers.operational_jwt import (
    JwtOperationalClusterProvider,
    TokenExchangeOperationalClusterProvider,
)

SETTINGS: dict[str, Any] = {
    "connection_string": "couchbases://localhost",
    "ca_cert_path": "/ca.pem",
    "cluster_jwt_enabled": True,
    "cluster_jwt_mode": CLUSTER_JWT_MODE_TOKEN_EXCHANGE,
    "cluster_jwt_token_url": "https://auth.example.com/oauth/token",
    "cluster_jwt_client_id": "mcp-server",
    "cluster_jwt_client_secret": "s3cret",
    "cluster_jwt_audience": "couchbase-cluster",
}

CONNECT = "providers.operational_jwt.connect_to_couchbase_cluster_with_jwt"
ACCESS = "providers.operational_jwt.get_access_token"


class _StubExchanger:
    """Returns JWT2s from a per-subject queue and records each exchange."""

    def __init__(self, tokens: dict[str, list[str]]) -> None:
        self._tokens = {k: list(v) for k, v in tokens.items()}
        self.calls: list[tuple[str, str, float | None]] = []
        self.closed = False

    def token_for(
        self, subject_token: str, subject: str, subject_expires_at: float | None = None
    ) -> str:
        self.calls.append((subject_token, subject, subject_expires_at))
        queue = self._tokens[subject]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def close(self) -> None:
        self.closed = True


def _access(sub: str | None, token: str = "jwt1", expires_at: int | None = 999):  # noqa: S107
    claims = {} if sub is None else {"sub": sub}
    return SimpleNamespace(token=token, claims=claims, expires_at=expires_at)


def _provider(tokens: dict[str, list[str]]):
    exchanger = _StubExchanger(tokens)
    return (
        TokenExchangeOperationalClusterProvider(settings=SETTINGS, exchanger=exchanger),  # type: ignore[arg-type]
        exchanger,
    )


class TestGetCluster:
    def test_connects_as_the_calling_user(self) -> None:
        provider, exchanger = _provider({"alice": ["jwt2-alice"]})
        cluster = MagicMock()

        with (
            patch(ACCESS, return_value=_access("alice", "jwt1-alice", 1234)),
            patch(CONNECT, return_value=cluster) as connect,
        ):
            assert provider.get_cluster(MagicMock()) is cluster

        connect.assert_called_once_with(
            "couchbases://localhost", "jwt2-alice", "/ca.pem"
        )
        assert exchanger.calls == [("jwt1-alice", "alice", 1234)]

    def test_each_user_gets_their_own_cluster(self) -> None:
        provider, _ = _provider({"alice": ["jwt2-alice"], "bob": ["jwt2-bob"]})
        alice_cluster, bob_cluster = MagicMock(), MagicMock()

        with patch(CONNECT, side_effect=[alice_cluster, bob_cluster]) as connect:
            with patch(ACCESS, return_value=_access("alice")):
                assert provider.get_cluster(MagicMock()) is alice_cluster
            with patch(ACCESS, return_value=_access("bob")):
                assert provider.get_cluster(MagicMock()) is bob_cluster
            with patch(ACCESS, return_value=_access("alice")):
                assert provider.get_cluster(MagicMock()) is alice_cluster

        assert [c.args[1] for c in connect.call_args_list] == ["jwt2-alice", "jwt2-bob"]
        assert provider.is_connected(MagicMock())
        assert provider.get_configuration(MagicMock())["cluster_connections_open"] == 2

    def test_renewed_token_is_applied_in_place(self) -> None:
        provider, _ = _provider({"alice": ["t1", "t2"]})
        cluster = MagicMock()

        with (
            patch(ACCESS, return_value=_access("alice")),
            patch(CONNECT, return_value=cluster) as connect,
            patch("providers.operational_jwt.JwtAuthenticator") as authenticator,
        ):
            provider.get_cluster(MagicMock())
            provider.get_cluster(MagicMock())

        connect.assert_called_once()
        authenticator.assert_called_once_with("t2")
        cluster.set_authenticator.assert_called_once_with(authenticator.return_value)

    def test_unchanged_token_does_not_re_authenticate(self) -> None:
        provider, _ = _provider({"alice": ["t1"]})
        cluster = MagicMock()
        with (
            patch(ACCESS, return_value=_access("alice")),
            patch(CONNECT, return_value=cluster),
        ):
            provider.get_cluster(MagicMock())
            provider.get_cluster(MagicMock())
        cluster.set_authenticator.assert_not_called()

    def test_no_authenticated_user_is_refused(self) -> None:
        provider, exchanger = _provider({})
        with (
            patch(ACCESS, return_value=None),
            patch(CONNECT) as connect,
            pytest.raises(ClusterTokenError, match="no OAuth access token"),
        ):
            provider.get_cluster(MagicMock())
        connect.assert_not_called()
        assert exchanger.calls == []

    def test_token_without_subject_is_refused(self) -> None:
        provider, exchanger = _provider({})
        with (
            patch(ACCESS, return_value=_access(None)),
            pytest.raises(ClusterTokenError, match="no 'sub' claim"),
        ):
            provider.get_cluster(MagicMock())
        assert exchanger.calls == []

    def test_exchange_failure_propagates_without_connecting(self) -> None:
        provider, exchanger = _provider({})
        exchanger.token_for = MagicMock(side_effect=ClusterTokenError("denied"))  # type: ignore[method-assign]
        with (
            patch(ACCESS, return_value=_access("alice")),
            patch(CONNECT) as connect,
            pytest.raises(ClusterTokenError, match="denied"),
        ):
            provider.get_cluster(MagicMock())
        connect.assert_not_called()


class TestRestAuthAndLifecycle:
    def test_rest_auth_carries_the_callers_jwt2(self) -> None:
        provider, _ = _provider({"alice": ["jwt2-alice"], "bob": ["jwt2-bob"]})
        with patch(ACCESS, return_value=_access("bob")):
            assert provider.rest_auth() == {
                "headers": {"Authorization": "Bearer jwt2-bob"}
            }

    def test_rest_auth_without_user_is_refused(self) -> None:
        provider, _ = _provider({})
        with patch(ACCESS, return_value=None), pytest.raises(ClusterTokenError):
            provider.rest_auth()

    def test_close_closes_every_cluster_and_the_exchanger(self) -> None:
        provider, exchanger = _provider({"alice": ["a"], "bob": ["b"]})
        clusters = [MagicMock(), MagicMock()]
        with patch(CONNECT, side_effect=clusters):
            for sub in ("alice", "bob"):
                with patch(ACCESS, return_value=_access(sub)):
                    provider.get_cluster(MagicMock())

        clusters[0].close.side_effect = RuntimeError("already closed")
        provider.close()

        for c in clusters:
            c.close.assert_called_once()
        assert exchanger.closed
        assert not provider.is_connected(MagicMock())

    def test_configuration_reports_mode_without_secret(self) -> None:
        provider, _ = _provider({})
        config = provider.get_configuration(MagicMock())
        assert config["cluster_auth_mode"] == "jwt_token_exchange"
        assert config["cluster_jwt_client_secret_configured"] is True
        assert "s3cret" not in repr(config)


class TestFactory:
    def test_token_exchange_mode_builds_the_exchange_provider(self) -> None:
        provider = build_operational_provider(SETTINGS)
        try:
            assert isinstance(provider, TokenExchangeOperationalClusterProvider)
        finally:
            provider.close()  # type: ignore[attr-defined]

    def test_client_credentials_mode_is_unchanged(self) -> None:
        provider = build_operational_provider(
            {**SETTINGS, "cluster_jwt_mode": "client_credentials"}
        )
        try:
            assert isinstance(provider, JwtOperationalClusterProvider)
        finally:
            provider.close()  # type: ignore[attr-defined]

    def test_missing_mode_defaults_to_client_credentials(self) -> None:
        settings = {k: v for k, v in SETTINGS.items() if k != "cluster_jwt_mode"}
        provider = build_operational_provider(settings)
        try:
            assert isinstance(provider, JwtOperationalClusterProvider)
        finally:
            provider.close()  # type: ignore[attr-defined]
