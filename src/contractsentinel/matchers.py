"""The matcher engine.

A *spec* describes what a value must look like. A spec is one of:

* a **matcher**: a dict whose keys all start with ``$`` (for example
  ``{"$type": "integer", "$min": 0, "$example": 10}``);
* a **literal object**: any other dict. Each field is itself a spec. Fields
  whose spec is a matcher with ``$optional: true`` may be absent;
* a **literal array**: a list of specs, matched position by position;
* a **literal scalar**: matched by exact value (``True`` never equals ``1``).

Supported matcher keys (see ``MATCHER_KEYS``)::

    $type       string | integer | number | boolean | object | array | null | any
    $example    example value (used by the mock server and request builder)
    $regex      full-match regular expression (strings)
    $enum       list of allowed values
    $format     uuid | date-time | date | time | email | uri | ipv4 | ipv6
    $min $max   numeric bounds (inclusive)
    $minLength $maxLength   string length bounds
    $optional   the field may be absent from its parent object
    $nullable   the value may be null
    $eachLike   array whose every item matches this spec
    $minItems $maxItems     array length bounds ($minItems defaults to 1 with $eachLike)
    $oneOf      list of specs; the value must match at least one
    $like       example value; matched by type, recursively (like Pact's ``like``)
    $fields     object spec (use when the object itself needs $optional/$nullable/$strict,
                or when the JSON has keys that start with ``$``: keys under $fields are literal)
    $strict     object: fail on fields that the spec does not list
    $equals     exact value (use when a literal would be mistaken for a matcher)
    $description  free text, ignored by matching

When a matcher has no ``$type``, the type is inferred: ``$regex``/``$format``/
``$minLength``/``$maxLength`` imply string, ``$eachLike``/``$minItems``/``$maxItems``
imply array, ``$fields`` implies object, ``$min``/``$max`` imply number, and a lone
``$example`` means "same type as the example".
"""

from __future__ import annotations

import datetime as _dt
import ipaddress
import json
import math
import re
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

MATCHER_KEYS = frozenset(
    {
        "$type",
        "$example",
        "$regex",
        "$enum",
        "$format",
        "$min",
        "$max",
        "$minLength",
        "$maxLength",
        "$optional",
        "$nullable",
        "$eachLike",
        "$minItems",
        "$maxItems",
        "$oneOf",
        "$like",
        "$fields",
        "$strict",
        "$equals",
        "$description",
    }
)

TYPES = frozenset({"string", "integer", "number", "boolean", "object", "array", "null", "any"})
FORMATS = frozenset({"uuid", "date-time", "date", "time", "email", "uri", "ipv4", "ipv6"})

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class _Missing:
    """Sentinel for 'this field is absent'. Distinct from None (JSON null)."""

    _instance: _Missing | None = None

    def __new__(cls) -> _Missing:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "<missing>"

    def __bool__(self) -> bool:
        return False


MISSING: Any = _Missing()


@dataclass(frozen=True)
class Mismatch:
    """One reason why an actual value does not satisfy a spec."""

    path: str
    message: str
    expected: str = ""
    actual: Any = None
    rule: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "message": self.message,
            "expected": self.expected,
            "actual": _preview(self.actual),
            "rule": self.rule,
        }

    def __str__(self) -> str:
        text = f"{self.path}: {self.message}"
        if self.expected:
            text += f" (expected {self.expected}"
            if self.actual is not MISSING:
                text += f", got {_preview(self.actual)}"
            text += ")"
        return text


@dataclass
class MatchOptions:
    strict: bool = False  # fail on fields that the spec does not list (Postel's law off)
    max_mismatches: int = 50


@dataclass
class _Ctx:
    options: MatchOptions
    mismatches: list[Mismatch] = field(default_factory=list)

    def add(self, path: str, message: str, expected: str = "", actual: Any = None, rule: str = "") -> None:
        if len(self.mismatches) < self.options.max_mismatches:
            self.mismatches.append(Mismatch(path, message, expected, actual, rule))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def is_matcher(spec: Any) -> bool:
    return isinstance(spec, dict) and bool(spec) and all(isinstance(k, str) and k.startswith("$") for k in spec)


