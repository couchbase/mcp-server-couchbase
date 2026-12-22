"""The metrics this server exports, described in one place.

A :class:`MetricSpec` holds the facts about a metric: what it is called, what it
captures and which code records it. It holds no recording logic. The module
named in ``recorded_by`` imports its spec for the name, unit and description,
so those strings exist once, and adding a metric means adding one spec here
and one implementation there.
"""

from dataclasses import dataclass
from typing import Literal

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
    #: Dotted path of the class or function that records it.
    recorded_by: str
    #: Bucket upper bounds; histograms only.
    buckets: tuple[float, ...] | None = None


#: Every exported metric. Each metric step adds its spec here.
METRICS: tuple[MetricSpec, ...] = ()
