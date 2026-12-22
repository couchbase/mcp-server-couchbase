"""The metrics this server exports, described in one place.

A :class:`MetricSpec` holds the facts about a metric: what it is called, what it
captures and which code records it. It holds no recording logic. The module
named in ``recorded_by`` imports its spec for the name, unit and description,
so those strings exist once, and adding a metric means adding one spec here
and one implementation there.
"""

from dataclasses import dataclass
from typing import Literal

from opentelemetry.metrics import Meter

MetricKind = Literal["histogram", "counter", "up_down_counter", "observable_gauge"]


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
    #: Dotted path of the class or function that records it. For an observable
    #: gauge this is a ``register(meter)`` function.
    recorded_by: str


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
    recorded_by="cb_mcp.otel.tool_duration.ToolDurationMiddleware",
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
    recorded_by="cb_mcp.otel.tool_active.ToolActiveMiddleware",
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
    recorded_by="cb_mcp.otel.process_cpu.register_process_cpu",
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
    recorded_by="cb_mcp.otel.process_memory.register_process_memory",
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
    recorded_by="cb_mcp.otel.threadpool.register_threadpool",
)

#: Every exported metric. Each metric step adds its spec here.
METRICS: tuple[MetricSpec, ...] = (
    TOOL_DURATION,
    TOOL_ACTIVE,
    PROCESS_CPU_UTILIZATION,
    PROCESS_MEMORY_USAGE,
    THREADPOOL_ACTIVE,
)


def register_observable_metrics(meter: Meter) -> None:
    """Register the metrics the exporter reads, rather than ones recorded per call.

    These are values we can only look up (process CPU and memory, thread pool use), not events we can catch.
    Imported here because the metric's module imports this one for its spec.
    Must be called inside the running event loop, as the thread limiter is
    scoped to it.
    """
    from .process_cpu import register_process_cpu  # noqa: PLC0415
    from .process_memory import register_process_memory  # noqa: PLC0415
    from .threadpool import register_threadpool  # noqa: PLC0415

    register_process_cpu(meter)
    register_process_memory(meter)
    register_threadpool(meter)