def is_optional(spec: Any) -> bool:
    return is_matcher(spec) and bool(spec.get("$optional"))


def is_nullable(spec: Any) -> bool:
    return is_matcher(spec) and bool(spec.get("$nullable"))


def _preview(value: Any, limit: int = 80) -> Any:
    if value is MISSING:
        return "<missing>"
    if isinstance(value, (dict, list)):
        text = json.dumps(value, default=str)
        return text if len(text) <= limit else text[: limit - 1] + "…"
    if isinstance(value, str) and len(value) > limit:
        return value[: limit - 1] + "…"
    return value


def json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def type_matches(expected: str, value: Any) -> bool:
    actual = json_type(value)
    if expected == "any":
        return True
    if expected == "number":
        return actual in ("integer", "number")
    if expected == "integer" and actual == "number":
        return float(value).is_integer()
    return expected == actual


def inferred_type(spec: dict[str, Any]) -> str | None:
    """The JSON type a matcher implies, or None when it does not constrain the type."""
    if "$type" in spec:
        return spec["$type"]
    if "$equals" in spec:
        return json_type(spec["$equals"])
    if any(k in spec for k in ("$regex", "$format", "$minLength", "$maxLength")):
        return "string"
    if any(k in spec for k in ("$eachLike", "$minItems", "$maxItems")):
        return "array"
    if "$fields" in spec:
        return "object"
    if "$like" in spec:
        return json_type(spec["$like"])
    if any(k in spec for k in ("$min", "$max")):
        return "number"
    if "$enum" in spec or "$oneOf" in spec:
        return None
    if "$example" in spec and spec["$example"] is not None:
        return json_type(spec["$example"])
    return None


def check_format(fmt: str, value: str) -> bool:
    try:
        if fmt == "uuid":
            uuid.UUID(value)
            return len(value) == 36
        if fmt == "date-time":
            text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
            if "T" not in text and "t" not in text:
                return False
            _dt.datetime.fromisoformat(text)
            return True
        if fmt == "date":
            _dt.date.fromisoformat(value)
            return len(value) == 10
        if fmt == "time":
            _dt.time.fromisoformat(value[:-1] if value.endswith("Z") else value)
            return True
        if fmt == "email":
            return bool(_EMAIL_RE.match(value))
        if fmt == "uri":
            if any(ch.isspace() for ch in value) or not re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*:", value):
                return False
            parsed = urlparse(value)
            return bool(parsed.scheme and (parsed.netloc or parsed.path))
        if fmt == "ipv4":
            ipaddress.IPv4Address(value)
            return True
        if fmt == "ipv6":
            ipaddress.IPv6Address(value)
            return True
    except (ValueError, TypeError):
        return False
    return False


def describe(spec: Any) -> str:
    """A short human description of a spec, used in mismatch messages."""
    if not is_matcher(spec):
        if isinstance(spec, dict):
            return "object"
        if isinstance(spec, list):
            return f"array of {len(spec)} item(s)"
        return json.dumps(spec, default=str)
    parts: list[str] = []
    if "$equals" in spec:
        return json.dumps(spec["$equals"], default=str)
    if "$oneOf" in spec:
        return "one of: " + " | ".join(describe(s) for s in spec["$oneOf"])
    if "$like" in spec:
        parts.append(f"like {_preview(spec['$like'], 40)}")
    kind = inferred_type(spec)
    if kind and "$like" not in spec:
        parts.append(kind)
    if "$format" in spec:
        parts.append(f"in {spec['$format']} format")
    if "$regex" in spec:
        parts.append(f"matching /{spec['$regex']}/")
    if "$enum" in spec:
        parts.append("one of " + json.dumps(spec["$enum"], default=str))
    if "$min" in spec:
        parts.append(f">= {spec['$min']}")
    if "$max" in spec:
        parts.append(f"<= {spec['$max']}")
    if "$minLength" in spec:
        parts.append(f"length >= {spec['$minLength']}")
    if "$maxLength" in spec:
        parts.append(f"length <= {spec['$maxLength']}")
    if "$eachLike" in spec:
        parts.append(f"each item {describe(spec['$eachLike'])}")
    if "$minItems" in spec:
        parts.append(f"at least {spec['$minItems']} item(s)")
    if "$maxItems" in spec:
        parts.append(f"at most {spec['$maxItems']} item(s)")
    if spec.get("$nullable"):
        parts.append("or null")
    return " ".join(parts) if parts else "any value"


