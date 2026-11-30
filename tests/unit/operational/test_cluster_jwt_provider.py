"""Behaviour of the JWT cluster provider and of REST credential selection.

The property under test throughout is that the configured cluster identity is
the one actually used: a renewed token reaches the open connection, and no
path falls back to static credentials.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cb_mcp.cluster_auth import ClusterTokenError
from cb_mcp.utils.operational.rest_auth import rest_auth
from providers.operational_jwt import JwtOperationalClusterProvider

SETTINGS: dict[str, Any] = {
    "connection_string": "couchbase://localhost",
    "ca_cert_path": None,
    "cluster_jwt_enabled": True,
    "cluster_jwt_token_url": "https://auth.example.com/oauth/token",
    "cluster_jwt_client_id": "mcp-server",
    "cluster_jwt_client_secret": "s3cret",
    "cluster_jwt_audience": "couchbase-cluster",
}

STATIC_SETTINGS: dict[str, Any] = {
    "username": "Administrator",
    "password": "password",
    "cluster_jwt_enabled": False,
}


class _StubTokenSource:
    def __init__(self, tokens: list[str]) -> None:
        self._tokens = list(tokens)
        self.closed = False

    def token(self) -> str:
        return self._tokens.pop(0) if len(self._tokens) > 1 else self._tokens[0]

    def close(self) -> None:
        self.closed = True


def _ctx(provider: object = None) -> SimpleNamespace:
    return SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context=SimpleNamespace(cluster_provider=provider)
        )
    )


class TestGetCluster:
    def test_first_call_connects_with_the_current_token(self) -> None:
        provider = JwtOperationalClusterProvider(
            settings=SETTINGS, token_source=_StubTokenSource(["t1"])
        )
        cluster = MagicMock()

        with patch(
            "providers.operational_jwt.connect_to_couchbase_cluster_with_jwt",
            return_value=cluster,
        ) as connect:
            assert provider.get_cluster(_ctx()) is cluster

        connect.assert_called_once_with("couchbase://localhost", "t1", None)

    def test_an_unchanged_token_does_not_re_authenticate(self) -> None:
        provider = JwtOperationalClusterProvider(
            settings=SETTINGS, token_source=_StubTokenSource(["t1"])
        )
        cluster = MagicMock()

        with patch(
            "providers.operational_jwt.connect_to_couchbase_cluster_with_jwt",
            return_value=cluster,
        ) as connect:
            provider.get_cluster(_ctx())
            provider.get_cluster(_ctx())

        assert connect.call_count == 1
        cluster.set_authenticator.assert_not_called()

    def test_a_renewed_token_is_applied_without_reconnecting(self) -> None:
        """Renewal must re-authenticate in place, not drop the connection."""
        provider = JwtOperationalClusterProvider(
            settings=SETTINGS, token_source=_StubTokenSource(["t1", "t2"])
        )
        cluster = MagicMock()

        with patch(
            "providers.operational_jwt.connect_to_couchbase_cluster_with_jwt",
            return_value=cluster,
        ) as connect:
            provider.get_cluster(_ctx())
            provider.get_cluster(_ctx())

        assert connect.call_count == 1
        cluster.set_authenticator.assert_called_once()
        assert cluster.set_authenticator.call_args[0][0]._token == "t2"  # noqa: S105

    def test_a_token_failure_propagates_rather_than_connecting(self) -> None:
        class _Failing:
            def token(self) -> str:
                raise ClusterTokenError("authorization server unreachable")

            def close(self) -> None:
                pass

        provider = JwtOperationalClusterProvider(
            settings=SETTINGS, token_source=_Failing()
        )
        with (
            patch(
                "providers.operational_jwt.connect_to_couchbase_cluster_with_jwt"
            ) as connect,
            pytest.raises(ClusterTokenError),
        ):
            provider.get_cluster(_ctx())

        connect.assert_not_called()


class TestLifecycleAndReporting:
    def test_close_closes_the_cluster_and_the_token_source(self) -> None:
        source = _StubTokenSource(["t1"])
        provider = JwtOperationalClusterProvider(settings=SETTINGS, token_source=source)
        cluster = MagicMock()

        with patch(
            "providers.operational_jwt.connect_to_couchbase_cluster_with_jwt",
            return_value=cluster,
        ):
            provider.get_cluster(_ctx())
        provider.close()

        cluster.close.assert_called_once()
        assert source.closed is True
        assert provider.is_connected(_ctx()) is False

    def test_configuration_reports_the_mode_without_the_secret(self) -> None:
        provider = JwtOperationalClusterProvider(
            settings=SETTINGS, token_source=_StubTokenSource(["t1"])
        )
        config = provider.get_configuration(_ctx())

        assert config["cluster_auth_mode"] == "jwt_client_credentials"
        assert config["cluster_jwt_client_secret_configured"] is True
        assert "s3cret" not in repr(config)


class TestRestAuthSelection:
    def test_static_mode_sends_basic_auth(self) -> None:
        assert rest_auth(_ctx(), STATIC_SETTINGS) == {
            "auth": ("Administrator", "password")
        }

    def test_static_mode_never_consults_the_provider(self) -> None:
        """A provider is not even looked at when the mode is static."""
        exploding = SimpleNamespace()
        assert rest_auth(_ctx(exploding), STATIC_SETTINGS)["auth"] == (
            "Administrator",
            "password",
        )

    def test_jwt_mode_sends_a_bearer_header(self) -> None:
        provider = JwtOperationalClusterProvider(
            settings=SETTINGS, token_source=_StubTokenSource(["t1"])
        )
        assert rest_auth(_ctx(provider), SETTINGS) == {
            "headers": {"Authorization": "Bearer t1"}
        }

    def test_jwt_mode_refuses_to_fall_back_when_the_provider_cannot_supply(
        self,
    ) -> None:
        """The failure that must never become a silent basic-auth request."""
        with pytest.raises(ClusterTokenError, match="cannot supply a bearer token"):
            rest_auth(_ctx(SimpleNamespace()), SETTINGS)
