"""``mcp.threadpool.active``: worker threads busy with tool calls.

An observable gauge, read by the exporter when it collects. Synchronous tools run
through ``anyio.to_thread.run_sync``, whose default limiter caps how many run at
once (see :func:`cb_mcp.core.serving.apply_thread_pool_limit`).
"""

from collections.abc import Iterable

from anyio.to_thread import current_default_thread_limiter
from opentelemetry.metrics import CallbackOptions, Meter, Observation

from .catalog import THREADPOOL_ACTIVE


def register_threadpool(meter: Meter) -> None:
    """Report how many of this process's worker threads are in use.

    The limiter belongs to the running event loop, and the callback runs on the
    exporter's thread where there is no loop, so it is looked up here, once.
    """
    limiter = current_default_thread_limiter()

    def observe(options: CallbackOptions) -> Iterable[Observation]:
        yield Observation(limiter.borrowed_tokens)

    meter.create_observable_gauge(
        THREADPOOL_ACTIVE.name,
        callbacks=[observe],
        unit=THREADPOOL_ACTIVE.unit,
        description=THREADPOOL_ACTIVE.description,
    )