def child_path(path: str, key: str | int) -> str:
    if isinstance(key, int):
        return f"{path}[{key}]"
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_\-]*", key):
        return f"{path}.{key}"
    return f"{path}[{json.dumps(key)}]"


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------


def match(spec: Any, actual: Any, path: str = "$", options: MatchOptions | None = None) -> list[Mismatch]:
    """Return every way ``actual`` fails ``spec``. An empty list means it matches."""
    ctx = _Ctx(options or MatchOptions())
    _match(spec, actual, path, ctx)
    return ctx.mismatches


def matches(spec: Any, actual: Any, options: MatchOptions | None = None) -> bool:
    return not match(spec, actual, options=options)


def _match(spec: Any, actual: Any, path: str, ctx: _Ctx) -> None:
    if is_matcher(spec):
        _match_matcher(spec, actual, path, ctx)
    elif isinstance(spec, dict):
        _match_object(spec, actual, path, ctx, strict=ctx.options.strict)
    elif isinstance(spec, list):
        _match_array_literal(spec, actual, path, ctx)
    else:
        _match_literal(spec, actual, path, ctx)


def _match_literal(spec: Any, actual: Any, path: str, ctx: _Ctx) -> None:
    if actual is MISSING:
        ctx.add(path, "field is missing", describe(spec), actual, "required")
        return
    same_kind = json_type(spec) == json_type(actual) or (
        json_type(spec) in ("integer", "number") and json_type(actual) in ("integer", "number")
    )
    if not same_kind or spec != actual:
        ctx.add(path, "value differs", describe(spec), actual, "equals")


def _match_array_literal(spec: list[Any], actual: Any, path: str, ctx: _Ctx) -> None:
    if not isinstance(actual, list):
        ctx.add(path, "expected an array", describe(spec), actual, "type")
        return
    if len(actual) != len(spec):
        ctx.add(path, f"array has {len(actual)} item(s), expected exactly {len(spec)}", describe(spec), actual, "length")
    for index, (item_spec, item) in enumerate(zip(spec, actual, strict=False)):
        _match(item_spec, item, child_path(path, index), ctx)


def _match_object(spec: dict[str, Any], actual: Any, path: str, ctx: _Ctx, *, strict: bool) -> None:
    if not isinstance(actual, dict):
        ctx.add(path, "expected an object", "object", actual, "type")
        return
    for key, field_spec in spec.items():
        sub = child_path(path, key)
        if key not in actual:
            if not is_optional(field_spec):
                ctx.add(sub, "required field is missing", describe(field_spec), MISSING, "required")
            continue
        _match(field_spec, actual[key], sub, ctx)
    if strict:
        for key in actual:
            if key not in spec:
                ctx.add(child_path(path, key), "unexpected field (strict mode)", "no such field", actual[key], "strict")


