"""Tests for cluster-side JWT authentication in token-exchange mode.

The caller's MCP token (JWT1) is exchanged, RFC 8693, for a cluster token
(JWT2) carrying the same subject. Properties asserted directly:

* **Per-user identity.** Each subject gets its own JWT2 and cache entry; one
  user's token is never served to another.
* **No outliving JWT1.** A cached JWT2 is capped at JWT1's expiry.
* **Fail closed.** A failed exchange raises and leaves nothing cached.
* **No secret leakage.** Neither the client secret nor the user's JWT1 appears
  in a log record or a raised message.
* **Mode selection.** OAuth on selects token exchange; OAuth off selects
  client credentials.
"""

from __future__ import annotations

import logging
import time

import httpx
import pytest

from cb_mcp.cluster_auth import (
    ClusterAuthConfigError,
    ClusterJwtConfig,
    ClusterTokenError,
    TokenExchangeSource,
    resolve_cluster_jwt,
)
from cb_mcp.utils.constants import (
    CLUSTER_JWT_GRANT_TOKEN_EXCHANGE,
    CLUSTER_JWT_MODE_CLIENT_CREDENTIALS,
    CLUSTER_JWT_MODE_TOKEN_EXCHANGE,
    CLUSTER_JWT_REFRESH_SKEW_SECONDS,
    CLUSTER_JWT_TOKEN_TYPE_ACCESS_TOKEN,
)

CONFIG = ClusterJwtConfig(
    token_url="https://auth.example.com/oauth/token",
    client_id="mcp-server",
    client_secret="s3cret",
    audience="couchbase-cluster",
    mode=CLUSTER_JWT_MODE_TOKEN_EXCHANGE,
)

JWT1_ALICE = "jwt1-alice-secret-token"
JWT1_BOB = "jwt1-bob-secret-token"

FULL = {
    "token_url": CONFIG.token_url,
    "client_id": CONFIG.client_id,
    "client_secret": CONFIG.client_secret,
    "audience": CONFIG.audience,
}


class _FakeClient:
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


def _ok(token: str, expires_in: int = 3600) -> httpx.Response:
    return _response({"access_token": token, "expires_in": expires_in})


class _Clock:
    """Stand-in for time.time that tests advance explicitly."""

    def __init__(self) -> None:
        self.now = 1_700_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr("cb_mcp.cluster_auth.time.time", fake)
    return fake


def _source(
    responses: list[object], config: ClusterJwtConfig = CONFIG
) -> tuple[TokenExchangeSource, _FakeClient]:
    client = _FakeClient(responses)
    return TokenExchangeSource(config, http_client=client), client  # type: ignore[arg-type]


# --- configuration resolution ------------------------------------------------


class TestResolveMode:
    """The grant follows MCP OAuth; there is no separate mode setting."""

    def test_without_oauth_uses_client_credentials(self) -> None:
        config = resolve_cluster_jwt(**FULL, oauth_enabled=False)
        assert config is not None
        assert config.mode == CLUSTER_JWT_MODE_CLIENT_CREDENTIALS

    def test_oauth_off_is_the_default(self) -> None:
        config = resolve_cluster_jwt(**FULL)
        assert config is not None
        assert config.mode == CLUSTER_JWT_MODE_CLIENT_CREDENTIALS

    def test_with_oauth_uses_token_exchange(self) -> None:
        config = resolve_cluster_jwt(**FULL, oauth_enabled=True)
        assert config is not None
        assert config.mode == CLUSTER_JWT_MODE_TOKEN_EXCHANGE

    def test_oauth_alone_does_not_enable_cluster_jwt(self) -> None:
        assert (
            resolve_cluster_jwt(
                token_url=None,
                client_id=None,
                client_secret=None,
                audience=None,
                oauth_enabled=True,
            )
            is None
        )

    def test_incomplete_with_oauth_names_token_exchange(self) -> None:
        with pytest.raises(ClusterAuthConfigError, match="token exchange"):
            resolve_cluster_jwt(**{**FULL, "audience": None}, oauth_enabled=True)

    def test_static_password_still_conflicts(self) -> None:
        with pytest.raises(ClusterAuthConfigError, match="CB_PASSWORD"):
            resolve_cluster_jwt(**FULL, password="password", oauth_enabled=True)

    def test_repr_shows_mode_but_not_secret(self) -> None:
        text = repr(CONFIG)
        assert "token_exchange" in text
        assert "s3cret" not in text


# --- the exchange request ----------------------------------------------------


