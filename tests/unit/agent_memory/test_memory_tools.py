"""Unit tests for search_memory / add_memory and the session bookkeeping behind them.

No Agent Memory server is needed: the provider is given a fake client, and
the caller's OAuth token is patched in. The fakes raise the SDK's real
``NotFoundError``/``ConflictError`` so the code under test sees exactly what
it would see from the SDK.
"""

import inspect
import re
from types import SimpleNamespace

import pytest

agentmemory = pytest.importorskip("agentmemory")  # SDK needs Python >= 3.12
from agentmemory import (  # noqa: E402
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    ConnectionError,
    FilterOptions,
    NotFoundError,
    ServerError,
    TimeoutError,
)

from cb_mcp.cluster_auth import ClusterTokenError  # noqa: E402
from cb_mcp.tools.agent_memory import TOOL_SET  # noqa: E402
from cb_mcp.tools.agent_memory.memory import add_memory, search_memory  # noqa: E402
from cb_mcp.utils.agent_memory.errors import (  # noqa: E402
    AgentMemoryNotConfiguredError,
    AgentMemoryUserNotFoundError,
    MissingCallerIdentityError,
    agent_memory_error_message,
)
from providers.agent_memory import AgentMemoryProvider  # noqa: E402

# --- fakes -------------------------------------------------------------------


class FakeSession:
    def __init__(self, user_id, session_id):
        self.user_id = user_id
        self.session_id = session_id
        self.added = []
        self.searches = []
        self.fail_with = None  # an SDK exception to raise on every call
        self.fail_next = []  # SDK exceptions to raise once each, in order

    def _maybe_fail(self):
        if self.fail_next:
            raise self.fail_next.pop(0)
        if self.fail_with is not None:
            raise self.fail_with

    def add_memory(self, facts=None, **_):
        self._maybe_fail()
        self.added.append(facts)
        return SimpleNamespace(
            accepted_count=len(facts),
            rejected_count=0,
            block_ids=[f"b{i}" for i in range(len(facts))],
        )

    def search_memory(self, query=None, filters=None):
        self._maybe_fail()
        self.searches.append((query, filters))
        blocks = [
            SimpleNamespace(
                block_id=f"b{i}",
                fact=f"fact {i}",
                message=None,
                summary=None,
                created_at=None,
                ingested_at="2026-12-17T00:00:00Z",
                rel_score=0.9 - i / 100,
            )
            for i in range(30)
        ]
        return SimpleNamespace(memory_blocks=blocks, count=len(blocks))


class FakeUser:
    def __init__(self, user_id):
        self.user_id = user_id
        self.sessions = {}
        self.refuse_writes = False  # a read-only Agent Memory credential

    def get_session(self, session_id):
        if session_id not in self.sessions:
            raise NotFoundError("session not found")
        return self.sessions[session_id]

    def list_sessions(self, **_):
        return SimpleNamespace(
            sessions=[SimpleNamespace(session_id=sid) for sid in self.sessions]
        )

    def create_session(self, session_id, **_):
        if self.refuse_writes:
            raise AuthorizationError("ams_r cannot create sessions")
        if session_id in self.sessions:
            raise ConflictError("exists")
        self.sessions[session_id] = FakeSession(self.user_id, session_id)
        return self.sessions[session_id]


class FakeClient:
    def __init__(self):
        self.users = {}
        self.get_user_calls = 0
        self.created_users = []

    def get_user(self, user_id):
        self.get_user_calls += 1
        if user_id not in self.users:
            raise NotFoundError("user not found")
        return self.users[user_id]

    def create_user(self, user_id, name, metadata=None):
        self.created_users.append((user_id, name))
        self.users[user_id] = FakeUser(user_id)
        return self.users[user_id]

    def add_user(self, user_id, with_default_session=True):
        user = FakeUser(user_id)
        if with_default_session:
            user.sessions["0"] = FakeSession(user_id, "0")
        self.users[user_id] = user
        return user

    def close(self):
        pass


# --- fixtures ----------------------------------------------------------------


def make_provider(client, **settings):
    provider = AgentMemoryProvider(
        settings={
            "agent_memory_url": "http://am.example",
            "agent_memory_api_key": "service-api-key",
            "agent_memory_user_claim": "sub",
            "agent_memory_jit_user_creation": False,
            **settings,
        }
    )
    provider._client_instance = client  # skip the real HTTP client
    return provider