def _match_matcher(spec: dict[str, Any], actual: Any, path: str, ctx: _Ctx) -> None:
    if actual is MISSING:
        ctx.add(path, "required field is missing", describe(spec), MISSING, "required")
        return

    if actual is None:
        if spec.get("$nullable") or spec.get("$type") in ("null", "any"):
            return
        if "$equals" in spec and spec["$equals"] is None:
            return
        if "$like" in spec and spec["$like"] is None:
            return  # a null $like template means "any value"
        if "$example" in spec and spec["$example"] is None and inferred_type(spec) is None:
            return  # {$example: null} alone documents a null value
        if "$oneOf" not in spec and not ("$enum" in spec and None in spec["$enum"]):
            ctx.add(path, "value is null", describe(spec), None, "nullable")
            return

    if "$equals" in spec:
        _match_literal(spec["$equals"], actual, path, ctx)
        return

    if "$oneOf" in spec:
        variant_errors = []
        for variant in spec["$oneOf"]:
            sub = _Ctx(ctx.options)
            _match(variant, actual, path, sub)
            if not sub.mismatches:
                break
            variant_errors.append(sub.mismatches[0])
        else:
            detail = "; ".join(f"[{i + 1}] {m.message} at {m.path}" for i, m in enumerate(variant_errors))
            ctx.add(path, f"matches none of the allowed shapes ({detail})", describe(spec), actual, "oneOf")
            return

    if "$like" in spec:
        _match_like(spec["$like"], actual, path, ctx)

    kind = inferred_type(spec)
    if kind and "$like" not in spec and "$oneOf" not in spec and not type_matches(kind, actual):
        ctx.add(path, f"wrong type ({json_type(actual)})", describe(spec), actual, "type")
        return

    if "$enum" in spec and actual not in spec["$enum"]:
        ctx.add(path, "value is not one of the allowed values", describe(spec), actual, "enum")

    if isinstance(actual, str):
        if "$regex" in spec:
            try:
                ok = re.fullmatch(spec["$regex"], actual) is not None
            except (re.error, TypeError) as exc:
                ctx.add(path, f"the contract's $regex is invalid ({exc})", f"/{spec['$regex']}/", actual, "regex")
            else:
                if not ok:
                    ctx.add(path, "string does not match the pattern", f"/{spec['$regex']}/", actual, "regex")
        if "$format" in spec and not check_format(spec["$format"], actual):
            ctx.add(path, f"string is not a valid {spec['$format']}", spec["$format"], actual, "format")
        if "$minLength" in spec and len(actual) < spec["$minLength"]:
            ctx.add(path, "string is too short", f"length >= {spec['$minLength']}", actual, "minLength")
        if "$maxLength" in spec and len(actual) > spec["$maxLength"]:
            ctx.add(path, "string is too long", f"length <= {spec['$maxLength']}", actual, "maxLength")

    if isinstance(actual, (int, float)) and not isinstance(actual, bool):
        if "$min" in spec and actual < spec["$min"]:
            ctx.add(path, "number is below the minimum", f">= {spec['$min']}", actual, "min")
        if "$max" in spec and actual > spec["$max"]:
            ctx.add(path, "number is above the maximum", f"<= {spec['$max']}", actual, "max")

    if isinstance(actual, list):
        min_items = spec.get("$minItems", 1 if "$eachLike" in spec else None)
        if min_items is not None and len(actual) < min_items:
            ctx.add(path, f"array has {len(actual)} item(s)", f"at least {min_items}", actual, "minItems")
        if "$maxItems" in spec and len(actual) > spec["$maxItems"]:
            ctx.add(path, f"array has {len(actual)} item(s)", f"at most {spec['$maxItems']}", actual, "maxItems")
        if "$eachLike" in spec:
            for index, item in enumerate(actual):
                _match(spec["$eachLike"], item, child_path(path, index), ctx)

    if "$fields" in spec:
        strict = bool(spec.get("$strict", ctx.options.strict))
        _match_object(spec["$fields"], actual, path, ctx, strict=strict)
    elif (
        spec.get("$strict")
        and not ctx.options.strict
        and isinstance(actual, dict)
        and "$like" in spec
        and isinstance(spec["$like"], dict)
    ):
        for key in actual:
            if key not in spec["$like"]:
                ctx.add(child_path(path, key), "unexpected field (strict mode)", "no such field", actual[key], "strict")


def _is_known_matcher(value: Any) -> bool:
    """Inside a ``$like`` template, only dicts made of *known* matcher keys are matchers.

    Other ``$``-prefixed keys (``$schema``, ``$oid``) are ordinary JSON there.
    """
    return is_matcher(value) and set(value) <= MATCHER_KEYS


