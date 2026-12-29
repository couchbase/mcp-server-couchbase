"""What the OpenTelemetry metrics middleware costs per call, stub cluster.

Three setups of the same server, on the same tools:

* ``baseline``: no metrics middleware, as the server was before metrics existed.
* ``off``: the middleware is registered but no provider is installed, so the
  instruments are no-ops. This is what every default deployment runs, because
  the middleware is always registered and only ``start_metrics`` turns metrics on.
* ``on``: the middleware records into a real SDK provider with an in-memory
  reader. That is the cost of recording; exporting happens on the reader's own
  thread once per interval and is not part of a call.

The rounds are interleaved (baseline, off, on, baseline, ...) so that machine
noise does not favour one setup. The overhead is microseconds against a call that
takes milliseconds, so compare the medians across rounds, not single runs.
"""

from __future__ import annotations

import statistics

import pytest
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from ._harness import (
    ITERATIONS,
    StubClusterProvider,
    build_perf_server,
    check_ratio,
    run_load,
)

KEYSPACE = {"bucket_name": "b", "scope_name": "_default", "collection_name": "_default"}
ROUNDS = 5
# Overhead is tiny but the machine is noisy; a generous ceiling is enough to
# catch a middleware that became expensive. Only enforced with CB_MCP_PERF_ASSERT=1.
MAX_RATIO = 1.3

CASES = [
    ("config_status c1", "get_server_configuration_status", {}, 1),
    ("config_status c10", "get_server_configuration_status", {}, 10),
    ("get_document c1", "get_document_by_id", {**KEYSPACE, "document_id": "k"}, 1),
]


def _servers():
    return {
        "baseline": build_perf_server(StubClusterProvider()),
        # The global meter, as build_app uses it: a no-op until a provider is set.
        "off": build_perf_server(
            StubClusterProvider(), metrics_meter=metrics.get_meter("cb_mcp")
        ),
        "on": build_perf_server(
            StubClusterProvider(),
            metrics_meter=MeterProvider(
                metric_readers=[InMemoryMetricReader()]
            ).get_meter("cb_mcp"),
        ),
    }


@pytest.mark.asyncio
async def test_metrics_middleware_overhead():
    servers = _servers()
    iterations = max(ITERATIONS, 300)
    print(f"\n{ROUNDS} interleaved rounds of {iterations} calls per worker")
    for label, tool, args, concurrency in CASES:
        p50: dict[str, list[float]] = {name: [] for name in servers}
        mean: dict[str, list[float]] = {name: [] for name in servers}
        for _ in range(ROUNDS):
            for name, mcp in servers.items():
                r = await run_load(
                    mcp, tool, args, concurrency=concurrency, iterations=iterations
                )
                assert r.errors == 0, f"{label} {name}: {r.errors} errors"
                p50[name].append(r.p50)
                mean[name].append(r.mean)
        base = statistics.median(p50["baseline"])
        base_mean = statistics.median(mean["baseline"])
        print(f"\n{label}")
        for name in servers:
            m50, mmean = statistics.median(p50[name]), statistics.median(mean[name])
            print(
                f"  {name:9s} p50 {m50:7.3f} ms ({m50 / base:5.2f}x)   "
                f"mean {mmean:7.3f} ms ({mmean / base_mean:5.2f}x)"
            )
        for name in ("off", "on"):
            check_ratio(
                f"{label} {name} vs baseline (mean)",
                statistics.median(mean[name]),
                base_mean,
                MAX_RATIO,
            )
