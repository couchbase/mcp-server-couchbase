"""Check the health of the Agent Memory service this server talks to.

Behind ``get_agent_memory_server_health``. One report covers four things:

1. **This server's credential** (self-managed only): can it get its own access
   token from the identity provider? Checked first, because without a token
   every authenticated call below fails for that reason alone.
2. **The caller's user, which also tests the credential.** ``get_user`` is an
   ordinary SDK call, so it raises a typed error: a 401 or 403 says Agent
   Memory rejects this server's credential, a connection error or timeout says
   it cannot be reached, and a 404 says the credential works but the caller
   has no user. It is a lookup only: nothing is created, even with JIT on.
3. **Each part of Agent Memory**, through the SDK's ``health_ping``: the
   server itself, its Couchbase cluster, its models, the background
   (async batch) processor, and the memory monitor. ``health_ping`` catches
   every error and only logs it, so a part it could not check comes back
   empty, with no reason; step 2 is what supplies the reason.
4. **An overall status:** ``unhealthy`` when Agent Memory cannot be reached or
   rejects this server's credential, ``degraded`` when some part is unhealthy
   or could not be checked, otherwise ``healthy``. Whether the caller has a
   user is reported but does not affect it: that is about one caller, not
   about the service.

Capella's gateway refuses a client IP that is not on the Agent Memory
server's allow list with an HTML ``403 Forbidden`` page, before the request
reaches Agent Memory. The SDK raises the same ``AuthorizationError`` for that
as for a role that is too low, so the report tells the two apart by the HTML
body.

The SDK is imported inside the functions, as elsewhere in this package, so
this module imports where the SDK is not installed.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ...cluster_auth import ClusterTokenError
from ...servers.agent_memory.constants import AGENT_MEMORY_LOGGER_NAMESPACE
from .errors import agent_memory_error_message
from .sessions import user_not_found_message

if TYPE_CHECKING:
    from agentmemory import AgentMemoryClient

logger = logging.getLogger(f"{AGENT_MEMORY_LOGGER_NAMESPACE}.utils.health")

STATUS_HEALTHY = "healthy"
STATUS_DEGRADED = "degraded"
STATUS_UNHEALTHY = "unhealthy"

#: Shown for a part ``health_ping`` returned nothing for. The SDK logged why.
NOT_CHECKED = "not checked"

#: Statuses that are fine for an optional part. ``not_initialized`` means the
#: operator did not enable it (the memory monitor, for example), which is a
#: deployment choice, not a fault. Mirrors the SDK's own rule.
_OPTIONAL_OK = frozenset({"healthy", "not_initialized"})

#: The parts this report covers, as (``health_ping`` entity, result field).
#: ``async-batch-processor-stats`` is left out: it is counters, not health.
_COMPONENTS = (
    ("couchbase", "couchbase"),
    ("models", "models"),
    ("async-batch-processor", "async_batch_processor"),
    ("memory", "memory"),
)

_IP_BLOCKED = (
    "Agent Memory's gateway refused this server's IP address (an HTML 403 "
    "from the gateway, before the request reached Agent Memory). For managed "
    "Agent Memory, add this server's public IP address to the Agent Memory "
    "server's allowed IP list in Capella."
)


def check_health(
    client: AgentMemoryClient,
    *,
    user_id: str | None,
    auth_mode: str | None,
    fetch_token: Callable[[], str] | None,
    renew_token: Callable[[], bool],
    jit_user_creation: bool,
    read_only_mode: bool,
) -> dict[str, Any]:
    """Build the health report; see the module docstring.

    ``fetch_token`` is the self-managed token source's ``token`` method, or
    ``None`` for an API key. ``renew_token`` drops a cached token, as the
    other tools do on a 401. ``user_id`` is ``None`` when the caller's token
    has no usable user claim; the caller check is then skipped.
    """
    credential: dict[str, Any] = {"mode": auth_mode}
    report: dict[str, Any] = {
        "status": STATUS_HEALTHY,
        "agent_memory": {"reachable": None},
        "backend_credential": credential,
        "components": {},
        "caller": {},
        "hints": [],
    }

    if fetch_token is not None:
        try:
            fetch_token()
        except ClusterTokenError as e:
            logger.warning(f"Health: could not get this server's token: {e}")
            credential["accepted"] = False
            credential["error"] = agent_memory_error_message(e)
            report["agent_memory"]["reachable"] = NOT_CHECKED
            report["components"] = {name: NOT_CHECKED for _, name in _COMPONENTS}
            report["caller"] = {"user_id": user_id, "user_exists": NOT_CHECKED}
            report["status"] = STATUS_UNHEALTHY
            return report

    reachable = _check_caller_and_credential(
        client,
        report,
        user_id=user_id,
        renew_token=renew_token,
        jit_user_creation=jit_user_creation,
        read_only_mode=read_only_mode,
    )
    if reachable is False:
        report["agent_memory"]["reachable"] = False
        report["components"] = {name: NOT_CHECKED for _, name in _COMPONENTS}
        report["status"] = STATUS_UNHEALTHY
        return report

    _check_server(client, report)
    for entity, name in _COMPONENTS:
        report["components"][name] = _check_component(client, entity, name, report)

    report["status"] = _overall_status(report)
    return report


# --- the caller check, which also tests the credential ------------------------


def _check_caller_and_credential(
    client: AgentMemoryClient,
    report: dict[str, Any],
    *,
    user_id: str | None,
    renew_token: Callable[[], bool],
    jit_user_creation: bool,
    read_only_mode: bool,
) -> bool | None:
    """Look the caller up; record what that says about the credential.

    Returns ``False`` when Agent Memory could not be reached, ``True`` when it
    answered, and ``None`` when there was no user to look up.
    """
    from agentmemory import (  # noqa: PLC0415
        AgentMemoryError,
        AuthenticationError,
        AuthorizationError,
        ConnectionError,
        NotFoundError,
        TimeoutError,
    )

    credential = report["backend_credential"]
    caller = report["caller"]
    if user_id is None:
        credential["accepted"] = NOT_CHECKED
        return None
    caller["user_id"] = user_id

    try:
        user = _get_user(client, user_id, renew_token)
    except NotFoundError:
        credential["accepted"] = True
        caller["user_exists"] = False
        caller["note"] = _missing_user_note(
            user_id, jit_user_creation=jit_user_creation, read_only_mode=read_only_mode
        )
        return True
    except AuthenticationError as e:  # 401, and 403 (AuthorizationError)
        credential["accepted"] = False
        gateway_block = isinstance(e, AuthorizationError) and _is_gateway_block(e)
        credential["error"] = (
            _IP_BLOCKED if gateway_block else agent_memory_error_message(e)
        )
        caller["user_exists"] = NOT_CHECKED
        return True
    except (ConnectionError, TimeoutError) as e:
        logger.warning(f"Health: Agent Memory unreachable: {e}")
        credential["accepted"] = NOT_CHECKED
        report["agent_memory"]["error"] = agent_memory_error_message(e)
        caller["user_exists"] = NOT_CHECKED
        return False
    except AgentMemoryError as e:
        logger.warning(f"Health: user lookup failed: {e}")
        credential["accepted"] = NOT_CHECKED
        caller["user_exists"] = NOT_CHECKED
        caller["error"] = agent_memory_error_message(e)
        return True

    credential["accepted"] = True
    caller["user_exists"] = True
    caller["sessions"] = len(user.sessions or [])
    return True


def _get_user(client: AgentMemoryClient, user_id: str, renew_token: Callable[[], bool]):
    """``get_user``, retried once with a new token after a 401, like the tools."""
    from agentmemory import AuthenticationError, AuthorizationError  # noqa: PLC0415

    try:
        return client.get_user(user_id)
    except AuthenticationError as e:
        if isinstance(e, AuthorizationError) or not renew_token():
            raise
        logger.info("Health: Agent Memory rejected this server's token; retrying once")
        return client.get_user(user_id)


def _missing_user_note(
    user_id: str, *, jit_user_creation: bool, read_only_mode: bool
) -> str:
    """What happens for a caller with no user, by the same rule as the tools."""
    if jit_user_creation and not read_only_mode:
        return (
            "This user does not exist in Agent Memory yet. That is expected for "
            "a new user: their first add_memory call creates them, and until "
            "then search_memory returns no results."
        )
    return user_not_found_message(user_id, jit_user_creation=jit_user_creation)


def _is_gateway_block(error: Exception) -> bool:
    """True for Capella's HTML 403 page, as opposed to Agent Memory's JSON 403."""
    message = (getattr(error, "message", None) or str(error)).lstrip().lower()
    return message.startswith(("<html", "<!doctype html"))


# --- the parts -------------------------------------------------------------------


def _check_server(client: AgentMemoryClient, report: dict[str, Any]) -> None:
    """``/health``: is Agent Memory up, and which version."""
    server = client.health_ping("server").server
    agent_memory = report["agent_memory"]
    if server is None:
        # health_ping swallowed the error; /health needs no credential, so
        # this is a reachability problem (or Capella's gateway).
        agent_memory["reachable"] = NOT_CHECKED
        agent_memory["status"] = NOT_CHECKED
        return
    agent_memory["reachable"] = True
    agent_memory["status"] = _value(server.status)
    agent_memory["version"] = server.version


def _check_component(
    client: AgentMemoryClient, entity: str, name: str, report: dict[str, Any]
) -> Any:
    """One part's state, with a hint added to the report when it is unhealthy."""
    result = getattr(client.health_ping(entity), name)
    if result is None:
        return NOT_CHECKED

    if name == "models":
        return _models(result, report["hints"])

    data = result if isinstance(result, dict) else result.model_dump()
    status = data.get("status")
    entry: dict[str, Any] = {"status": status}
    if name == "async_batch_processor":
        queue = data.get("queue") or {}
        if queue:
            entry["queue_size"] = queue.get("size")
            entry["queue_max_size"] = queue.get("max_size")
    if status not in _OPTIONAL_OK:
        if data.get("message"):
            entry["message"] = data["message"]
        report["hints"].append(_COMPONENT_HINTS[name].format(status=status))
    return entry