@pytest.fixture
def wire(monkeypatch):
    """Point the tools at a provider and give the request an OAuth token."""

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


CTX = object()  # the tools only pass ctx through to the patched helpers


# --- the PRD's central decisions ----------------------------------------------


def test_tools_take_no_user_or_session_argument():
    """AM-F3/AM-F4: there is no parameter a model could put another id in."""
    for tool in (search_memory, add_memory):
        params = set(inspect.signature(tool).parameters)
        assert not params & {"user_id", "user", "session_id", "session"}, tool


def test_add_memory_writes_to_session_0_of_the_token_user(wire):
    client = FakeClient()
    alice = client.add_user("alice")
    wire(make_provider(client), {"sub": "alice"})

    result = add_memory(CTX, ["Prefers tabs over spaces"])

    assert alice.sessions["0"].added == [["Prefers tabs over spaces"]]
    assert result == {
        "success": True,
        "accepted_count": 1,
        "rejected_count": 0,
        "block_ids": ["b0"],
    }


def test_search_memory_covers_all_sessions_without_the_caller_asking(wire):
    """AM-F5: the SDK defaults to one session; the tool sets session_ids='all'."""
    client = FakeClient()
    alice = client.add_user("alice")
    wire(make_provider(client), {"sub": "alice"})

    search_memory(CTX, "editor preferences", limit=5)

    (query, filters) = alice.sessions["0"].searches[0]
    assert query == "editor preferences"
    assert isinstance(filters, FilterOptions)
    assert filters.session_ids == "all"
    assert filters.relevant_k == 5


def test_search_memory_results_are_trimmed_and_bounded(wire):
    client = FakeClient()
    client.add_user("alice")
    wire(make_provider(client), {"sub": "alice"})

    results = search_memory(CTX, "anything", limit=1000)  # clamped to 50

    assert len(results) <= 50
    assert set(results[0]) == {"block_id", "text", "created_at", "score"}
    assert results[0]["text"] == "fact 0"


def test_user_comes_from_the_configured_claim(wire):
    client = FakeClient()
    bob = client.add_user("bob@example.com")
    wire(
        make_provider(client, agent_memory_user_claim="email"),
        {"sub": "uuid-1", "email": "bob@example.com"},
    )

    add_memory(CTX, ["likes dark mode"])

    assert bob.sessions["0"].added == [["likes dark mode"]]


# --- identity failures ----------------------------------------------------------


def test_no_token_fails_closed(wire):
    wire(make_provider(FakeClient()), None)
    with pytest.raises(MissingCallerIdentityError):
        search_memory(CTX, "x")


def test_token_without_the_claim_fails_closed(wire):
    wire(make_provider(FakeClient()), {"preferred_username": "alice"})
    result = add_memory(CTX, ["x"])  # a write tool reports failure as data
    assert result["success"] is False
    assert "'sub'" in result["error"]


# --- user and session existence (AM-F7) ---------------------------------------


def test_missing_user_with_jit_off_errors_and_creates_nothing(wire):
    client = FakeClient()
    wire(make_provider(client), {"sub": "carol"})

    result = add_memory(CTX, ["x"])

    assert result["success"] is False
    assert "carol" in result["error"]

    assert client.created_users == []
    assert "carol" not in client.users


def test_search_for_a_missing_user_with_jit_off_raises_our_error(wire):
    """Read tool: our own error is raised as is, type and message intact."""
    wire(make_provider(FakeClient()), {"sub": "carol"})
    with pytest.raises(AgentMemoryUserNotFoundError, match="carol"):
        search_memory(CTX, "x")


def test_search_never_creates_a_user_read_write_jit_on_returns_nothing(wire, audit):
    """JIT on, read-write: nothing is wrong, the user just has no memories yet.

    Their first add_memory creates them; the search creates nothing.
    """
    client = FakeClient()
    wire(
        make_provider(
            client, agent_memory_jit_user_creation=True, read_only_mode=False
        ),
        {"sub": "carol"},
    )

    assert search_memory(CTX, "x") == []
    assert client.created_users == []
    assert "carol" not in client.users
    assert audit.events == []


