"""``process.memory.usage``: memory held by this process.

An observable gauge, read by the exporter when it collects, so nothing runs per
tool call.
"""

from collections.abc import Iterable
from typing import TYPE_CHECKING

import psutil
from opentelemetry.metrics import CallbackOptions, Meter, Observation

if TYPE_CHECKING:
    from ...core.spec import ServerSpec
    from ..metrics_catalog import MetricSpec

BYTES_PER_MB = 1024 * 1024


def register_process_memory(
    spec: "MetricSpec", meter: Meter, server: "ServerSpec | None"
) -> None:
    """Report this process's resident set size, in megabytes (2^20 bytes)."""
    process = psutil.Process()

    def observe(options: CallbackOptions) -> Iterable[Observation]:
        yield Observation(process.memory_info().rss / BYTES_PER_MB)

    meter.create_observable_gauge(
        spec.name, callbacks=[observe], unit=spec.unit, description=spec.description
    )