def _distinct_templates(example: list[Any]) -> list[Any]:
    """One template per distinct JSON type in a ``$like`` array example (nulls ignored)."""
    seen: dict[str, Any] = {}
    for item in example:
        if item is None:
            continue
        kind = json_type(item) if json_type(item) != "integer" else "number"
        seen.setdefault(kind, item)
    return list(seen.values()) or [None]


def _match_like(example: Any, actual: Any, path: str, ctx: _Ctx) -> None:
    """Match by type, recursively, using ``example`` as the template."""
    if example is None:
        return  # null in a $like template means "any value"
    if _is_known_matcher(example):
        _match(example, actual, path, ctx)
        return
    if isinstance(example, dict):
        if not isinstance(actual, dict):
            ctx.add(path, f"wrong type ({json_type(actual)})", "object", actual, "type")
            return
        for key, value in example.items():
            sub = child_path(path, key)
            if key not in actual:
                if not (_is_known_matcher(value) and value.get("$optional")):
                    ctx.add(sub, "required field is missing", f"like {_preview(value, 40)}", MISSING, "required")
            else:
                _match_like(value, actual[key], sub, ctx)
        if ctx.options.strict:
            for key in actual:
                if key not in example:
                    ctx.add(child_path(path, key), "unexpected field (strict mode)", "no such field", actual[key], "strict")
        return
    if isinstance(example, list):
        if not isinstance(actual, list):
            ctx.add(path, f"wrong type ({json_type(actual)})", "array", actual, "type")
            return
        if example:
            if not actual:
                ctx.add(path, "array is empty", "at least 1 item", actual, "minItems")
            templates = _distinct_templates(example)
            allows_null = any(e is None for e in example)
            for index, item in enumerate(actual):
                sub_path = child_path(path, index)
                if item is None and allows_null:
                    continue
                if len(templates) == 1:
                    _match_like(templates[0], item, sub_path, ctx)
                    continue
                # mixed example: each item must look like at least one of the example's items
                for template in templates:
                    probe = _Ctx(ctx.options)
                    _match_like(template, item, sub_path, probe)
                    if not probe.mismatches:
                        break
                else:
                    kinds = ", ".join(sorted({json_type(t) for t in templates}))
                    ctx.add(sub_path, "item looks like none of the example items", f"like one of: {kinds}", item, "type")
        return
    expected = json_type(example)
    if not type_matches(expected if expected != "integer" else "number", actual) and not type_matches(expected, actual):
        ctx.add(path, f"wrong type ({json_type(actual)})", expected, actual, "type")


# ---------------------------------------------------------------------------
# Example generation
# ---------------------------------------------------------------------------

try:  # Python 3.11+
    import re._parser as _sre_parse  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - Python 3.10
    import sre_parse as _sre_parse  # type: ignore[no-redef]


def example_for_regex(pattern: str) -> str | None:
    """A short string that fully matches ``pattern``, or None when one can't be built.

    Handles the patterns APIs use in practice: literals, character classes and
    ranges, ``\\d \\w \\s``, ``.``, groups, alternation and bounded or unbounded
    repeats. The result is always checked with ``re.fullmatch``.
    """
    try:
        parsed = _sre_parse.parse(pattern)
        text = _gen(list(parsed))
    except Exception:  # unsupported construct or invalid pattern
        return None
    try:
        return text if re.fullmatch(pattern, text) else None
    except re.error:
        return None


def _gen(items: list[Any]) -> str:
    out: list[str] = []
    for op, arg in items:
        name = str(op)
        if name == "LITERAL":
            out.append(chr(arg))
        elif name == "NOT_LITERAL":
            out.append("a" if chr(arg) != "a" else "b")
        elif name == "ANY":
            out.append("a")
        elif name == "IN":
            out.append(_gen_class(arg))
        elif name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
            low, high, sub = arg
            count = low if low > 0 else (1 if high and high >= 1 else 0)
            out.append(_gen(list(sub)) * count)
        elif name == "SUBPATTERN":
            out.append(_gen(list(arg[-1])))
        elif name == "BRANCH":
            out.append(_gen(list(arg[1][0])))
        elif name in ("AT", "ASSERT", "ASSERT_NOT", "GROUPREF"):
            continue  # anchors/assertions add no characters; the final fullmatch check catches the rest
        else:
            raise ValueError(f"unsupported regex construct {name}")
    return "".join(out)


