"""Generate and update pytest coverage, pass-rate, and test-count badges in README.md."""

from __future__ import annotations

import argparse
import json
import re
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

START_MARKER = "<!-- METRICS-BADGES:START -->"
END_MARKER = "<!-- METRICS-BADGES:END -->"
DEFAULT_REPO = "jasonwmcswain/pytest-ast-impact"


@dataclass(frozen=True)
class SuiteMetrics:
    """Aggregated pytest execution and line-coverage metrics."""

    total: int
    passed: int
    failed: int
    errors: int
    skipped: int
    coverage_pct: float

    @property
    def pass_rate_pct(self) -> float:
        executed = self.total - self.skipped
        if executed <= 0:
            return 100.0
        return (self.passed / executed) * 100.0


def parse_junit_xml(junit_path: Path) -> tuple[int, int, int, int, int]:
    """Return `(total, passed, failed, errors, skipped)` from a pytest JUnit XML report."""
    tree = ET.parse(junit_path)  # noqa: S314
    root = tree.getroot()
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))

    total = sum(int(s.attrib.get("tests", "0")) for s in suites)
    failed = sum(int(s.attrib.get("failures", "0")) for s in suites)
    errors = sum(int(s.attrib.get("errors", "0")) for s in suites)
    skipped = sum(int(s.attrib.get("skipped", "0")) for s in suites)
    passed = max(0, total - failed - errors - skipped)
    return total, passed, failed, errors, skipped


def parse_coverage_json(coverage_path: Path) -> float:
    """Return `totals.percent_covered` from a `coverage.py` JSON report."""
    data = json.loads(coverage_path.read_text(encoding="utf-8"))
    return float(data["totals"]["percent_covered"])


def coverage_color(pct: float) -> str:
    """Map line-coverage percentage to a Shields.io badge color."""
    if pct >= 90.0:
        return "brightgreen"
    if pct >= 80.0:
        return "green"
    if pct >= 70.0:
        return "yellowgreen"
    if pct >= 60.0:
        return "yellow"
    return "red"


def pass_rate_color(pct: float) -> str:
    """Map test pass-rate percentage to a Shields.io badge color."""
    if pct >= 100.0:
        return "brightgreen"
    if pct >= 95.0:
        return "yellowgreen"
    if pct >= 80.0:
        return "yellow"
    return "red"


def _escape_shields_part(value: str) -> str:
    escaped = value.replace("-", "--").replace("_", "__")
    return urllib.parse.quote(escaped, safe="")


def build_shields_url(label: str, message: str, color: str) -> str:
    """Build a static Shields.io badge URL with properly escaped path segments."""
    return (
        f"https://img.shields.io/badge/"
        f"{_escape_shields_part(label)}-{_escape_shields_part(message)}-{color}"
    )


def render_metrics_badges(metrics: SuiteMetrics, repo: str = DEFAULT_REPO) -> str:
    """Render Markdown badge links for coverage, pass rate, and test case counts."""
    ci_url = f"https://github.com/{repo}/actions/workflows/ci.yml"

    cov_msg = f"{metrics.coverage_pct:.1f}%"
    cov_url = build_shields_url("coverage", cov_msg, coverage_color(metrics.coverage_pct))

    rate = metrics.pass_rate_pct
    rate_msg = "100%" if rate >= 99.95 else f"{rate:.1f}%"
    rate_url = build_shields_url("pass rate", rate_msg, pass_rate_color(rate))

    if metrics.failed == 0 and metrics.errors == 0:
        tests_msg = f"{metrics.passed} passed"
        tests_color = "brightgreen" if metrics.passed > 0 else "lightgrey"
    else:
        tests_msg = f"{metrics.passed}/{metrics.total} passed"
        tests_color = "red"
    tests_url = build_shields_url("tests", tests_msg, tests_color)

    return "\n".join(
        [
            f"[![Coverage]({cov_url})]({ci_url})",
            f"[![Pass Rate]({rate_url})]({ci_url})",
            f"[![Tests]({tests_url})]({ci_url})",
        ]
    )


def update_readme_content(readme_text: str, metrics_block: str) -> str:
    """Replace the section between `METRICS-BADGES:START` and `METRICS-BADGES:END`."""
    pattern = re.compile(
        rf"({re.escape(START_MARKER)}\n).*?(\n{re.escape(END_MARKER)})",
        flags=re.DOTALL,
    )
    if not pattern.search(readme_text):
        raise ValueError(
            f"README is missing required badge markers ({START_MARKER} / {END_MARKER})."
        )
    return pattern.sub(rf"\1{metrics_block}\2", readme_text, count=1)


def render_step_summary(metrics: SuiteMetrics) -> str:
    """Render a Markdown table summarizing test and coverage metrics for GitHub Actions."""
    rate_str = "100%" if metrics.pass_rate_pct >= 99.95 else f"{metrics.pass_rate_pct:.1f}%"
    return (
        "## Test & Coverage Summary\n\n"
        "| Metric | Value |\n"
        "| :--- | :--- |\n"
        f"| Total Test Cases | {metrics.total} |\n"
        f"| Passed | {metrics.passed} |\n"
        f"| Failed | {metrics.failed} |\n"
        f"| Errors | {metrics.errors} |\n"
        f"| Skipped | {metrics.skipped} |\n"
        f"| Pass Rate | {rate_str} |\n"
        f"| Line Coverage | {metrics.coverage_pct:.1f}% |\n"
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for updating README badges from coverage JSON and JUnit XML."""
    parser = argparse.ArgumentParser(
        description="Update README.md test/coverage badges from pytest artifacts."
    )
    parser.add_argument("--coverage-json", type=Path, required=True)
    parser.add_argument("--junit-xml", type=Path, required=True)
    parser.add_argument("--readme", type=Path, default=Path("README.md"))
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--step-summary", type=Path, default=None)
    args = parser.parse_args(argv)

    total, passed, failed, errors, skipped = parse_junit_xml(args.junit_xml)
    coverage_pct = parse_coverage_json(args.coverage_json)
    metrics = SuiteMetrics(
        total=total,
        passed=passed,
        failed=failed,
        errors=errors,
        skipped=skipped,
        coverage_pct=coverage_pct,
    )

    badges = render_metrics_badges(metrics, repo=args.repo)
    readme_text = args.readme.read_text(encoding="utf-8")
    updated = update_readme_content(readme_text, badges)

    if not args.dry_run and updated != readme_text:
        args.readme.write_text(updated, encoding="utf-8")

    if args.step_summary is not None:
        summary_md = render_step_summary(metrics)
        with args.step_summary.open("a", encoding="utf-8") as fh:
            fh.write(summary_md + "\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