class TestExchangeRequest:
    def test_posts_an_rfc8693_exchange(self) -> None:
        source, client = _source([_ok("jwt2-alice")])

        assert source.token_for(JWT1_ALICE, "alice") == "jwt2-alice"

        url, data = client.calls[0]
        assert url == CONFIG.token_url
        assert data == {
            "grant_type": CLUSTER_JWT_GRANT_TOKEN_EXCHANGE,
            "client_id": "mcp-server",
            "client_secret": "s3cret",
            "subject_token": JWT1_ALICE,
            "subject_token_type": CLUSTER_JWT_TOKEN_TYPE_ACCESS_TOKEN,
            "requested_token_type": CLUSTER_JWT_TOKEN_TYPE_ACCESS_TOKEN,
            "audience": "couchbase-cluster",
        }

    def test_scope_is_sent_when_configured(self) -> None:
        config = ClusterJwtConfig(
            token_url=CONFIG.token_url,
            client_id=CONFIG.client_id,
            client_secret=CONFIG.client_secret,
            audience=CONFIG.audience,
            scope="couchbase",
            mode=CLUSTER_JWT_MODE_TOKEN_EXCHANGE,
        )
        source, client = _source([_ok("jwt2")], config)
        source.token_for(JWT1_ALICE, "alice")
        assert client.calls[0][1]["scope"] == "couchbase"


# --- per-subject caching -----------------------------------------------------


class TestCaching:
    def test_same_subject_reuses_the_cached_token(self) -> None:
        source, client = _source([_ok("jwt2-alice")])
        assert source.token_for(JWT1_ALICE, "alice") == "jwt2-alice"
        assert source.token_for(JWT1_ALICE, "alice") == "jwt2-alice"
        assert len(client.calls) == 1

    def test_each_subject_gets_its_own_token(self) -> None:
        source, client = _source([_ok("jwt2-alice"), _ok("jwt2-bob")])

        assert source.token_for(JWT1_ALICE, "alice") == "jwt2-alice"
        assert source.token_for(JWT1_BOB, "bob") == "jwt2-bob"
        assert source.token_for(JWT1_ALICE, "alice") == "jwt2-alice"

        assert [d["subject_token"] for _, d in client.calls] == [JWT1_ALICE, JWT1_BOB]

    def test_a_stale_token_is_exchanged_again(self, clock: _Clock) -> None:
        source, client = _source([_ok("first", 600), _ok("second")])
        assert source.token_for(JWT1_ALICE, "alice") == "first"
        clock.now += 600 - CLUSTER_JWT_REFRESH_SKEW_SECONDS
        assert source.token_for(JWT1_ALICE, "alice") == "second"
        assert len(client.calls) == 2

    def test_expiry_survives_host_sleep(self, clock: _Clock) -> None:
        # Regression: expiry was tracked on time.monotonic, which stops while
        # a Mac sleeps, so after a long sleep an expired JWT2 still looked
        # fresh and Couchbase rejected every call ("auth stale"). Wall-clock
        # time passing during sleep must make the cached token stale.
        source, client = _source([_ok("before-sleep", 3600), _ok("after-wake")])
        assert source.token_for(JWT1_ALICE, "alice") == "before-sleep"
        clock.now += 6 * 3600  # five hours asleep, token long expired
        assert source.token_for(JWT1_ALICE, "alice") == "after-wake"
        assert len(client.calls) == 2

    def test_jwt2_never_outlives_jwt1(self) -> None:
        # JWT2 would live an hour, but JWT1 expires inside the refresh skew,
        # so the cached JWT2 is already stale and the next call re-exchanges.
        source, client = _source([_ok("first"), _ok("second")])
        jwt1_exp = time.time() + CLUSTER_JWT_REFRESH_SKEW_SECONDS / 2

        source.token_for(JWT1_ALICE, "alice", subject_expires_at=jwt1_exp)
        assert source.token_for(JWT1_ALICE, "alice", subject_expires_at=jwt1_exp) == (
            "second"
        )
        assert len(client.calls) == 2

    def test_invalidate_forces_a_new_exchange(self) -> None:
        source, _ = _source([_ok("first"), _ok("second")])
        source.token_for(JWT1_ALICE, "alice")
        source.invalidate("alice")
        assert source.token_for(JWT1_ALICE, "alice") == "second"

    def test_close_closes_only_an_owned_client(self) -> None:
        source, client = _source([])
        source.close()
        assert client.closed is False


# --- failure handling --------------------------------------------------------


class TestFailClosed:
    @pytest.mark.parametrize(
        "outcome",
        [
            httpx.ConnectError("refused"),
            _response({"error": "invalid_grant"}, status=400),
            _response({"error": "unauthorized_client"}, status=401),
            _response({"token_type": "Bearer"}),
        ],
        ids=["unreachable", "http-400", "http-401", "no-access-token"],
    )
    def test_failure_raises(self, outcome: object) -> None:
        source, _ = _source([outcome])
        with pytest.raises(ClusterTokenError):
            source.token_for(JWT1_ALICE, "alice")

    def test_failure_drops_the_cached_token(self, clock: _Clock) -> None:
        source, _ = _source(
            [_ok("first", 600), _response({}, status=400), _ok("third")]
        )
        source.token_for(JWT1_ALICE, "alice")
        clock.now += 600
        with pytest.raises(ClusterTokenError):
            source.token_for(JWT1_ALICE, "alice")
        assert source.token_for(JWT1_ALICE, "alice") == "third"

    def test_one_users_failure_does_not_affect_another(self) -> None:
        source, _ = _source([_ok("jwt2-alice"), _response({}, status=403)])
        source.token_for(JWT1_ALICE, "alice")
        with pytest.raises(ClusterTokenError):
            source.token_for(JWT1_BOB, "bob")
        assert source.token_for(JWT1_ALICE, "alice") == "jwt2-alice"


