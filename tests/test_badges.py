from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

# Allow importing scripts/update_readme_badges.py directly in tests
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from update_readme_badges import (  # noqa: E402
    SuiteMetrics,
    build_shields_url,
    coverage_color,
    main,
    parse_coverage_json,
    parse_junit_xml,
    pass_rate_color,
    render_metrics_badges,
    render_step_summary,
    update_readme_content,
)


def test_parse_junit_xml_testsuites_wrapper(tmp_path: Path) -> None:
    junit = tmp_path / "junit.xml"
    junit.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        "<testsuites>"
        '<testsuite name="pytest" tests="67" errors="0" failures="0" skipped="0" time="3.2"/>'
        "</testsuites>",
        encoding="utf-8",
    )
    assert parse_junit_xml(junit) == (67, 67, 0, 0, 0)


def test_parse_junit_xml_with_failures_errors_and_skips(tmp_path: Path) -> None:
    junit = tmp_path / "junit.xml"
    junit.write_text(
        '<testsuite name="pytest" tests="100" errors="1" failures="2" skipped="3"/>',
        encoding="utf-8",
    )
    assert parse_junit_xml(junit) == (100, 94, 2, 1, 3)


def test_parse_coverage_json(tmp_path: Path) -> None:
    cov = tmp_path / "coverage.json"
    cov.write_text(json.dumps({"totals": {"percent_covered": 92.456}}), encoding="utf-8")
    assert parse_coverage_json(cov) == pytest.approx(92.456)


@pytest.mark.parametrize(
    ("pct", "expected"),
    [
        (95.0, "brightgreen"),
        (90.0, "brightgreen"),
        (85.0, "green"),
        (75.0, "yellowgreen"),
        (65.0, "yellow"),
        (50.0, "red"),
    ],
)
def test_coverage_color_thresholds(pct: float, expected: str) -> None:
    assert coverage_color(pct) == expected


@pytest.mark.parametrize(
    ("pct", "expected"),
    [
        (100.0, "brightgreen"),
        (96.0, "yellowgreen"),
        (85.0, "yellow"),
        (70.0, "red"),
    ],
)
def test_pass_rate_color_thresholds(pct: float, expected: str) -> None:
    assert pass_rate_color(pct) == expected


def test_build_shields_url_escapes_special_characters() -> None:
    url = build_shields_url("pass rate", "100%", "brightgreen")
    assert url == "https://img.shields.io/badge/pass%20rate-100%25-brightgreen"

    dashed = build_shields_url("my-label", "a_b-c", "blue")
    assert dashed == "https://img.shields.io/badge/my--label-a__b--c-blue"


def test_render_metrics_badges_all_passing() -> None:
    metrics = SuiteMetrics(total=67, passed=67, failed=0, errors=0, skipped=0, coverage_pct=91.4)
    block = render_metrics_badges(metrics, repo="owner/repo")
    assert "coverage-91.4%25-brightgreen" in block
    assert "pass%20rate-100%25-brightgreen" in block
    assert "tests-67%20passed-brightgreen" in block
    assert "https://github.com/owner/repo/actions/workflows/ci.yml" in block


def test_render_metrics_badges_with_failures() -> None:
    metrics = SuiteMetrics(total=10, passed=8, failed=1, errors=1, skipped=0, coverage_pct=74.2)
    block = render_metrics_badges(metrics, repo="owner/repo")
    assert "coverage-74.2%25-yellowgreen" in block
    assert "pass%20rate-80.0%25-yellow" in block
    assert "tests-8%2F10%20passed-red" in block


def test_update_readme_content_replaces_markers_only() -> None:
    readme = (
        "# Title\n"
        "<!-- METRICS-BADGES:START -->\n"
        "old badges\n"
        "<!-- METRICS-BADGES:END -->\n"
        "Body text.\n"
    )
    updated = update_readme_content(readme, "new badges")
    assert updated == (
        "# Title\n"
        "<!-- METRICS-BADGES:START -->\n"
        "new badges\n"
        "<!-- METRICS-BADGES:END -->\n"
        "Body text.\n"
    )


def test_update_readme_content_raises_when_markers_missing() -> None:
    with pytest.raises(ValueError, match="METRICS-BADGES"):
        update_readme_content("# No markers here\n", "badges")


def test_cli_updates_readme_and_writes_step_summary(tmp_path: Path) -> None:
    cov = tmp_path / "coverage.json"
    cov.write_text(json.dumps({"totals": {"percent_covered": 93.2}}), encoding="utf-8")
    junit = tmp_path / "junit.xml"
    junit.write_text(
        '<testsuite tests="70" errors="0" failures="0" skipped="0"/>', encoding="utf-8"
    )
    readme = tmp_path / "README.md"
    readme.write_text(
        "# Demo\n<!-- METRICS-BADGES:START -->\nold\n<!-- METRICS-BADGES:END -->\n",
        encoding="utf-8",
    )
    summary = tmp_path / "summary.md"

    rc = main(
        [
            "--coverage-json",
            str(cov),
            "--junit-xml",
            str(junit),
            "--readme",
            str(readme),
            "--step-summary",
            str(summary),
        ]
    )
    assert rc == 0
    new_readme = readme.read_text(encoding="utf-8")
    assert "coverage-93.2%25-brightgreen" in new_readme
    assert "tests-70%20passed-brightgreen" in new_readme

    summary_text = summary.read_text(encoding="utf-8")
    assert "93.2%" in summary_text
    assert "70" in summary_text
    assert (
        render_step_summary(
            SuiteMetrics(total=70, passed=70, failed=0, errors=0, skipped=0, coverage_pct=93.2)
        )
        in summary_text
    )
