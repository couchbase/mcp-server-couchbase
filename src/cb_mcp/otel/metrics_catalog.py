"""The metrics this server exports, described in one place.

A :class:`MetricSpec` holds the facts about a metric: what it is called, what it
captures and where it is wired in, plus the ``register`` function that does the
wiring. The recording logic lives in the metric's own module, which receives its
spec when it is registered, so the name, unit and description exist once, here.
Adding a metric means adding one spec here and one module.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from fastmcp.server.middleware import Middleware
from opentelemetry.metrics import Meter

from .metrics.caller_active import register_caller_active
from .metrics.process_cpu import register_process_cpu
from .metrics.process_memory import register_process_memory
from .metrics.threadpool import register_threadpool
from .metrics.tool_active import register_tool_active
from .metrics.tool_duration import register_tool_duration

if TYPE_CHECKING:
    from ..core.spec import ServerSpec

MetricKind = Literal["histogram", "counter", "up_down_counter", "observable_gauge"]

#: Where a metric is wired in. ``middleware`` metrics are recorded per tool call
#: and are built in ``build_app``; ``provider`` metrics are read by the exporter
#: and are registered when the provider starts; ``inline`` metrics are recorded by
#: the code that does the work, so they have no ``register`` here.
MetricLocation = Literal["middleware", "provider", "inline"]


@dataclass(frozen=True)
class MetricSpec:
    """One exported metric."""

    name: str
    kind: MetricKind
    unit: str
    description: str
    #: What is measured, and between which points.
    captures: str
    #: Attribute names on every data point.
    labels: tuple[str, ...]
    location: MetricLocation
    #: Wires the metric in, given its own spec, the meter and the server's spec
    #: (``None`` where there is none). Returns the middleware for a ``middleware``
    #: metric and ``None`` for a ``provider`` one. ``None`` for an ``inline`` one,
    #: which has nothing to wire.
    register: (
        Callable[["MetricSpec", Meter, "ServerSpec | None"], Middleware | None] | None
    )


TOOL_DURATION = MetricSpec(
    name="couchbase.mcp.tool.call.duration",
    kind="histogram",
    unit="s",
    description="Time taken by a tool call, in seconds.",
    captures=(
        "Wall time of one tool call, from the middleware receiving it to the "
        "result or error. Includes any wait for a worker thread. The status is "
        "error when the call raised or returned an error result."
    ),
    labels=("tool_name", "status", "category"),
    location="middleware",
    register=register_tool_duration,
)

TOOL_ACTIVE = MetricSpec(
    name="couchbase.mcp.tool.call.active",
    kind="up_down_counter",
    unit="{call}",
    description="Tool calls running right now in this process.",
    captures=(
        "Calls that have entered the middleware and not yet returned or raised: "
        "current concurrency, including calls waiting for a worker thread."
    ),
    labels=(),
    location="middleware",
    register=register_tool_active,
)

PROCESS_CPU_UTILIZATION = MetricSpec(
    name="process.cpu.utilization",
    kind="observable_gauge",
    unit="%",
    description=(
        "CPU used by this process, as a percentage of one core. "
        "100 means one core is saturated; above 100 means it is using more "
        "than one core."
    ),
    captures=(
        "Average CPU time of this process (all threads) over the time since the "
        "previous reading, which is one export interval. Not whole-machine CPU."
    ),
    labels=(),
    location="provider",
    register=register_process_cpu,
)

PROCESS_MEMORY_USAGE = MetricSpec(
    name="process.memory.usage",
    kind="observable_gauge",
    unit="By",
    description=(
        "Physical memory held by this process (resident set size), in bytes. "
        "A steady climb over time points to a leak."
    ),
    captures=(
        "Resident set size of this process at the time of the export: memory "
        "currently in RAM, not swapped out. Not whole-machine memory."
    ),
    labels=(),
    location="provider",
    register=register_process_memory,
)

THREADPOOL_ACTIVE = MetricSpec(
    name="couchbase.mcp.thread_pool.thread.active",
    kind="observable_gauge",
    unit="{thread}",
    description=(
        "Worker threads busy running tool calls right now in this process. "
        "Compare with the thread pool limit to see whether the process is near it."
    ),
    captures=(
        "Threads currently held by synchronous tool calls (the borrowed tokens of "
        "AnyIO's default thread limiter). Calls waiting for a free thread are "
        "not counted, and neither are async tools."
    ),
    labels=(),
    location="provider",
    register=register_threadpool,
)

CALLER_ACTIVE = MetricSpec(
    name="couchbase.mcp.caller.active",
    kind="observable_gauge",
    unit="{caller}",
    description=(
        "Distinct OAuth callers active in the last export interval on this "
        "process. A caller is active if it made at least one tool call between "
        "the previous export and this one. Only reported when OAuth is on. "
        "Per process: do not add the processes of a multi-worker server together."
    ),
    captures=(
        "Callers (token subject, else client id) with a tool call since the "
        "previous export; each export starts the next interval empty. Callers "
        "that only listed tools, and calls without OAuth, are not counted. "
        "Nothing is reported until the first OAuth caller."
    ),
    labels=(),
    location="middleware",
    register=register_caller_active,
)

CONNECTION_SETUP_DURATION = MetricSpec(
    name="couchbase.mcp.data_source.connection.setup.duration",
    kind="histogram",
    unit="s",
    description=(
        "Time taken to open a Couchbase connection, in seconds: the server's "
        "shared connection on the first tool call, or one per user when each "
        "caller's token is exchanged for a cluster token. It is the whole "
        "get_cluster call, so with JWT authentication it includes the token "
        "request or exchange."
    ),
    captures=(
        "The get_cluster call that opens a connection, from entry to returning "
        "the new cluster: lock wait, idle sweep, token request or exchange and "
        "connect. Calls that find an open connection (including token renewals) "
        "and setups that fail are not recorded."
    ),
    labels=(),
    location="inline",
    register=None,
)

#: Every exported metric. Each metric step adds its spec here.
METRICS: tuple[MetricSpec, ...] = (
    TOOL_DURATION,
    TOOL_ACTIVE,
    PROCESS_CPU_UTILIZATION,
    PROCESS_MEMORY_USAGE,
    THREADPOOL_ACTIVE,
    CALLER_ACTIVE,
    CONNECTION_SETUP_DURATION,
)
