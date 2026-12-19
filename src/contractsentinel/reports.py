"""Shared report helpers: JUnit XML for CI systems and small text utilities."""

from __future__ import annotations

from dataclasses import dataclass
from xml.sax.saxutils import escape, quoteattr


@dataclass
class JUnitCase:
    name: str
    classname: str
    time_s: float = 0.0
    failure_message: str | None = None  # None = passed
    failure_text: str = ""
    skipped: str | None = None


def junit_xml(suite_name: str, cases: list[JUnitCase]) -> str:
    """Render one JUnit ``<testsuite>``; understood by GitHub Actions, GitLab, Jenkins, Azure DevOps."""
    failures = sum(1 for c in cases if c.failure_message is not None)
    skipped = sum(1 for c in cases if c.skipped is not None)
    total_time = sum(c.time_s for c in cases)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f"<testsuite name={quoteattr(suite_name)} tests=\"{len(cases)}\" failures=\"{failures}\" "
        f"skipped=\"{skipped}\" errors=\"0\" time=\"{total_time:.3f}\">",
    ]
    for case in cases:
        open_tag = (
            f"  <testcase name={quoteattr(case.name)} classname={quoteattr(case.classname)} "
            f"time=\"{case.time_s:.3f}\""
        )
        if case.failure_message is None and case.skipped is None:
            lines.append(open_tag + "/>")
            continue
        lines.append(open_tag + ">")
        if case.failure_message is not None:
            lines.append(f"    <failure message={quoteattr(case.failure_message)}>{escape(case.failure_text)}</failure>")
        if case.skipped is not None:
            lines.append(f"    <skipped message={quoteattr(case.skipped)}/>")
        lines.append("  </testcase>")
    lines.append("</testsuite>")
    return "\n".join(lines) + "\n"


def status_word(passed: bool) -> str:
    return "PASS" if passed else "FAIL"
