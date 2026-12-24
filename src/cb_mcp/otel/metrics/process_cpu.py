"""``process.cpu.utilization``: CPU used by this process.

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


def register_process_cpu(
    spec: "MetricSpec", meter: Meter, server: "ServerSpec | None"
) -> None:
    """Report this process's CPU, averaged since the previous export."""
    process = psutil.Process()
    # psutil measures from the previous call, and the first call returns 0.0, so
    # read once now to make the first export cover the time since startup.
    process.cpu_percent(None)

    def observe(options: CallbackOptions) -> Iterable[Observation]:
        yield Observation(process.cpu_percent(None))

    meter.create_observable_gauge(
        spec.name, callbacks=[observe], unit=spec.unit, description=spec.description
    )
