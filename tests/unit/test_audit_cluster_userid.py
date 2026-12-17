"""The audit record's ``cb_userid`` with cluster JWT.

``cb_userid`` names the Couchbase user a call ran as. With a static username it
is that username. With cluster JWT there is none, so the provider reports it
per call from the cluster token actually used (PR #389 review):

* client credentials: the service account in the process-wide token;
* token exchange: the calling user, from the JWT2 cached for *their* JWT1, so
  two callers get two different values.

Properties asserted:

* The username is read from the token (``preferred_username``, else ``sub``)
  and unreadable input yields ``None`` rather than an error.
* Reporting never fetches or exchanges a token.
* The middleware asks the provider *after* the call, records ``None`` rather
  than another identity when the call never got a token, and falls back to the
  static value only for providers without the capability or when asking fails.
"""

from __future__ import annotations

import base64
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastmcp import Client, Context, FastMCP

from cb_mcp.audit.config import resolve_audit_config
from cb_mcp.audit.emitter import AuditLogger
from cb_mcp.audit.middleware import AuditMiddleware
from cb_mcp.audit.sink import AuditSink
from cb_mcp.cluster_auth import (
    ClusterJwtConfig,
    ClusterTokenSource,
    TokenExchangeSource,
    cluster_username,
)
from cb_mcp.utils.constants import (
    CLUSTER_JWT_MODE_CLIENT_CREDENTIALS,
    CLUSTER_JWT_MODE_TOKEN_EXCHANGE,
)
from providers.operational_jwt import (
    JwtOperationalClusterProvider,
    TokenExchangeOperationalClusterProvider,
)

ACCESS = "providers.operational_jwt.get_access_token"
TOKEN_URL = "https://auth.example.com/oauth/token"  # noqa: S105 - a URL, not a secret


def _jwt(**claims: object) -> str:
    """An unsigned JWT-shaped token carrying ``claims``."""

    def part(obj: object) -> str:
        raw = json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


class _FakeClient:
    """Answers each token request with the next canned access token."""

    def __init__(self, tokens: list[str]) -> None:
        self._tokens = list(tokens)
        self.requests = 0

    def post(self, url: str, data: dict) -> httpx.Response:
        self.requests += 1
        return httpx.Response(
            200,
            json={"access_token": self._tokens.pop(0), "expires_in": 3600},
            request=httpx.Request("POST", url),
        )

    def close(self) -> None:
        pass


def _config(mode: str) -> ClusterJwtConfig:
    return ClusterJwtConfig(
        token_url=TOKEN_URL,
        client_id="mcp-server",
        client_secret="s3cret",
        audience="couchbase-cluster",
        mode=mode,
    )


def _access(sub: str, token: str) -> SimpleNamespace:
    return SimpleNamespace(
        token=token, claims={"sub": sub}, expires_at=None, client_id="c", scopes=[]
    )


# --- reading the username from a token ---------------------------------------


class TestClusterUsername:
    def test_prefers_preferred_username(self) -> None:
        token = _jwt(sub="1234-uuid", preferred_username="alice")
        assert cluster_username(token) == "alice"

    def test_falls_back_to_sub(self) -> None:
        assert cluster_username(_jwt(sub="1234-uuid")) == "1234-uuid"

    @pytest.mark.parametrize(
        "token",
        [None, "", "not-a-jwt", "a.%%%.c", _jwt(), f"x.{'W10'}.y"],
        ids=["none", "empty", "no-dots", "bad-base64", "no-claims", "not-an-object"],
    )
    def test_unreadable_tokens_give_none(self, token: str | None) -> None:
        assert cluster_username(token) is None


# --- reading the held token never fetches one --------------------------------


class TestReadOnlyAccessors:
    def test_current_token_is_none_until_one_is_fetched(self) -> None:
        client = _FakeClient([_jwt(preferred_username="svc")])
        source = ClusterTokenSource(
            _config(CLUSTER_JWT_MODE_CLIENT_CREDENTIALS), http_client=client
        )
        assert source.current_token() is None
        assert client.requests == 0
        token = source.token()
        assert source.current_token() == token
        assert client.requests == 1

    def test_cached_token_for_is_per_jwt1_and_never_exchanges(self) -> None:
        client = _FakeClient([_jwt(preferred_username="alice")])
        source = TokenExchangeSource(
            _config(CLUSTER_JWT_MODE_TOKEN_EXCHANGE), http_client=client
        )
        assert source.cached_token_for("jwt1-alice", "alice-sub") is None
        jwt2 = source.token_for("jwt1-alice", "alice-sub")
        assert source.cached_token_for("jwt1-alice", "alice-sub") == jwt2
        # Same user, different JWT1: not this token's exchange.
        assert source.cached_token_for("jwt1-other", "alice-sub") is None
        assert client.requests == 1


# --- the providers ------------------------------------------------------------


class TestClientCredentialsProvider:
    def test_reports_the_service_account(self) -> None:
        source = ClusterTokenSource(
            _config(CLUSTER_JWT_MODE_CLIENT_CREDENTIALS),
            http_client=_FakeClient(
                [_jwt(sub="uuid", preferred_username="service-account-mcp-server")]
            ),
        )
        provider = JwtOperationalClusterProvider({}, source)
        assert provider.audit_cluster_userid() is None
        source.token()
        assert provider.audit_cluster_userid() == "service-account-mcp-server"


