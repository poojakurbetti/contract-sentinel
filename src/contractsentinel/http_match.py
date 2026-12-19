"""Match real HTTP requests and responses against contract interactions.

Used by the consumer-side mock server (requests) and the provider verifier
(responses). Every mismatch carries a JSON-style path such as ``$.query.page``,
``$.headers.Content-Type`` or ``$.body.items[0].price``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from . import matchers
from .contract import HttpRequest, HttpResponse
from .matchers import MISSING, MatchOptions, Mismatch

__all__ = [
    "is_json_content_type",
    "match_headers",
    "match_query",
    "match_request",
    "match_response",
    "media_type",
    "normalise_headers",
    "parse_body",
]

# Headers whose literal values are compared by media type only (``;charset=...`` ignored).
_MEDIA_TYPE_HEADERS = frozenset({"content-type", "accept"})


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def media_type(value: str | None) -> str:
    """``"application/json; charset=utf-8"`` -> ``"application/json"`` (lower-case)."""
    if not value:
        return ""
    return value.split(";", 1)[0].strip().lower()


def is_json_content_type(content_type: str | None) -> bool:
    """True for ``*/json`` and ``*/*+json`` media types."""
    kind = media_type(content_type)
    return kind.endswith("/json") or kind.endswith("+json")


def parse_body(raw: bytes, content_type: str | None) -> Any:
    """Decode a body. ``b""`` -> ``MISSING``; JSON when declared or when it parses as JSON; else text."""
    if raw is None or raw == b"":
        return MISSING
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    if not text.strip():
        return text
    try:
        return json.loads(text)
    except ValueError:
        return text


def normalise_headers(headers: Mapping[str, str] | Iterable[tuple[str, str]]) -> dict[str, str]:
    """Lower-case header names. Repeated headers are joined with ``", "``."""
    items: Iterable[tuple[str, str]]
    if hasattr(headers, "multi_items"):
        items = headers.multi_items()  # httpx.Headers / starlette Headers keep duplicates here
    elif isinstance(headers, Mapping):
        items = headers.items()
    else:
        items = headers
    result: dict[str, str] = {}
    for name, value in items:
        key = str(name).lower()
        text = str(value)
        result[key] = f"{result[key]}, {text}" if key in result else text
    return result


def _literal_text(value: Any) -> str:
    """How a literal from YAML is compared with a header or query string."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    return str(value)


def _coerce_for(spec: Any, text: str) -> Any:
    """Turn a header/query string into the JSON type a matcher expects, when it cleanly converts."""
    if not matchers.is_matcher(spec):
        return text
    kind = matchers.inferred_type(spec)
    if kind is None:
        # $enum / $oneOf: try the types of the allowed values
        candidates = list(spec.get("$enum") or []) + [matchers.example_of(v) for v in spec.get("$oneOf") or []]
        kinds = {matchers.json_type(v) for v in candidates}
        kind = next((k for k in ("integer", "number", "boolean") if k in kinds), None)
        if kind is None or "string" in kinds:
            return text
    try:
        if kind == "integer":
            return int(text)
        if kind == "number":
            number = float(text)
            return int(number) if number.is_integer() and "." not in text else number
    except ValueError:
        return text
    if kind == "boolean" and text.lower() in ("true", "false"):
        return text.lower() == "true"
    return text


def _match_string_value(spec: Any, text: str, path: str) -> list[Mismatch]:
    """Match a single header/query string against a literal or a matcher."""
    if matchers.is_matcher(spec):
        return matchers.match(spec, _coerce_for(spec, text), path)
    if isinstance(spec, (dict, list)):
        return [Mismatch(path, "contract value must be a string or a matcher", "string", text, "contract")]
    expected = _literal_text(spec)
    if text != expected:
        return [Mismatch(path, "value differs", json.dumps(expected), text, "equals")]
    return []


def _match_media_types(spec: Any, text: str, path: str) -> list[Mismatch]:
    expected = [media_type(part) for part in _literal_text(spec).split(",") if part.strip()]
    actual = [media_type(part) for part in text.split(",") if part.strip()]
    if expected != actual:
        return [Mismatch(path, "media type differs", ", ".join(expected), text, "mediaType")]
    return []


# ---------------------------------------------------------------------------
# Query and headers
# ---------------------------------------------------------------------------


def match_query(expected: Mapping[str, Any], actual: Mapping[str, Any], path: str = "$.query") -> list[Mismatch]:
    """Every expected parameter must be present and match; unlisted parameters are mismatches."""
    found: dict[str, list[str]] = {}
    for name, values in actual.items():
        if isinstance(values, (list, tuple)):
            found[name] = [str(v) for v in values]
        else:
            found[name] = [str(values)]
    mismatches: list[Mismatch] = []
    for name, spec in expected.items():
        sub = matchers.child_path(path, name)
        values = found.get(name)
        if values is None:
            if not matchers.is_optional(spec):
                mismatches.append(
                    Mismatch(sub, "required query parameter is missing", _describe_param(spec), MISSING, "required")
                )
            continue
        if isinstance(spec, list):
            if len(values) != len(spec):
                mismatches.append(
                    Mismatch(
                        sub,
                        f"parameter appears {len(values)} time(s), expected {len(spec)}",
                        _describe_param(spec),
                        values,
                        "length",
                    )
                )
            for index, (item_spec, text) in enumerate(zip(spec, values, strict=False)):
                mismatches += _match_string_value(item_spec, text, f"{sub}[{index}]")
            continue
        if matchers.is_matcher(spec) and matchers.inferred_type(spec) == "array":
            # repeated parameter described by a matcher, e.g. {$eachLike: {$regex: "\\d+"}}
            item_spec = spec.get("$eachLike")
            mismatches += matchers.match(spec, [_coerce_for(item_spec, v) for v in values], sub)
            continue
        if len(values) > 1:
            mismatches.append(
                Mismatch(sub, f"parameter is repeated {len(values)} times, expected one value", _describe_param(spec), values, "single")
            )
            continue
        mismatches += _match_string_value(spec, values[0], sub)
    for name, values in found.items():
        if name not in expected:
            shown: Any = values[0] if len(values) == 1 else values
            mismatches.append(
                Mismatch(
                    matchers.child_path(path, name),
                    "unexpected query parameter (the contract does not list it)",
                    "no such parameter",
                    shown,
                    "unexpected",
                )
            )
    return mismatches


def _describe_param(spec: Any) -> str:
    if matchers.is_matcher(spec):
        return matchers.describe(spec)
    if isinstance(spec, list):
        return "repeated: " + ", ".join(_describe_param(item) for item in spec)
    return json.dumps(_literal_text(spec))


def match_headers(expected: Mapping[str, Any], actual: Mapping[str, str], path: str = "$.headers") -> list[Mismatch]:
    """Check only the headers the contract lists. Names are case-insensitive."""
    found = normalise_headers(actual)
    mismatches: list[Mismatch] = []
    for name, spec in expected.items():
        sub = matchers.child_path(path, name)
        key = name.lower()
        if key not in found:
            if not matchers.is_optional(spec):
                mismatches.append(Mismatch(sub, "required header is missing", _describe_param(spec), MISSING, "required"))
            continue
        text = found[key]
        if key in _MEDIA_TYPE_HEADERS and not matchers.is_matcher(spec) and not isinstance(spec, (dict, list)):
            mismatches += _match_media_types(spec, text, sub)
        else:
            mismatches += _match_string_value(spec, text, sub)
    return mismatches


# ---------------------------------------------------------------------------
# Bodies
# ---------------------------------------------------------------------------


def _expects_structure(spec: Any) -> bool:
    if matchers.is_matcher(spec):
        return matchers.inferred_type(spec) in ("object", "array")
    return isinstance(spec, (dict, list))


def match_body(spec: Any, body: Any, *, path: str = "$.body", options: MatchOptions | None = None) -> list[Mismatch]:
    """Match a decoded body, with clear messages for empty and non-JSON bodies."""
    if spec is MISSING:
        return []
    if body is MISSING:
        if matchers.is_optional(spec):
            return []
        return [Mismatch(path, "body is empty", matchers.describe(spec), MISSING, "required")]
    if isinstance(body, str) and _expects_structure(spec):
        return [Mismatch(path, "body is not JSON (it could not be parsed as JSON)", matchers.describe(spec), body, "json")]
    return matchers.match(spec, body, path, options)


# ---------------------------------------------------------------------------
# Requests and responses
# ---------------------------------------------------------------------------


def match_request(
    expected: HttpRequest,
    *,
    method: str,
    path: str,
    query: Mapping[str, list[str]],
    headers: Mapping[str, str],
    body: Any,
) -> list[Mismatch]:
    """Every way an actual request differs from ``expected``. ``[]`` means it matches."""
    mismatches: list[Mismatch] = []
    if method.upper() != expected.method.upper():
        mismatches.append(Mismatch("$.method", "HTTP method differs", expected.method.upper(), method.upper(), "method"))
    if matchers.is_matcher(expected.path):
        mismatches += matchers.match(expected.path, path, "$.path")
    elif path != str(expected.path):
        mismatches.append(Mismatch("$.path", "path differs", str(expected.path), path, "equals"))
    mismatches += match_query(expected.query, query)
    mismatches += match_headers(expected.headers, headers)
    mismatches += match_body(expected.body, body)
    return mismatches


def match_response(
    expected: HttpResponse,
    *,
    status: int,
    headers: Mapping[str, str],
    body: Any,
    strict: bool = False,
) -> list[Mismatch]:
    """Every way an actual response differs from ``expected``. ``strict`` rejects unlisted body fields."""
    mismatches: list[Mismatch] = []
    if int(status) != int(expected.status):
        mismatches.append(Mismatch("$.status", "status code differs", str(expected.status), int(status), "status"))
    mismatches += match_headers(expected.headers, headers)
    mismatches += match_body(expected.body, body, options=MatchOptions(strict=strict))
    return mismatches
