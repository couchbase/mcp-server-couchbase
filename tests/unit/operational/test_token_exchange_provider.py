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


# --- bounding per-user connections -------------------------------------------

CLOCK = "providers.operational_jwt.time.time"
IDLE = 1800
SWEEP = 60
MIN_IDLE = 300


class _Clock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(CLOCK, fake)
    return fake


def _bounded(
    subjects: list[str], idle_timeout: float = IDLE, max_connections: int = 100
):
    exchanger = _StubExchanger({s: [f"jwt2-{s}"] for s in subjects})
    provider = TokenExchangeOperationalClusterProvider(
        settings=SETTINGS,
        exchanger=exchanger,  # type: ignore[arg-type]
        idle_timeout=idle_timeout,
        max_connections=max_connections,
    )
    clusters = {s: MagicMock(name=f"cluster-{s}") for s in subjects}
    return provider, clusters


def _call_as(provider, clusters, subject: str):
    with (
        patch(ACCESS, return_value=_access(subject)),
        patch(CONNECT, side_effect=lambda *a: clusters[subject]),
    ):
        return provider.get_cluster(MagicMock())


def _key(subject: str) -> tuple[str, str, tuple[str, ...]]:
    """Connection key for ``_access(subject)`` (no client, no scopes)."""
    return (subject, "", ())


def _open(provider) -> set[str]:
    return {key[0] for key in provider._clusters}


class TestIdleTimeout:
    def test_idle_connection_is_closed_on_another_users_call(
        self, clock: _Clock
    ) -> None:
        provider, clusters = _bounded(["alice", "bob"])
        _call_as(provider, clusters, "alice")
        clock.now += IDLE + 1
        _call_as(provider, clusters, "bob")

        clusters["alice"].close.assert_called_once()
        assert _open(provider) == {"bob"}

    def test_connection_used_within_the_timeout_stays_open(self, clock: _Clock) -> None:
        provider, clusters = _bounded(["alice", "bob"])
        _call_as(provider, clusters, "alice")
        clock.now += IDLE - 10
        _call_as(provider, clusters, "alice")  # activity resets the idle clock
        clock.now += IDLE - 10
        _call_as(provider, clusters, "bob")

        clusters["alice"].close.assert_not_called()
        assert _open(provider) == {"alice", "bob"}

    def test_returning_user_reconnects_after_being_closed(self, clock: _Clock) -> None:
        provider, clusters = _bounded(["alice", "bob"])
        _call_as(provider, clusters, "alice")
        clock.now += IDLE + 1
        _call_as(provider, clusters, "bob")
        fresh = MagicMock(name="alice-again")
        clusters["alice"] = fresh

        assert _call_as(provider, clusters, "alice") is fresh
        assert _open(provider) == {"alice", "bob"}

    def test_the_callers_own_connection_is_never_swept(self, clock: _Clock) -> None:
        provider, clusters = _bounded(["alice"])
        first = _call_as(provider, clusters, "alice")
        clock.now += IDLE * 3
        assert _call_as(provider, clusters, "alice") is first
        first.close.assert_not_called()

    def test_sweeps_are_throttled(self, clock: _Clock) -> None:
        provider, clusters = _bounded(["alice", "bob"])
        start = clock.now
        _call_as(provider, clusters, "alice")  # sweep runs at start
        clock.now = start + IDLE - 30
        _call_as(provider, clusters, "bob")  # sweep runs; alice not idle yet

        clock.now = start + IDLE + 1  # alice now idle, but next sweep not due
        _call_as(provider, clusters, "bob")
        clusters["alice"].close.assert_not_called()

        clock.now = start + IDLE - 30 + SWEEP  # sweep due again
        _call_as(provider, clusters, "bob")
        clusters["alice"].close.assert_called_once()

    def test_a_user_mid_call_is_not_closed(self, clock: _Clock) -> None:
        provider, clusters = _bounded(["alice", "bob"])
        _call_as(provider, clusters, "alice")
        clock.now += IDLE + 1
        with provider._lock_for(_key("alice")):  # a call for alice is in progress
            _call_as(provider, clusters, "bob")
        clusters["alice"].close.assert_not_called()
        assert "alice" in _open(provider)

    def test_rest_calls_count_as_use(self, clock: _Clock) -> None:
        provider, clusters = _bounded(["alice", "bob"])
        _call_as(provider, clusters, "alice")
        clock.now += IDLE - 10
        with patch(ACCESS, return_value=_access("alice")):
            provider.rest_auth()
        clock.now += 20
        _call_as(provider, clusters, "bob")
        clusters["alice"].close.assert_not_called()

    def test_zero_disables(self, clock: _Clock) -> None:
        provider, clusters = _bounded(["alice", "bob"], idle_timeout=0)
        _call_as(provider, clusters, "alice")
        clock.now += IDLE * 10
        _call_as(provider, clusters, "bob")
        clusters["alice"].close.assert_not_called()

    def test_close_failure_does_not_break_the_call(self, clock: _Clock) -> None:
        provider, clusters = _bounded(["alice", "bob"])
        _call_as(provider, clusters, "alice")
        clusters["alice"].close.side_effect = RuntimeError("already gone")
        clock.now += IDLE + 1
        assert _call_as(provider, clusters, "bob") is clusters["bob"]
        assert _open(provider) == {"bob"}