def test_search_read_only_jit_on_missing_user_errors_and_creates_nothing(wire):
    """JIT on, read-only: there is no add_memory, so the user can never be
    created here. Say so, rather than return an empty result forever."""
    client = FakeClient()
    wire(
        make_provider(client, agent_memory_jit_user_creation=True, read_only_mode=True),
        {"sub": "carol"},
    )

    with pytest.raises(AgentMemoryUserNotFoundError, match="read-only mode") as e:
        search_memory(CTX, "x")
    assert "carol" in str(e.value)
    assert client.created_users == []


def test_search_jit_off_missing_user_errors_in_either_mode(wire):
    for read_only in (True, False):
        client = FakeClient()
        wire(make_provider(client, read_only_mode=read_only), {"sub": "carol"})
        with pytest.raises(AgentMemoryUserNotFoundError, match="creation is off"):
            search_memory(CTX, "x")
        assert client.created_users == []


def test_add_memory_still_creates_the_user_after_a_search_found_nothing(wire):
    """The read-write JIT flow end to end: search finds nothing, the first
    add creates the user and session 0, and the next search finds it."""
    client = FakeClient()
    wire(
        make_provider(
            client, agent_memory_jit_user_creation=True, read_only_mode=False
        ),
        {"sub": "carol"},
    )

    assert search_memory(CTX, "x") == []
    assert add_memory(CTX, ["likes teal"])["success"] is True
    assert client.created_users == [("carol", "carol")]
    assert search_memory(CTX, "x")


def test_missing_user_with_jit_on_creates_user_and_session_0(wire):
    client = FakeClient()
    wire(
        make_provider(client, agent_memory_jit_user_creation=True),
        {"sub": "carol", "name": "Carol C"},
    )

    add_memory(CTX, ["x"])

    assert client.created_users == [("carol", "Carol C")]
    assert client.users["carol"].sessions["0"].added == [["x"]]


class FakeAudit:
    """Stands in for the audit logger: records what would be emitted."""

    active = True

    def __init__(self):
        self.events = []

    def emit_event(self, event, **fields):
        self.events.append((event, fields))


@pytest.fixture
def audit(monkeypatch):
    fake = FakeAudit()
    monkeypatch.setattr(
        "cb_mcp.utils.agent_memory.sessions.get_audit_logger", lambda: fake
    )
    return fake


def test_jit_creation_is_audited_as_user_provisioned(wire, audit):
    """AM-O3: a just-in-time creation is its own audit event."""
    from cb_mcp.audit import AuditEvent  # noqa: PLC0415

    client = FakeClient()
    wire(make_provider(client, agent_memory_jit_user_creation=True), {"sub": "carol"})

    add_memory(CTX, ["x"])

    [(event, fields)] = audit.events
    assert event is AuditEvent.USER_PROVISIONED
    assert fields["outcome"] == "success"
    assert fields["backend_user_id"] == "carol"
    assert fields["service_package"] == "agent_memory"


def test_no_user_provisioned_event_when_nothing_was_created(wire, audit):
    """Existing user, JIT off refusal, or a lost creation race: no event."""
    client = FakeClient()
    client.add_user("alice")
    wire(make_provider(client, agent_memory_jit_user_creation=True), {"sub": "alice"})
    add_memory(CTX, ["x"])

    wire(make_provider(FakeClient()), {"sub": "carol"})  # JIT off
    add_memory(CTX, ["x"])

    assert audit.events == []


def test_an_audit_failure_never_breaks_the_call(wire, monkeypatch):
    def broken():
        raise RuntimeError("audit sink down")

    monkeypatch.setattr("cb_mcp.utils.agent_memory.sessions.get_audit_logger", broken)
    client = FakeClient()
    wire(make_provider(client, agent_memory_jit_user_creation=True), {"sub": "carol"})

    assert add_memory(CTX, ["x"])["success"] is True


def test_existing_user_without_session_0_gets_one_even_with_jit_off(wire):
    """JIT governs creating users; session 0 is this server's own bookkeeping."""
    client = FakeClient()
    dave = client.add_user("dave", with_default_session=False)
    wire(make_provider(client), {"sub": "dave"})

    add_memory(CTX, ["x"])

    assert dave.sessions["0"].added == [["x"]]


# --- search creates nothing ------------------------------------------------------