class TestNoLeakage:
    def test_secret_and_user_token_absent_from_logs_and_errors(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The rejection body echoes the request, as some servers do.
        echo = _response(
            {"error": "invalid_request", "echo": f"{JWT1_ALICE} s3cret"}, status=400
        )
        source, _ = _source([_ok("jwt2-alice"), echo])
        caplog.set_level(logging.DEBUG)

        source.token_for(JWT1_ALICE, "alice")
        source.invalidate("alice")
        with pytest.raises(ClusterTokenError) as excinfo:
            source.token_for(JWT1_ALICE, "alice")

        for text in (caplog.text, str(excinfo.value)):
            assert "s3cret" not in text
            assert JWT1_ALICE not in text
            assert "jwt2-alice" not in text
        assert "subject=alice" in caplog.text


class TestCacheIsBoundToTheJwt1:
    """Regression (PR #389 review): JWT2 was cached by subject alone, so a
    different JWT1 for the same user (another client, narrower scopes, a new
    session) reused a JWT2 obtained with the first one, bypassing whatever the
    authorization server would have decided for the second."""

    def test_a_different_jwt1_for_the_same_user_is_exchanged(self) -> None:
        source, client = _source([_ok("jwt2-broad"), _ok("jwt2-narrow")])
        assert source.token_for("jwt1-broad", "alice") == "jwt2-broad"
        assert source.token_for("jwt1-narrow", "alice") == "jwt2-narrow"
        assert [d["subject_token"] for _, d in client.calls] == [
            "jwt1-broad",
            "jwt1-narrow",
        ]

    def test_each_jwt1_keeps_its_own_jwt2(self) -> None:
        source, client = _source([_ok("jwt2-a"), _ok("jwt2-b")])
        source.token_for("jwt1-a", "alice")
        source.token_for("jwt1-b", "alice")
        assert source.token_for("jwt1-a", "alice") == "jwt2-a"
        assert source.token_for("jwt1-b", "alice") == "jwt2-b"
        assert len(client.calls) == 2

    def test_invalidate_with_a_token_drops_only_that_entry(self) -> None:
        source, client = _source([_ok("jwt2-a"), _ok("jwt2-b"), _ok("jwt2-a2")])
        source.token_for("jwt1-a", "alice")
        source.token_for("jwt1-b", "alice")
        source.invalidate("alice", "jwt1-a")
        assert source.token_for("jwt1-b", "alice") == "jwt2-b"  # still cached
        assert source.token_for("jwt1-a", "alice") == "jwt2-a2"  # re-exchanged
        assert len(client.calls) == 3

    def test_invalidate_without_a_token_drops_every_entry_for_the_user(
        self,
    ) -> None:
        source, _ = _source([_ok("a"), _ok("b"), _ok("bob"), _ok("a2"), _ok("b2")])
        source.token_for("jwt1-a", "alice")
        source.token_for("jwt1-b", "alice")
        source.token_for(JWT1_BOB, "bob")
        source.invalidate("alice")
        assert source.token_for(JWT1_BOB, "bob") == "bob"
        assert source.token_for("jwt1-a", "alice") == "a2"
        assert source.token_for("jwt1-b", "alice") == "b2"

    def test_the_cache_does_not_hold_jwt1(self) -> None:
        source, _ = _source([_ok("jwt2")])
        source.token_for(JWT1_ALICE, "alice")
        assert JWT1_ALICE not in repr(source._cache)


class TestLocksDoNotGrowWithUsers:
    """Regression (PR #389 review): a lock was added per subject and never
    removed, so memory grew with every user the process ever saw."""

    def test_lock_pool_is_fixed_size(self) -> None:
        from cb_mcp.cluster_auth import LockStripes  # noqa: PLC0415
        from cb_mcp.utils.constants import CLUSTER_JWT_LOCK_STRIPES  # noqa: PLC0415

        source, _ = _source([_response({}, status=400)] * 500)
        for i in range(500):
            with pytest.raises(ClusterTokenError):
                source.token_for(f"jwt1-{i}", f"user-{i}")
        assert isinstance(source._locks, LockStripes)
        assert len(source._locks) == CLUSTER_JWT_LOCK_STRIPES
        assert not hasattr(source, "_subject_locks")

    def test_same_key_same_lock(self) -> None:
        source, _ = _source([])
        assert source._lock_for("alice") is source._lock_for("alice")