class TestConnectionCap:
    def test_new_user_at_the_cap_evicts_the_least_recently_used(
        self, clock: _Clock
    ) -> None:
        provider, clusters = _bounded(["a", "b", "c"], max_connections=2)
        _call_as(provider, clusters, "a")
        clock.now += 10
        _call_as(provider, clusters, "b")
        clock.now += MIN_IDLE + 10  # both idle long enough to be evicted

        _call_as(provider, clusters, "c")

        clusters["a"].close.assert_called_once()  # oldest
        clusters["b"].close.assert_not_called()
        assert _open(provider) == {"b", "c"}

    def test_recently_used_connections_are_not_evicted(
        self, clock: _Clock, caplog: pytest.LogCaptureFixture
    ) -> None:
        provider, clusters = _bounded(["a", "b", "c"], max_connections=2)
        _call_as(provider, clusters, "a")
        _call_as(provider, clusters, "b")
        clock.now += MIN_IDLE - 10  # may still be serving calls

        _call_as(provider, clusters, "c")

        clusters["a"].close.assert_not_called()
        clusters["b"].close.assert_not_called()
        assert _open(provider) == {"a", "b", "c"}
        assert "above the cap of 2" in caplog.text

    def test_existing_user_at_the_cap_evicts_nothing(self, clock: _Clock) -> None:
        provider, clusters = _bounded(["a", "b"], max_connections=2)
        _call_as(provider, clusters, "a")
        _call_as(provider, clusters, "b")
        clock.now += MIN_IDLE + 10
        _call_as(provider, clusters, "a")
        clusters["b"].close.assert_not_called()

    def test_idle_and_cap_together(self, clock: _Clock) -> None:
        provider, clusters = _bounded(["a", "b", "c"], max_connections=2)
        _call_as(provider, clusters, "a")
        clock.now += IDLE + 1
        _call_as(provider, clusters, "b")  # a closed as idle
        _call_as(provider, clusters, "c")  # room again: nothing evicted
        clusters["b"].close.assert_not_called()
        assert _open(provider) == {"b", "c"}

    def test_configuration_reports_the_limits(self) -> None:
        provider, _ = _bounded([], idle_timeout=IDLE, max_connections=100)
        config = provider.get_configuration(MagicMock())
        assert config["cluster_connection_idle_timeout_seconds"] == IDLE
        assert config["cluster_max_connections"] == 100


def test_production_defaults() -> None:
    from cb_mcp.utils.constants import (  # noqa: PLC0415
        CLUSTER_JWT_CONNECTION_IDLE_TIMEOUT_SECONDS,
        CLUSTER_JWT_CONNECTION_SWEEP_INTERVAL_SECONDS,
        CLUSTER_JWT_EVICTION_MIN_IDLE_SECONDS,
        CLUSTER_JWT_MAX_CONNECTIONS,
    )

    assert CLUSTER_JWT_CONNECTION_IDLE_TIMEOUT_SECONDS == IDLE
    assert CLUSTER_JWT_MAX_CONNECTIONS == 100
    assert CLUSTER_JWT_EVICTION_MIN_IDLE_SECONDS == MIN_IDLE
    assert CLUSTER_JWT_CONNECTION_SWEEP_INTERVAL_SECONDS == SWEEP
    provider = TokenExchangeOperationalClusterProvider(
        settings=SETTINGS,
        exchanger=_StubExchanger({}),  # type: ignore[arg-type]
    )
    config = provider.get_configuration(MagicMock())
    assert config["cluster_connection_idle_timeout_seconds"] == IDLE
    assert config["cluster_max_connections"] == 100


class TestTokenAppliedUnderTheUsersLock:
    """Regression (PR #389 review): JWT2 was fetched before taking the user's
    lock, so a call that paused after fetching could apply its older token over
    a newer one another call had just applied."""

    def test_exchange_happens_while_the_users_lock_is_held(self) -> None:
        provider, exchanger = _provider({"alice": ["t1"]})
        held: list[bool] = []
        real = exchanger.token_for

        def token_for(*args: Any, **kwargs: Any) -> str:
            held.append(provider._lock_for(_key("alice")).locked())
            return real(*args, **kwargs)

        exchanger.token_for = token_for  # type: ignore[method-assign]
        with (
            patch(ACCESS, return_value=_access("alice")),
            patch(CONNECT, return_value=MagicMock()),
        ):
            provider.get_cluster(MagicMock())
            provider.get_cluster(MagicMock())

        assert held == [True, True]

    def test_a_paused_call_cannot_apply_an_older_token(self) -> None:
        import threading  # noqa: PLC0415

        provider, _ = _provider({"alice": ["t1"]})
        cluster = MagicMock()
        old, new = "t2-old", "t3-new"
        tokens = iter(["t1", old, new])
        inside = threading.Event()
        release = threading.Event()

        def token_for(*_: Any, **__: Any) -> str:
            token = next(tokens)
            if token is old:  # call A fetched, then stalls
                inside.set()
                release.wait(5)
            return token

        provider._exchanger.token_for = token_for  # type: ignore[method-assign]
        applied: list[str] = []
        cluster.set_authenticator.side_effect = applied.append

        with (
            patch(ACCESS, return_value=_access("alice")),
            patch(CONNECT, return_value=cluster),
            patch(
                "providers.operational_jwt.JwtAuthenticator",
                side_effect=lambda t: t,
            ),
        ):
            provider.get_cluster(MagicMock())  # opens with t1
            a = threading.Thread(target=provider.get_cluster, args=(MagicMock(),))
            a.start()
            assert inside.wait(5)
            b = threading.Thread(target=provider.get_cluster, args=(MagicMock(),))
            b.start()
            b.join(0.2)
            assert b.is_alive(), "B must wait for A's lock, not race ahead"
            release.set()
            a.join(5)
            b.join(5)

        # A applies its token, then B applies the newer one: newest wins.
        assert applied == [old, new]
        assert provider._clusters[_key("alice")].applied_token is new