_COMPONENT_HINTS = {
    "couchbase": (
        "Agent Memory reports its Couchbase cluster as {status}, so it cannot "
        "store or read memories. Check the cluster and Agent Memory's "
        "connection settings for it."
    ),
    "async_batch_processor": (
        "Agent Memory's background processor is {status}, so new memories "
        "may not be processed and will not show up in searches."
    ),
    "memory": "Agent Memory's memory monitor is {status}.",
}


def _models(models: Any, hints: list[str]) -> dict[str, Any]:
    """The embedding and LLM models, with a hint for each one that is down."""
    entry: dict[str, Any] = {"status": _value(models.status)}
    for kind, service in (("embedding", models.embedding), ("llm", models.llm)):
        entry[kind] = {"status": service.status, "model": service.model}
        if service.status != "healthy":
            label = "embedding model" if kind == "embedding" else "LLM"
            hints.append(
                f"Agent Memory's {label} ({service.model or 'unknown'}) is "
                f"{service.status}, so search_memory and add_memory fail. Check "
                "the model provider settings and credentials on the Agent Memory "
                "server."
            )
    if entry["status"] is None:
        healthy = all(entry[k]["status"] == "healthy" for k in ("embedding", "llm"))
        entry["status"] = "healthy" if healthy else "unhealthy"
    return entry


# --- overall ------------------------------------------------------------------------


def _overall_status(report: dict[str, Any]) -> str:
    agent_memory = report["agent_memory"]
    if report["backend_credential"].get("accepted") is False:
        return STATUS_UNHEALTHY
    if agent_memory.get("status") not in (STATUS_HEALTHY, None, NOT_CHECKED):
        return STATUS_UNHEALTHY
    if agent_memory.get("reachable") is not True:
        return STATUS_DEGRADED
    for component in report["components"].values():
        if component == NOT_CHECKED or component.get("status") not in _OPTIONAL_OK:
            return STATUS_DEGRADED
    return STATUS_HEALTHY


def _value(status: Any) -> Any:
    """An SDK enum's plain value, so the report is plain JSON."""
    return getattr(status, "value", status)
