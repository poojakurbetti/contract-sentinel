"""Shared report helpers: JUnit XML for CI systems and small text utilities."""

from __future__ import annotations

import re
from dataclasses import dataclass
from xml.sax import saxutils

# Characters XML 1.0 does not allow, even escaped (e.g. ANSI colours in a provider's error page).
_XML_ILLEGAL = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def escape(text: str) -> str:
    """``text`` for an XML element; characters XML cannot hold become ``\ufffd``."""
    return saxutils.escape(_XML_ILLEGAL.sub("\ufffd", text))


def quoteattr(text: str) -> str:
    """``text`` as a quoted XML attribute; characters XML cannot hold become ``\ufffd``."""
    return saxutils.quoteattr(_XML_ILLEGAL.sub("\ufffd", text))


@dataclass
class JUnitCase:
    name: str
    classname: str
    time_s: float = 0.0
    failure_message: str | None = None  # None = passed
    failure_text: str = ""
    skipped: str | None = None
    skipped_text: str = ""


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
            lines.append(f"    <skipped message={quoteattr(case.skipped)}>{escape(case.skipped_text)}</skipped>")
        lines.append("  </testcase>")
    lines.append("</testsuite>")
    return "\n".join(lines) + "\n"


def status_word(passed: bool) -> str:
    return "PASS" if passed else "FAIL"