def _gen_class(items: list[Any]) -> str:
    negate = any(str(op) == "NEGATE" for op, _ in items)
    if negate:
        excluded = {chr(arg) for op, arg in items if str(op) == "LITERAL"}
        for candidate in "aZ0_":
            if candidate not in excluded:
                return candidate
        raise ValueError("cannot satisfy negated class")
    for op, arg in items:
        name = str(op)
        if name == "LITERAL":
            return chr(arg)
        if name == "RANGE":
            return chr(arg[0])
        if name == "CATEGORY":
            category = str(arg)
            if "DIGIT" in category and "NOT" not in category:
                return "0"
            if "SPACE" in category and "NOT" not in category:
                return " "
            return "a"
    raise ValueError("empty character class")


_FORMAT_EXAMPLES = {
    "uuid": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
    "date-time": "2026-01-01T09:00:00Z",
    "date": "2026-01-01",
    "time": "09:00:00",
    "email": "user@example.com",
    "uri": "https://example.com",
    "ipv4": "192.0.2.1",
    "ipv6": "2001:db8::1",
}


def example_of(spec: Any, *, include_optional: bool = True) -> Any:
    """Build a representative value that satisfies ``spec``.

    Used by the mock server (responses) and by the provider verifier (requests).
    Optional fields are included only when they carry an explicit ``$example``.
    Returns ``MISSING`` for an optional field with nothing to show.
    """
    if is_matcher(spec):
        if "$example" in spec:
            return spec["$example"]
        if "$equals" in spec:
            return spec["$equals"]
        if "$like" in spec:
            return _strip_matchers(spec["$like"])
        if "$oneOf" in spec and spec["$oneOf"]:
            return example_of(spec["$oneOf"][0], include_optional=include_optional)
        if "$enum" in spec and spec["$enum"]:
            return spec["$enum"][0]
        if "$eachLike" in spec:
            count = max(1, int(spec.get("$minItems", 1)))
            return [example_of(spec["$eachLike"], include_optional=include_optional) for _ in range(count)]
        if "$fields" in spec:
            return _example_fields(spec["$fields"], include_optional)
        kind = inferred_type(spec)
        if kind is None and spec.get("$nullable"):
            return None
        if kind == "string":
            if "$format" in spec:
                return _FORMAT_EXAMPLES.get(spec["$format"], "")
            if "$regex" in spec and isinstance(spec["$regex"], str):
                generated = example_for_regex(spec["$regex"])
                if generated is not None:
                    return generated
            text = "example"
            if "$minLength" in spec and len(text) < spec["$minLength"]:
                text = text.ljust(spec["$minLength"], "x")
            if "$maxLength" in spec:
                text = text[: spec["$maxLength"]]
            return text
        if kind in ("integer", "number"):
            value = spec["$min"] if "$min" in spec else (spec["$max"] if "$max" in spec and spec["$max"] < 1 else 1)
            if "$max" in spec and value > spec["$max"]:
                value = spec["$max"]
            if kind == "integer":
                return int(value) if float(value).is_integer() else math.ceil(value)
            return float(value)
        if kind == "boolean":
            return True
        if kind == "object":
            return {}
        if kind == "array":
            return []
        if kind == "null":
            return None
        return None
    if isinstance(spec, dict):
        return _example_fields(spec, include_optional)
    if isinstance(spec, list):
        return [example_of(item, include_optional=include_optional) for item in spec]
    return spec


