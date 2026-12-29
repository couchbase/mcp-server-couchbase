"""Tests for the OpenTelemetry metric catalog (cb_mcp.otel.metrics_catalog)."""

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


def test_every_spec_says_where_it_is_wired_and_can_register():
    for spec in METRICS:
        assert spec.location in {"middleware", "provider", "inline"}, spec.name
        # An inline metric is recorded by the code that does the work: nothing to wire.
        assert callable(spec.register) == (spec.location != "inline"), spec.name


def test_every_metric_has_a_readme_row():
    readme = README.read_text()
    for spec in METRICS:
        assert f"`{spec.name}`" in readme, f"{spec.name} is missing from README.md"