def test_search_goes_through_another_session_when_the_user_has_no_session_0(wire):
    """Memories stored by another client under another session are still found,
    and no session "0" is created to find them."""
    client = FakeClient()
    erin = client.add_user("erin", with_default_session=False)
    erin.sessions["chat-7"] = FakeSession("erin", "chat-7")
    wire(make_provider(client), {"sub": "erin"})

    results = search_memory(CTX, "anything")

    assert results
    (_, filters) = erin.sessions["chat-7"].searches[0]
    assert filters.session_ids == "all"
    assert set(erin.sessions) == {"chat-7"}


def test_search_works_with_a_backend_that_refuses_writes(wire):
    """A read-only Agent Memory credential: the search must not need a write."""
    client = FakeClient()
    erin = client.add_user("erin", with_default_session=False)
    erin.sessions["chat-7"] = FakeSession("erin", "chat-7")
    erin.refuse_writes = True
    wire(make_provider(client), {"sub": "erin"})

    assert search_memory(CTX, "anything")


def test_search_prefers_session_0_when_the_user_has_it(wire):
    client = FakeClient()
    alice = client.add_user("alice")
    alice.sessions["chat-7"] = FakeSession("alice", "chat-7")
    wire(make_provider(client), {"sub": "alice"})

    search_memory(CTX, "anything")

    assert len(alice.sessions["0"].searches) == 1
    assert alice.sessions["chat-7"].searches == []


def test_search_for_a_user_with_no_sessions_returns_nothing_and_creates_nothing(wire):
    client = FakeClient()
    dave = client.add_user("dave", with_default_session=False)
    wire(make_provider(client), {"sub": "dave"})

    assert search_memory(CTX, "anything") == []
    assert dave.sessions == {}


def test_search_lists_sessions_when_the_user_record_leaves_them_out(wire):
    client = FakeClient()
    erin = client.add_user("erin", with_default_session=False)
    erin.sessions["chat-7"] = FakeSession("erin", "chat-7")
    record = SimpleNamespace(
        user_id="erin",
        sessions=None,
        get_session=erin.get_session,
        list_sessions=erin.list_sessions,
    )
    client.users["erin"] = record
    wire(make_provider(client), {"sub": "erin"})

    assert search_memory(CTX, "anything")
    assert len(erin.sessions["chat-7"].searches) == 1


def test_checks_run_on_every_call(wire):
    """No cache: each call checks the user and session 0 again."""
    client = FakeClient()
    client.add_user("alice")
    wire(make_provider(client), {"sub": "alice"})

    add_memory(CTX, ["one"])
    add_memory(CTX, ["two"])
    search_memory(CTX, "three")

    assert client.get_user_calls == 3


def test_session_deleted_between_calls_is_recreated_on_the_next_call(wire):
    """An admin deleted session 0: the next call's check creates it again."""
    client = FakeClient()
    alice = client.add_user("alice")
    wire(make_provider(client), {"sub": "alice"})
    add_memory(CTX, ["first"])

    del alice.sessions["0"]
    add_memory(CTX, ["second"])

    assert alice.sessions["0"].added == [["second"]]


# --- input validation ------------------------------------------------------------


@pytest.mark.parametrize(
    "facts, message",
    [
        ([], "at least one"),
        (["ok", "  "], r"facts\[1\] is empty"),
        (["x"] * 21, "At most 20"),
        (["x" * 4001], "limit is 4000"),
    ],
)
def test_add_memory_rejects_bad_input_before_touching_the_backend(wire, facts, message):
    client = FakeClient()
    wire(make_provider(client), {"sub": "alice"})
    result = add_memory(CTX, facts)
    assert result["success"] is False
    assert re.search(message, result["error"])
    assert client.get_user_calls == 0


def test_search_memory_rejects_an_empty_query(wire):
    wire(make_provider(FakeClient()), {"sub": "alice"})
    with pytest.raises(ValueError, match="query"):
        search_memory(CTX, "   ")


# --- backend errors ----------------------------------------------------------------


def _alice_with_failing_session(wire, error):
    client = FakeClient()
    alice = client.add_user("alice")
    alice.sessions["0"].fail_with = error
    wire(make_provider(client), {"sub": "alice"})


def test_search_backend_error_is_shortened_and_chained(wire):
    """Read tool: raises, with the short message; the original stays on __cause__."""
    original = ServerError("embedding index offline")
    _alice_with_failing_session(wire, original)

    with pytest.raises(RuntimeError) as raised:
        search_memory(CTX, "anything")

    assert str(raised.value) == "ServerError: embedding index offline"
    assert raised.value.__cause__ is original