def _example_fields(fields: dict[str, Any], include_optional: bool) -> dict[str, Any]:
    """Example object for a field map; keys are literal (they may start with ``$``)."""
    result: dict[str, Any] = {}
    for key, field_spec in fields.items():
        if is_optional(field_spec) and ("$example" not in field_spec or not include_optional):
            continue
        value = example_of(field_spec, include_optional=include_optional)
        if value is not MISSING:
            result[key] = value
    return result


def _strip_matchers(value: Any) -> Any:
    if _is_known_matcher(value):
        return example_of(value)
    if isinstance(value, dict):
        return {k: _strip_matchers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_strip_matchers(v) for v in value]
    return value


# ---------------------------------------------------------------------------
# Linting
# ---------------------------------------------------------------------------


def lint(spec: Any, path: str = "$") -> list[str]:
    """Problems with a spec itself (unknown keys, bad regexes, examples that break their own rules)."""
    problems: list[str] = []
    _lint(spec, path, problems)
    return problems


def _lint(spec: Any, path: str, problems: list[str]) -> None:
    if isinstance(spec, dict) and spec and any(isinstance(k, str) and k.startswith("$") for k in spec):
        plain = [k for k in spec if not (isinstance(k, str) and k.startswith("$"))]
        if plain:
            problems.append(
                f"{path}: mixes matcher keys with plain fields {plain}; put object fields under $fields"
            )
            return
    if is_matcher(spec):
        if "$ref" in spec:
            problems.append(f"{path}: $ref {spec['$ref']!r} was not resolved (load the contract from its file)")
            return
        unknown = sorted(set(spec) - MATCHER_KEYS)
        if unknown:
            problems.append(f"{path}: unknown matcher key(s) {unknown}")
        if "$type" in spec and spec["$type"] not in TYPES:
            problems.append(f"{path}: unknown $type {spec['$type']!r} (use one of {sorted(TYPES)})")
        if "$format" in spec and spec["$format"] not in FORMATS:
            problems.append(f"{path}: unknown $format {spec['$format']!r} (use one of {sorted(FORMATS)})")
        regex_ok = True
        if "$regex" in spec:
            try:
                re.compile(spec["$regex"])
            except (re.error, TypeError) as exc:
                regex_ok = False
                problems.append(f"{path}: invalid $regex: {exc}")
        if "$enum" in spec and (not isinstance(spec["$enum"], list) or not spec["$enum"]):
            problems.append(f"{path}: $enum must be a non-empty list")
        if "$oneOf" in spec:
            if not isinstance(spec["$oneOf"], list) or not spec["$oneOf"]:
                problems.append(f"{path}: $oneOf must be a non-empty list")
            else:
                for index, variant in enumerate(spec["$oneOf"]):
                    _lint(variant, f"{path}.$oneOf[{index}]", problems)
        if "$eachLike" in spec:
            _lint(spec["$eachLike"], f"{path}[*]", problems)
        if "$fields" in spec:
            if not isinstance(spec["$fields"], dict):
                problems.append(f"{path}: $fields must be an object mapping field names to specs")
            else:
                for key, sub in spec["$fields"].items():
                    _lint(sub, child_path(path, key), problems)
        if "$example" in spec and regex_ok:
            for m in problems_with_example(spec):
                problems.append(f"{path}: $example breaks its own rules: {m}")
        if (
            inferred_type(spec) == "string"
            and "$regex" in spec
            and "$example" not in spec
            and regex_ok
            and example_for_regex(spec["$regex"]) is None
        ):
            problems.append(f"{path}: add an $example for this $regex (no matching value could be generated)")
        return
    if isinstance(spec, dict):
        for key, sub in spec.items():
            _lint(sub, child_path(path, key), problems)
    elif isinstance(spec, list):
        for index, sub in enumerate(spec):
            _lint(sub, child_path(path, index), problems)


def problems_with_example(spec: dict[str, Any]) -> list[str]:
    check = {k: v for k, v in spec.items() if k not in ("$example", "$optional")}
    if not check or check.keys() <= {"$description"}:
        return []
    return [str(m) for m in match(check, spec["$example"])]


