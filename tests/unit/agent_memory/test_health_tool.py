"""Unit tests for get_agent_memory_server_health and the checks behind it.

No Agent Memory server is needed: a fake client answers ``get_user`` and
``health_ping`` with the SDK's own response models and exceptions, so the code
under test sees exactly what it would see from the SDK.
"""

from types import SimpleNamespace

import pytest

agentmemory = pytest.importorskip("agentmemory")  # SDK needs Python >= 3.12
from agentmemory import (  # noqa: E402
    AuthenticationError,
    AuthorizationError,
    ConnectionError,
    NotFoundError,
)
from agentmemory.models import (  # noqa: E402
    AsyncBatchProcessorHealthResponse,
    HealthPingResponse,
    HealthResponse,
    ModelsHealth,
    ServiceHealth,
)

from cb_mcp.audit.classification import classification_for  # noqa: E402
from cb_mcp.cluster_auth import ClusterTokenError  # noqa: E402
from cb_mcp.tools.agent_memory import TOOL_ANNOTATIONS, TOOL_SET  # noqa: E402
from cb_mcp.tools.agent_memory.health import (  # noqa: E402
    get_agent_memory_server_health,
)
from cb_mcp.utils.agent_memory.errors import (  # noqa: E402
    AgentMemoryNotConfiguredError,
)
from cb_mcp.utils.agent_memory.health import NOT_CHECKED, check_health  # noqa: E402
from providers.agent_memory import AgentMemoryProvider  # noqa: E402

# --- fakes -------------------------------------------------------------------


def healthy_parts():
    """What each health_ping entity returns from a healthy Agent Memory."""
    return {
        "server": HealthResponse(status="healthy", version="1.1.0"),
        "couchbase": {"status": "healthy"},
        "models": ModelsHealth(
            status="healthy",
            embedding=ServiceHealth(status="healthy", model="titan-embed-v2"),
            llm=ServiceHealth(status="healthy", model="gpt-oss-120b"),
        ),
        "async_batch_processor": AsyncBatchProcessorHealthResponse(
            status="healthy",
            queue={"size": 0, "queued_ids": 0, "processing": 0, "max_size": 10000},
        ),
        "memory": {"status": "not_initialized"},
    }


class FakeClient:
    """Answers get_user and health_ping; records every call."""

    def __init__(self, users=("alice",)):
        self.users = {u: ["0"] for u in users}
        self.parts = healthy_parts()
        self.get_user_errors = []  # raised once each, in order
        self.calls = []

    def get_user(self, user_id):
        self.calls.append(("get_user", user_id))
        if self.get_user_errors:
            raise self.get_user_errors.pop(0)
        if user_id not in self.users:
            raise NotFoundError("User not found")
        return SimpleNamespace(user_id=user_id, sessions=self.users[user_id])

    def health_ping(self, entity):
        self.calls.append(("health_ping", entity))
        field = entity.replace("-", "_")
        value = self.parts.get(field)
        # Like the SDK: a failed check leaves its field empty.
        return HealthPingResponse(**({field: value} if value is not None else {}))

    def create_user(self, *a, **k):  # pragma: no cover - must never be called
        raise AssertionError("the health check must not create users")

    def close(self):
        pass


def run(client, **overrides):
    kwargs = {
        "user_id": "alice",
        "auth_mode": "client_credentials",
        "fetch_token": lambda: "token",
        "renew_token": lambda: True,
        "jit_user_creation": False,
        "read_only_mode": True,
        **overrides,
    }
    return check_health(client, **kwargs)


# --- healthy -------------------------------------------------------------------


def test_everything_healthy():
    report = run(FakeClient())

    assert report["status"] == "healthy"
    assert report["agent_memory"] == {
        "reachable": True,
        "status": "healthy",
        "version": "1.1.0",
    }
    assert report["backend_credential"] == {
        "mode": "client_credentials",
        "accepted": True,
    }
    assert report["components"]["couchbase"] == {"status": "healthy"}
    assert report["components"]["models"]["embedding"] == {
        "status": "healthy",
        "model": "titan-embed-v2",
    }
    assert report["components"]["async_batch_processor"] == {
        "status": "healthy",
        "queue_size": 0,
        "queue_max_size": 10000,
    }
    assert report["caller"] == {"user_id": "alice", "user_exists": True, "sessions": 1}
    assert report["hints"] == []


