"""``process.memory.usage``: memory held by this process.

An observable gauge, read by the exporter when it collects, so nothing runs per
tool call.
"""

from collections.abc import Iterable

import psutil
from opentelemetry.metrics import CallbackOptions, Meter, Observation

from .catalog import PROCESS_MEMORY_USAGE

BYTES_PER_MB = 1024 * 1024


def register_process_memory(meter: Meter) -> None:
    """Report this process's resident set size, in megabytes (2^20 bytes)."""
    process = psutil.Process()

    def observe(options: CallbackOptions) -> Iterable[Observation]:
        yield Observation(process.memory_info().rss / BYTES_PER_MB)

    meter.create_observable_gauge(
        PROCESS_MEMORY_USAGE.name,
        callbacks=[observe],
        unit=PROCESS_MEMORY_USAGE.unit,
        description=PROCESS_MEMORY_USAGE.description,
    )
