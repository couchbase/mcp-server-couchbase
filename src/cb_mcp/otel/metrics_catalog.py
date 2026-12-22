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
#: and are registered when the provider starts.
MetricLocation = Literal["middleware", "provider"]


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
    #: metric and ``None`` for a ``provider`` one.
    register: Callable[["MetricSpec", Meter, "ServerSpec | None"], Middleware | None]


TOOL_DURATION = MetricSpec(
    name="mcp.tool.duration",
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
    name="mcp.tool.active",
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
    unit="MiBy",
    description=(
        "Physical memory held by this process (resident set size), in megabytes "
        "(1 MB = 2^20 bytes). A steady climb over time points to a leak."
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
    name="mcp.threadpool.active",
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

#: Every exported metric. Each metric step adds its spec here.
METRICS: tuple[MetricSpec, ...] = (
    TOOL_DURATION,
    TOOL_ACTIVE,
    PROCESS_CPU_UTILIZATION,
    PROCESS_MEMORY_USAGE,
    THREADPOOL_ACTIVE,
)
