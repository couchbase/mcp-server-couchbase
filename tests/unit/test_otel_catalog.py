"""Tests for the OpenTelemetry metric catalog (cb_mcp.otel.catalog)."""

import importlib
from pathlib import Path

from cb_mcp.otel import METRICS

README = Path(__file__).resolve().parents[2] / "README.md"


def test_names_are_unique():
    names = [spec.name for spec in METRICS]
    assert len(names) == len(set(names))


def test_every_spec_is_complete():
    for spec in METRICS:
        assert spec.unit and spec.description and spec.captures, spec.name
        assert spec.labels is not None, spec.name
        # Only a histogram has buckets, and every histogram has them.
        assert (spec.buckets is not None) == (spec.kind == "histogram"), spec.name


def test_recorded_by_exists():
    for spec in METRICS:
        module, _, attr = spec.recorded_by.rpartition(".")
        assert hasattr(importlib.import_module(module), attr), spec.name


def test_every_metric_has_a_readme_row():
    readme = README.read_text()
    for spec in METRICS:
        assert f"`{spec.name}`" in readme, f"{spec.name} is missing from README.md"