def _access_ctx(
    sub: str,
    token: str = "jwt1",  # noqa: S107
    client: str = "mcp-client",
    scopes: tuple[str, ...] = ("couchbase-mcp:read", "couchbase-mcp:write"),
):
    return SimpleNamespace(
        token=token,
        claims={"sub": sub, "azp": client},
        expires_at=999,
        client_id=client,
        scopes=list(scopes),
    )


class TestConnectionsPerAuthorizationContext:
    """Regression (PR #389 review): calls whose JWT1s differ in client or
    scopes may get different JWT2s, so they must not share a connection whose
    authenticator is swapped per call. A refreshed JWT1 in the same context
    keeps using the same connection."""

    def _provider(self):
        exchanger = MagicMock()
        exchanger.token_for.side_effect = lambda jwt1, *_a, **_k: f"jwt2-for-{jwt1}"
        provider = TokenExchangeOperationalClusterProvider(
            settings=SETTINGS, exchanger=exchanger
        )
        return provider

    def _call(self, provider, access, cluster):
        with (
            patch(ACCESS, return_value=access),
            patch(CONNECT, return_value=cluster) as connect,
            patch("providers.operational_jwt.JwtAuthenticator", side_effect=str),
        ):
            got = provider.get_cluster(MagicMock())
        return got, connect

    def test_refreshed_jwt1_reuses_the_connection(self) -> None:
        provider = self._provider()
        cluster = MagicMock()
        self._call(provider, _access_ctx("alice", token="jwt1-v1"), cluster)
        got, connect = self._call(
            provider, _access_ctx("alice", token="jwt1-v2"), MagicMock()
        )
        assert got is cluster
        connect.assert_not_called()
        cluster.set_authenticator.assert_called_once_with("jwt2-for-jwt1-v2")

    def test_a_different_client_gets_its_own_connection(self) -> None:
        provider = self._provider()
        first, second = MagicMock(), MagicMock()
        self._call(provider, _access_ctx("alice", client="vscode"), first)
        got, _ = self._call(provider, _access_ctx("alice", client="cli"), second)
        assert got is second
        first.set_authenticator.assert_not_called()

    def test_different_scopes_get_their_own_connection(self) -> None:
        provider = self._provider()
        broad, narrow = MagicMock(), MagicMock()
        self._call(provider, _access_ctx("alice"), broad)
        got, _ = self._call(
            provider, _access_ctx("alice", scopes=("couchbase-mcp:read",)), narrow
        )
        assert got is narrow
        broad.set_authenticator.assert_not_called()

    def test_scope_order_does_not_matter(self) -> None:
        provider = self._provider()
        cluster = MagicMock()
        self._call(provider, _access_ctx("alice", scopes=("a", "b")), cluster)
        got, connect = self._call(
            provider, _access_ctx("alice", scopes=("b", "a")), MagicMock()
        )
        assert got is cluster
        connect.assert_not_called()

    def test_scopes_fall_back_to_the_scope_claim(self) -> None:
        access = SimpleNamespace(
            token="t",
            claims={"sub": "alice", "azp": "c", "scope": "b a"},
            expires_at=1,
        )
        from providers.operational_jwt import _connection_key  # noqa: PLC0415

        assert _connection_key(access, "alice") == ("alice", "c", ("a", "b"))


def test_provider_lock_pool_is_fixed_size() -> None:
    """Regression (PR #389 review): connection locks survived eviction and
    grew with every user; they now come from a fixed pool."""
    from cb_mcp.cluster_auth import LockStripes  # noqa: PLC0415

    provider, clusters = _bounded([f"u{i}" for i in range(300)], idle_timeout=1)
    for i in range(300):
        _call_as(provider, clusters, f"u{i}")
    assert isinstance(provider._locks, LockStripes)
    assert not hasattr(provider, "_subject_locks")
    assert provider._lock_for(_key("u1")) is provider._lock_for(_key("u1"))
