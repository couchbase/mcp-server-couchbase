"""Tests for couchbase.mcp.data_source.connection.setup.duration, recorded by each cluster provider."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from providers.operational import OperationalClusterProvider
from providers.operational_insights import OperationalInsightsClusterProvider
from providers.operational_jwt import (
    JwtOperationalClusterProvider,
    TokenExchangeOperationalClusterProvider,
)

NAME = "couchbase.mcp.data_source.connection.setup.duration"
STATIC_CONNECT = "providers.operational.connect_to_couchbase_cluster"
INSIGHTS_CONNECT = (
    "providers.operational_insights.connect_to_operational_insights_cluster"
)
JWT_CONNECT = "providers.operational_jwt.connect_to_couchbase_cluster_with_jwt"
ACCESS = "providers.operational_jwt.get_access_token"


class _Tokens:
    """A token source / exchanger returning the next token in a list."""

    def __init__(self, tokens):
        self._tokens = list(tokens)

    def token(self):
        return self._tokens.pop(0) if len(self._tokens) > 1 else self._tokens[0]

    def token_for(self, subject_token, subject, subject_expires_at=None):
        return self.token()

    def close(self):
        pass


def _reader_and_meter():
    reader = InMemoryMetricReader()
    return reader, MeterProvider(metric_readers=[reader]).get_meter("t")


def _count(reader):
    data = reader.get_metrics_data()
    points = [
        p
        for rm in (data.resource_metrics if data else [])
        for sm in rm.scope_metrics
        for m in sm.metrics
        if m.name == NAME
        for p in m.data.data_points
    ]
    assert len(points) <= 1
    return points[0].count if points else 0


def _access(sub):
    return SimpleNamespace(token="jwt1", claims={"sub": sub}, expires_at=999)


def _build(factory, meter):
    """Build a provider whose setup histogram lives on ``meter``."""
    with patch(
        "cb_mcp.otel.metrics.connection_setup.metrics.get_meter", return_value=meter
    ):
        return factory()


class TestSharedConnection:
    @pytest.mark.parametrize(
        ("factory", "connect"),
        [
            (
                lambda: OperationalClusterProvider({"connection_string": "x"}),
                STATIC_CONNECT,
            ),
            (lambda: OperationalInsightsClusterProvider({}), INSIGHTS_CONNECT),
            (lambda: JwtOperationalClusterProvider({}, _Tokens(["t1"])), JWT_CONNECT),
        ],
        ids=["static", "operational-insights", "client-credentials"],
    )
    def test_only_the_first_call_is_recorded(self, factory, connect):
        reader, meter = _reader_and_meter()
        provider = _build(factory, meter)
        with patch(connect, return_value=MagicMock()):
            for _ in range(3):
                provider.get_cluster(MagicMock())
        assert _count(reader) == 1

    @pytest.mark.parametrize(
        ("factory", "connect"),
        [
            (
                lambda: OperationalClusterProvider({"connection_string": "x"}),
                STATIC_CONNECT,
            ),
            (lambda: OperationalInsightsClusterProvider({}), INSIGHTS_CONNECT),
            (lambda: JwtOperationalClusterProvider({}, _Tokens(["t1"])), JWT_CONNECT),
        ],
        ids=["static", "operational-insights", "client-credentials"],
    )
    def test_a_failed_connect_records_nothing(self, factory, connect):
        reader, meter = _reader_and_meter()
        provider = _build(factory, meter)
        with (
            patch(connect, side_effect=RuntimeError("down")),
            pytest.raises(RuntimeError),
        ):
            provider.get_cluster(MagicMock())
        assert _count(reader) == 0

    def test_a_renewed_client_credentials_token_is_not_a_setup(self):
        reader, meter = _reader_and_meter()
        provider = _build(
            lambda: JwtOperationalClusterProvider({}, _Tokens(["t1", "t2"])), meter
        )
        with (
            patch(JWT_CONNECT, return_value=MagicMock()),
            patch("providers.operational_jwt.JwtAuthenticator"),
        ):
            provider.get_cluster(MagicMock())
            provider.get_cluster(MagicMock())
        assert _count(reader) == 1


class TestPerUserConnections:
    def _provider(self, meter, tokens=("t1",)):
        return _build(
            lambda: TokenExchangeOperationalClusterProvider({}, _Tokens(tokens)), meter
        )

    def test_each_users_first_call_is_a_setup(self):
        reader, meter = _reader_and_meter()
        provider = self._provider(meter)
        with patch(JWT_CONNECT, return_value=MagicMock()):
            for who in ("alice", "bob", "alice", "bob"):
                with patch(ACCESS, return_value=_access(who)):
                    provider.get_cluster(MagicMock())
        assert _count(reader) == 2

    def test_a_renewed_token_is_not_a_setup(self):
        reader, meter = _reader_and_meter()
        provider = self._provider(meter, ("t1", "t2"))
        with (
            patch(ACCESS, return_value=_access("alice")),
            patch(JWT_CONNECT, return_value=MagicMock()),
            patch("providers.operational_jwt.JwtAuthenticator"),
        ):
            provider.get_cluster(MagicMock())
            provider.get_cluster(MagicMock())
        assert _count(reader) == 1

    def test_a_failed_connect_records_nothing(self):
        reader, meter = _reader_and_meter()
        provider = self._provider(meter)
        with (
            patch(ACCESS, return_value=_access("alice")),
            patch(JWT_CONNECT, side_effect=RuntimeError("down")),
            pytest.raises(RuntimeError),
        ):
            provider.get_cluster(MagicMock())
        assert _count(reader) == 0


def test_works_with_no_provider_installed():
    """Metrics off: the global meter is a no-op and the call is unaffected."""
    provider = OperationalClusterProvider({"connection_string": "x"})
    cluster = MagicMock()
    with patch(STATIC_CONNECT, return_value=cluster):
        assert provider.get_cluster(MagicMock()) is cluster