def test_an_optional_part_that_is_switched_off_is_not_a_fault():
    """not_initialized: the operator did not enable the memory monitor."""
    report = run(FakeClient())
    assert report["components"]["memory"] == {"status": "not_initialized"}
    assert report["status"] == "healthy"


# --- degraded --------------------------------------------------------------------


def test_models_rejecting_their_credentials_is_degraded_with_a_hint():
    client = FakeClient()
    client.parts["models"] = ModelsHealth(
        status="unhealthy",
        embedding=ServiceHealth(status="unauthorized", model="titan-embed-v2"),
        llm=ServiceHealth(status="healthy", model="gpt-oss-120b"),
    )

    report = run(client)

    assert report["status"] == "degraded"
    assert report["components"]["models"]["embedding"]["status"] == "unauthorized"
    (hint,) = report["hints"]
    assert "embedding model (titan-embed-v2) is unauthorized" in hint


def test_unhealthy_couchbase_is_degraded_with_a_hint():
    client = FakeClient()
    client.parts["couchbase"] = {"status": "unhealthy", "message": "no connection"}

    report = run(client)

    assert report["status"] == "degraded"
    assert report["components"]["couchbase"] == {
        "status": "unhealthy",
        "message": "no connection",
    }
    assert "Couchbase cluster as unhealthy" in report["hints"][0]


def test_a_part_the_sdk_could_not_check_is_not_checked_and_degraded():
    """health_ping swallows the error and leaves the field empty."""
    client = FakeClient()
    client.parts["async_batch_processor"] = None

    report = run(client)

    assert report["components"]["async_batch_processor"] == NOT_CHECKED
    assert report["status"] == "degraded"


# --- unhealthy: the credential ------------------------------------------------------


def test_identity_provider_refusing_the_token_stops_before_agent_memory():
    client = FakeClient()

    def no_token():
        raise ClusterTokenError("HTTP 401 from http://idp.internal/token")

    report = run(client, fetch_token=no_token)

    assert report["status"] == "unhealthy"
    assert report["backend_credential"]["accepted"] is False
    assert "identity provider" in report["backend_credential"]["error"]
    assert "idp.internal" not in str(report)  # never the IdP's URL
    assert set(report["components"].values()) == {NOT_CHECKED}
    assert client.calls == []


def test_agent_memory_rejecting_the_credential_is_unhealthy():
    client = FakeClient()
    client.get_user_errors = [AuthenticationError("Invalid token")] * 2
    for part in ("couchbase", "models", "async_batch_processor", "memory"):
        client.parts[part] = None  # every authenticated check fails too

    report = run(client)

    assert report["status"] == "unhealthy"
    assert report["backend_credential"]["accepted"] is False
    assert "service credential" in report["backend_credential"]["error"]
    assert report["agent_memory"]["reachable"] is True  # /health needs no login
    assert report["caller"]["user_exists"] == NOT_CHECKED


def test_a_401_is_retried_once_with_a_new_token():
    client = FakeClient()
    client.get_user_errors = [AuthenticationError("Token expired")]
    renewed = []

    report = run(client, renew_token=lambda: renewed.append(True) or True)

    assert renewed == [True]
    assert report["backend_credential"]["accepted"] is True
    assert report["status"] == "healthy"


def test_a_401_with_an_api_key_is_not_retried():
    client = FakeClient()
    client.get_user_errors = [AuthenticationError("Invalid token")]

    report = run(
        client, auth_mode="api_key", fetch_token=None, renew_token=lambda: False
    )

    assert report["backend_credential"]["accepted"] is False
    assert [c for c in client.calls if c[0] == "get_user"] == [("get_user", "alice")]


def test_a_403_from_agent_memory_names_the_credential():
    client = FakeClient()
    client.get_user_errors = [AuthorizationError("Insufficient permissions")]

    report = run(client)

    assert report["status"] == "unhealthy"
    error = report["backend_credential"]["error"]
    assert "Insufficient permissions" in error
    assert "allowed IP" not in error