def test_add_backend_error_comes_back_as_an_envelope(wire):
    """Write tool: reports the failure as data, like the KV write tools."""
    _alice_with_failing_session(wire, ServerError("disk full"))

    result = add_memory(CTX, ["x"])

    assert result == {"success": False, "error": "ServerError: disk full"}


@pytest.mark.parametrize(
    "error",
    [
        AuthenticationError("Token expired"),
        AuthorizationError("Required role: ams_rw or higher"),
    ],
)
def test_rejected_service_credential_says_whose_credential(wire, error):
    """A 401/403 is about this server's credential, not the caller's login."""
    _alice_with_failing_session(wire, error)

    message = add_memory(CTX, ["x"])["error"]

    assert message.startswith(f"{type(error).__name__}: {error.message}")
    assert "CB_AGENT_MEMORY_API_KEY" in message


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("Failed to connect: [Errno 8] am-internal.corp.example"),
        TimeoutError("Connection timed out: am-internal.corp.example:8080"),
    ],
)
def test_unreachable_service_does_not_leak_the_host(wire, error):
    _alice_with_failing_session(wire, error)

    with pytest.raises(RuntimeError) as raised:
        search_memory(CTX, "anything")

    assert "am-internal" not in str(raised.value)
    assert "could not reach the Agent Memory service" in str(raised.value)


def test_our_own_errors_keep_their_message_and_type():
    """Messages we wrote for the client pass through the formatter unchanged."""
    error = MissingCallerIdentityError("no token")
    assert agent_memory_error_message(error) == "no token"
    assert agent_memory_error_message(ValueError("bad")) == "bad"


# --- hop 2: the server's own credential (AM-F8, AM-F9) -----------------------

#: A complete self-managed client-credentials configuration.
CC = {
    "agent_memory_token_url": "https://idp.example/token",
    "agent_memory_client_id": "mcp-server",
    "agent_memory_client_secret": "cc-secret",
    "agent_memory_audience": "agentmemory",
}


class FakeTokenSource:
    def __init__(self, config):
        self.config = config
        self.invalidations = 0
        self.closed = False

    def token(self):
        return "jwt"

    def invalidate(self):
        self.invalidations += 1

    def close(self):
        self.closed = True


def _capture_client(monkeypatch):
    """Replace the SDK client constructor; return what it was called with."""
    calls = {}

    def fake_client(base_url, token):
        calls.update(base_url=base_url, token=token)
        return FakeClient()

    monkeypatch.setattr(agentmemory, "AgentMemoryClient", fake_client)
    return calls


def test_managed_presents_the_api_key(monkeypatch):
    calls = _capture_client(monkeypatch)
    provider = AgentMemoryProvider(
        settings={"agent_memory_url": "https://am.cloud", "agent_memory_api_key": "k"}
    )
    provider._client()
    assert calls == {"base_url": "https://am.cloud", "token": "k"}
    assert provider.renew_backend_token() is False  # a key cannot be renewed


def test_self_managed_presents_a_renewing_client_credentials_token(monkeypatch):
    """The SDK is given the source's token method, so renewals reach it."""
    calls = _capture_client(monkeypatch)
    monkeypatch.setattr("providers.agent_memory.ClusterTokenSource", FakeTokenSource)
    provider = AgentMemoryProvider(settings={"agent_memory_url": "http://am", **CC})

    provider._client()

    source = provider._token_source
    assert calls["token"] == source.token  # the method, not a fixed string
    assert source.config.token_url == "https://idp.example/token"  # noqa: S105 - a URL
    assert source.config.client_id == "mcp-server"
    assert source.config.audience == "agentmemory"
    assert "cc-secret" not in repr(source.config)  # AM-S4
    provider.close()
    assert source.closed


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({"agent_memory_api_key": "am-key-7f3"}, "api-key"),  # never the key
        (CC, "mcp-server"),  # the client id
        ({}, None),  # nothing configured
    ],
)
def test_audit_records_the_hop_2_identity_not_the_secret(settings, expected):
    """Fills the audit ``cb_userid`` like the operational server's cluster user."""
    provider = AgentMemoryProvider(
        settings={"agent_memory_url": "http://am", **settings}
    )
    assert provider.audit_cluster_userid() == expected