# ---------------------------------------------------------------------------
# Inference from samples (used by the traffic recorder)
# ---------------------------------------------------------------------------


def infer_spec(samples: list[Any]) -> Any:
    """Infer a spec from observed values.

    Fields absent from some samples become ``$optional``; nulls make a spec
    ``$nullable``; strings that always look like a uuid / date-time / email get a
    ``$format``. Mixed non-null types become ``$oneOf``.
    """
    present = [s for s in samples if s is not MISSING]
    non_null = [s for s in present if s is not None]
    nullable = len(non_null) < len(present)
    if not non_null:
        return {"$type": "null"} if present else {"$type": "any"}
    kinds = {json_type(s) if json_type(s) != "integer" else "number" for s in non_null}
    if len(kinds) > 1:
        groups: dict[str, list[Any]] = {}
        for s in non_null:
            groups.setdefault(json_type(s), []).append(s)
        spec: dict[str, Any] = {"$oneOf": [_as_matcher(infer_spec(g)) for g in groups.values()]}
        if nullable:
            spec["$nullable"] = True
        return spec
    kind = kinds.pop()
    if kind == "object":
        keys: list[str] = []
        for s in non_null:
            for k in s:
                if k not in keys:
                    keys.append(k)
        fields: dict[str, Any] = {}
        for key in keys:
            values = [s.get(key, MISSING) for s in non_null]
            sub = infer_spec(values)
            if any(v is MISSING for v in values):
                sub = _as_matcher(sub)
                sub["$optional"] = True
            fields[key] = sub
        if nullable:
            return {"$fields": fields, "$nullable": True}
        if any(isinstance(k, str) and k.startswith("$") for k in fields):
            return {"$fields": fields}  # keys like "$schema" must not be read as matchers
        return fields
    if kind == "array":
        items = [item for s in non_null for item in s]
        spec = {"$eachLike": infer_spec(items) if items else {"$type": "any"}}
        if any(len(s) == 0 for s in non_null):
            spec["$minItems"] = 0
    elif kind == "number":
        all_int = all(json_type(s) == "integer" for s in non_null)
        spec = {"$type": "integer" if all_int else "number", "$example": non_null[0]}
    elif kind == "string":
        spec = {"$type": "string", "$example": non_null[0]}
        for fmt in ("uuid", "date-time", "date", "email", "uri"):
            if fmt == "uri" and not all("://" in s for s in non_null):
                continue
            if all(check_format(fmt, s) for s in non_null):
                spec = {"$format": fmt, "$example": non_null[0]}
                break
    elif kind == "boolean":
        spec = {"$type": "boolean", "$example": non_null[0]}
    else:
        spec = {"$type": "any"}
    if nullable:
        spec["$nullable"] = True
    return spec


def _as_matcher(spec: Any) -> dict[str, Any]:
    if is_matcher(spec):
        return dict(spec)
    if isinstance(spec, dict):
        return {"$fields": spec}
    return {"$equals": spec}


def walk_fields(spec: Any, path: str = "$") -> list[tuple[str, Any]]:
    """Every (json-path, spec) pair a spec mentions, used for consumer impact analysis.

    Array items are reported as ``path[*]``.
    """
    found: list[tuple[str, Any]] = [(path, spec)]
    if is_matcher(spec):
        if "$fields" in spec:
            for key, sub in spec["$fields"].items():
                found += walk_fields(sub, child_path(path, key))
        if "$eachLike" in spec:
            found += walk_fields(spec["$eachLike"], f"{path}[*]")
        if "$like" in spec:
            found += walk_fields(spec["$like"], path)[1:]
        if "$oneOf" in spec:
            for variant in spec["$oneOf"]:
                found += walk_fields(variant, path)[1:]
    elif isinstance(spec, dict):
        for key, sub in spec.items():
            found += walk_fields(sub, child_path(path, key))
    elif isinstance(spec, list):
        if spec and all(not isinstance(x, (dict, list)) for x in spec):
            return found
        for sub in spec:
            found += walk_fields(sub, f"{path}[*]")
    return found