def test_capellas_html_403_is_reported_as_an_ip_block():
    """The gateway's page, not Agent Memory's JSON 403: a role is not the cause."""
    client = FakeClient()
    client.get_user_errors = [
        AuthorizationError(
            "<html>\r\n<head><title>403 Forbidden</title></head>\r\n</html>"
        )
    ]

    report = run(client, auth_mode="api_key", fetch_token=None)

    error = report["backend_credential"]["error"]
    assert "allowed IP list" in error
    assert "<html>" not in error


# --- unhealthy: unreachable ------------------------------------------------------------


def test_unreachable_agent_memory_stops_after_one_call():
    client = FakeClient()
    client.get_user_errors = [ConnectionError("Failed to connect: refused")]

    report = run(client)

    assert report["status"] == "unhealthy"
    assert report["agent_memory"]["reachable"] is False
    assert "could not reach" in report["agent_memory"]["error"]
    assert set(report["components"].values()) == {NOT_CHECKED}
    assert client.calls == [("get_user", "alice")]


# --- the caller ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "jit, read_only, expected",
    [
        (False, True, "creation is off"),
        (False, False, "creation is off"),
        (True, True, "read-only mode"),
        (True, False, "their first add_memory call creates them"),
    ],
)
def test_a_missing_caller_is_explained_by_the_same_rule_as_the_tools(
    jit, read_only, expected
):
    client = FakeClient(users=())

    report = run(
        client, user_id="carol", jit_user_creation=jit, read_only_mode=read_only
    )

    assert report["caller"]["user_exists"] is False
    assert expected in report["caller"]["note"]
    # The caller is not the service: a missing user leaves the status alone.
    assert report["status"] == "healthy"
    assert report["backend_credential"]["accepted"] is True


def test_no_user_id_skips_the_caller_check():
    client = FakeClient()

    report = run(client, user_id=None)

    assert report["backend_credential"]["accepted"] == NOT_CHECKED
    assert not [c for c in client.calls if c[0] == "get_user"]


# --- the tool ---------------------------------------------------------------------------


@pytest.fixture
def wire(monkeypatch):
    def _wire(provider, claims):
        monkeypatch.setattr(
            "cb_mcp.utils.agent_memory.context.get_cluster_provider",
            lambda ctx: provider,
        )
        token = None if claims is None else SimpleNamespace(claims=claims)
        monkeypatch.setattr(
            "cb_mcp.utils.agent_memory.identity.get_access_token", lambda: token
        )

    return _wire


def make_provider(client, **settings):
    provider = AgentMemoryProvider(
        settings={
            "agent_memory_url": "http://am.example",
            "agent_memory_api_key": "service-api-key",
            "agent_memory_user_claim": "sub",
            **settings,
        }
    )
    provider._client_instance = client
    return provider


def test_tool_checks_the_token_user(wire):
    client = FakeClient()
    wire(make_provider(client), {"sub": "alice"})

    report = get_agent_memory_server_health(None)

    assert report["status"] == "healthy"
    assert report["backend_credential"]["mode"] == "api_key"
    assert ("get_user", "alice") in client.calls


def test_tool_reports_a_missing_claim_but_still_checks_the_service(wire):
    client = FakeClient()
    wire(make_provider(client), {"preferred_username": "alice"})

    report = get_agent_memory_server_health(None)

    assert "'sub'" in report["caller"]["error"]
    assert report["agent_memory"]["reachable"] is True


def test_tool_raises_when_agent_memory_is_not_configured(wire):
    provider = AgentMemoryProvider(settings={"agent_memory_user_claim": "sub"})
    wire(provider, {"sub": "alice"})

    with pytest.raises(AgentMemoryNotConfiguredError):
        get_agent_memory_server_health(None)


def test_tool_is_a_read_tool_available_in_read_only_mode():
    assert get_agent_memory_server_health in TOOL_SET.read_only
    assert get_agent_memory_server_health not in TOOL_SET.write
    assert TOOL_ANNOTATIONS["get_agent_memory_server_health"].readOnlyHint is True


def test_tool_is_audited_as_a_cluster_read():
    table = classification_for("agent_memory")
    assert table["get_agent_memory_server_health"] == ("cluster", "read")
