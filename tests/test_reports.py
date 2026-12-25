"""Tests for the shared report helpers (contractsentinel.reports)."""

from __future__ import annotations

import xml.etree.ElementTree as ET

from contractsentinel.reports import JUnitCase, junit_xml


def test_junit_xml_is_well_formed_with_control_characters() -> None:
    """A provider's error page may hold ANSI colours or NULs, which XML 1.0 forbids even when escaped."""
    case = JUnitCase("get <product>", "web.shop", failure_message="HTTP 500: \x1b[31mboom", failure_text="a\x00b\tc é 🎉")
    failure = ET.fromstring(junit_xml("suite", [case])).find("testcase/failure")
    assert failure is not None
    assert failure.get("message") == "HTTP 500: \ufffd[31mboom" and failure.text == "a\ufffdb\tc é 🎉"