class TestTokenExchangeProvider:
    def _provider(self) -> TokenExchangeOperationalClusterProvider:
        exchanger = TokenExchangeSource(
            _config(CLUSTER_JWT_MODE_TOKEN_EXCHANGE),
            http_client=_FakeClient(
                [
                    _jwt(sub="alice-sub", preferred_username="alice"),
                    _jwt(sub="bob-sub", preferred_username="bob"),
                ]
            ),
        )
        provider = TokenExchangeOperationalClusterProvider({}, exchanger)
        with patch(ACCESS, return_value=_access("alice-sub", "jwt1-alice")):
            provider._jwt2(_access("alice-sub", "jwt1-alice"), "alice-sub")
        with patch(ACCESS, return_value=_access("bob-sub", "jwt1-bob")):
            provider._jwt2(_access("bob-sub", "jwt1-bob"), "bob-sub")
        return provider

    def test_each_caller_is_reported_as_themselves(self) -> None:
        provider = self._provider()
        with patch(ACCESS, return_value=_access("alice-sub", "jwt1-alice")):
            assert provider.audit_cluster_userid() == "alice"
        with patch(ACCESS, return_value=_access("bob-sub", "jwt1-bob")):
            assert provider.audit_cluster_userid() == "bob"

    def test_a_caller_with_no_exchanged_token_is_none(self) -> None:
        provider = self._provider()
        with patch(ACCESS, return_value=_access("carol-sub", "jwt1-carol")):
            assert provider.audit_cluster_userid() is None

    def test_no_caller_is_none(self) -> None:
        provider = self._provider()
        with patch(ACCESS, return_value=None):
            assert provider.audit_cluster_userid() is None


# --- the middleware, end to end ---------------------------------------------


def _audit(tmp_path: Path) -> AuditLogger:
    config = resolve_audit_config(
        enabled=True,
        file=str(tmp_path / "audit.log"),
        sinks="file",
        rotation_max_size_mb=8.0,
        rotation_interval="0",
        max_backups=2,
        tool_args=False,
        disabled_events=None,
    )
    sink = AuditSink(
        config.file,
        max_bytes=config.max_bytes,
        max_backups=config.max_backups,
        interval_seconds=config.rotation_interval_seconds,
    )
    sink.start()
    return AuditLogger(config, sink)


def _tool_call_records(audit: AuditLogger) -> list[dict]:
    path = audit._sink.path
    audit.close()
    records = [json.loads(line) for line in path.read_text().splitlines() if line]
    return [r for r in records if "tool_name" in r]


async def _call(tmp_path: Path, provider: object, *, fail: bool = False) -> dict:
    """Run one tool call through a server whose lifespan holds ``provider``."""
    audit = _audit(tmp_path)

    @asynccontextmanager
    async def lifespan(_server):  # type: ignore[no-untyped-def]
        yield SimpleNamespace(cluster_provider=provider)

    mcp = FastMCP("audit-cb-userid", lifespan=lifespan)
    mcp.add_middleware(
        AuditMiddleware(
            transport="stdio",
            cb_userid="static-user",
            audit_logger=audit,
            service_package="operational",
        )
    )

    @mcp.tool
    def get_document_by_id(ctx: Context, bucket_name: str) -> str:
        """a read that obtains the cluster token as it runs"""
        if hasattr(provider, "connected_as"):
            provider.connected_as = "alice"  # type: ignore[attr-defined]
        if fail:
            raise RuntimeError("boom")
        return "doc"

    async with Client(mcp) as client:
        await client.call_tool(
            "get_document_by_id", {"bucket_name": "b"}, raise_on_error=False
        )
    (record,) = _tool_call_records(audit)
    return record


class _ReportingProvider:
    """Knows its cluster identity only once the tool has run."""

    def __init__(self) -> None:
        self.connected_as: str | None = None

    def audit_cluster_userid(self) -> str | None:
        return self.connected_as


class TestMiddleware:
    @pytest.mark.asyncio
    async def test_the_provider_is_asked_after_the_call(self, tmp_path) -> None:
        record = await _call(tmp_path, _ReportingProvider())
        assert record["cb_userid"] == "alice"

    @pytest.mark.asyncio
    async def test_a_failed_call_still_carries_the_identity(self, tmp_path) -> None:
        record = await _call(tmp_path, _ReportingProvider(), fail=True)
        assert record["outcome"] == "error"
        assert record["cb_userid"] == "alice"

    @pytest.mark.asyncio
    async def test_no_token_records_no_identity_not_the_static_one(
        self, tmp_path
    ) -> None:
        provider = MagicMock(spec=["audit_cluster_userid"])
        provider.audit_cluster_userid.return_value = None
        record = await _call(tmp_path, provider)
        assert "cb_userid" not in record or record["cb_userid"] is None

    @pytest.mark.asyncio
    async def test_a_provider_without_the_capability_keeps_the_static_value(
        self, tmp_path
    ) -> None:
        record = await _call(tmp_path, object())
        assert record["cb_userid"] == "static-user"

    @pytest.mark.asyncio
    async def test_a_failing_provider_falls_back_and_the_call_succeeds(
        self, tmp_path
    ) -> None:
        provider = MagicMock(spec=["audit_cluster_userid"])
        provider.audit_cluster_userid.side_effect = RuntimeError("broken")
        record = await _call(tmp_path, provider)
        assert record["outcome"] == "success"
        assert record["cb_userid"] == "static-user"