def test_a_401_renews_the_token_and_retries_once(wire):
    client = FakeClient()
    alice = client.add_user("alice")
    alice.sessions["0"].fail_next = [AuthenticationError("Token expired")]
    provider = make_provider(client)
    provider._token_source = FakeTokenSource(config=None)
    wire(provider, {"sub": "alice"})

    result = add_memory(CTX, ["x"])

    assert result["success"] is True
    assert provider._token_source.invalidations == 1
    assert alice.sessions["0"].added == [["x"]]


def test_a_second_401_is_not_retried_again(wire):
    client = FakeClient()
    client.add_user("alice").sessions["0"].fail_with = AuthenticationError("bad")
    provider = make_provider(client)
    provider._token_source = FakeTokenSource(config=None)
    wire(provider, {"sub": "alice"})

    with pytest.raises(RuntimeError, match="AuthenticationError"):
        search_memory(CTX, "x")
    assert provider._token_source.invalidations == 1


def test_a_403_is_not_retried(wire):
    """A valid token whose role is too low: a new token would fail the same way."""
    client = FakeClient()
    client.add_user("alice").sessions["0"].fail_next = [AuthorizationError("ams_rw")]
    provider = make_provider(client)
    provider._token_source = FakeTokenSource(config=None)
    wire(provider, {"sub": "alice"})

    assert add_memory(CTX, ["x"])["success"] is False
    assert provider._token_source.invalidations == 0


def test_a_401_with_an_api_key_is_not_retried(wire):
    client = FakeClient()
    alice = client.add_user("alice")
    alice.sessions["0"].fail_next = [AuthenticationError("revoked")]
    wire(make_provider(client), {"sub": "alice"})

    assert add_memory(CTX, ["x"])["success"] is False
    assert alice.sessions["0"].added == []


def test_identity_provider_failure_hides_its_url(wire):
    """The token source's message names the IdP URL; callers get a fixed one."""
    error = ClusterTokenError(
        "Could not reach the authorization server at https://idp.internal/token"
    )
    _alice_with_failing_session(wire, error)

    message = add_memory(CTX, ["x"])["error"]

    assert "idp.internal" not in message
    assert message.startswith("AgentMemoryTokenError:")


# --- provider configuration --------------------------------------------------------


def test_provider_refuses_to_connect_without_a_credential(monkeypatch):
    """Fail closed: never fall back to the SDK's AGENTMEMORY_JWT_TOKEN env var."""
    monkeypatch.setenv("AGENTMEMORY_JWT_TOKEN", "stray-credential")
    provider = AgentMemoryProvider(
        settings={"agent_memory_url": "http://am.example", "agent_memory_api_key": None}
    )
    with pytest.raises(AgentMemoryNotConfiguredError) as raised:
        provider._client()
    # Names both ways to fix it: managed and self-managed.
    assert "CB_AGENT_MEMORY_API_KEY" in str(raised.value)
    assert "CB_AGENT_MEMORY_CLIENT_ID" in str(raised.value)


def test_provider_refuses_to_connect_without_a_url():
    provider = AgentMemoryProvider(settings={"agent_memory_api_key": "k"})
    with pytest.raises(AgentMemoryNotConfiguredError, match="CB_AGENT_MEMORY_URL"):
        provider._client()


def test_configuration_never_reports_the_api_key():
    provider = AgentMemoryProvider(
        settings={"agent_memory_url": "http://am", "agent_memory_api_key": "am-key-7f3"}
    )
    config = provider.get_configuration(None)
    assert "am-key-7f3" not in str(config)
    assert config["agent_memory_api_key_configured"] is True
    assert config["agent_memory_auth_mode"] == "api_key"


def test_configuration_never_reports_the_client_secret():
    provider = AgentMemoryProvider(settings={"agent_memory_url": "http://am", **CC})
    config = provider.get_configuration(None)
    assert "cc-secret" not in str(config)
    assert config["agent_memory_client_secret_configured"] is True
    assert config["agent_memory_auth_mode"] == "client_credentials"


def test_tool_set_classifies_add_as_write_and_search_as_read():
    """add_memory needs the write scope (AM-S3) and hides under read-only mode."""
    assert TOOL_SET.write_tool_names == frozenset({"add_memory"})
    assert "search_memory" in TOOL_SET.read_only_tool_names
