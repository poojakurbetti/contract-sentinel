"""Tests for the matcher engine (contractsentinel.matchers)."""

from __future__ import annotations

import json

import pytest

from contractsentinel import matchers
from contractsentinel.matchers import (
    MISSING,
    MatchOptions,
    Mismatch,
    check_format,
    child_path,
    describe,
    example_of,
    infer_spec,
    inferred_type,
    is_matcher,
    is_nullable,
    is_optional,
    json_type,
    lint,
    match,
    matches,
    type_matches,
    walk_fields,
)


def rules(spec, actual, **kwargs):
    return [(m.path, m.rule) for m in match(spec, actual, **kwargs)]


# ---------------------------------------------------------------------------
# Basics
# ---------------------------------------------------------------------------


def test_missing_sentinel():
    assert MISSING is type(MISSING)()
    assert not MISSING and repr(MISSING) == "<missing>"
    assert MISSING is not None


def test_mismatch_str_and_dict():
    m = Mismatch("$.a", "value differs", "1", 2, "equals")
    assert str(m) == "$.a: value differs (expected 1, got 2)"
    assert m.to_dict() == {"path": "$.a", "message": "value differs", "expected": "1", "actual": 2, "rule": "equals"}
    assert str(Mismatch("$", "boom")) == "$: boom"
    assert str(Mismatch("$.b", "required field is missing", "string", MISSING)) == "$.b: required field is missing (expected string)"
    assert Mismatch("$", "x", actual=MISSING).to_dict()["actual"] == "<missing>"
    long = Mismatch("$", "x", actual={"k": "v" * 200}).to_dict()["actual"]
    assert len(long) == 80 and long.endswith("…")
    assert Mismatch("$", "x", actual="s" * 100).to_dict()["actual"].endswith("…")


def test_predicates():
    assert is_matcher({"$type": "string"}) and not is_matcher({}) and not is_matcher({"a": 1}) and not is_matcher("x")
    assert not is_matcher({"$type": "string", "a": 1})
    assert is_optional({"$optional": True}) and not is_optional({"$optional": False}) and not is_optional({"a": 1})
    assert is_nullable({"$nullable": True}) and not is_nullable({"$type": "null"})


@pytest.mark.parametrize(
    "value, expected",
    [(None, "null"), (True, "boolean"), (1, "integer"), (1.5, "number"), ("s", "string"), ([], "array"),
     ({}, "object"), ((1,), "tuple")],
)
def test_json_type(value, expected):
    assert json_type(value) == expected


def test_type_matches():
    assert type_matches("any", None)
    assert type_matches("number", 1) and type_matches("number", 1.5)
    assert type_matches("integer", 2.0) and not type_matches("integer", 2.5)
    assert not type_matches("integer", True) and not type_matches("string", 1)


@pytest.mark.parametrize(
    "spec, expected",
    [
        ({"$type": "boolean"}, "boolean"),
        ({"$equals": [1]}, "array"),
        ({"$regex": "a"}, "string"),
        ({"$maxLength": 3}, "string"),
        ({"$eachLike": 1}, "array"),
        ({"$maxItems": 1}, "array"),
        ({"$fields": {}}, "object"),
        ({"$like": 5}, "integer"),
        ({"$min": 0}, "number"),
        ({"$enum": [1]}, None),
        ({"$oneOf": [1]}, None),
        ({"$example": "x"}, "string"),
        ({"$example": None}, None),
        ({"$optional": True}, None),
    ],
)
def test_inferred_type(spec, expected):
    assert inferred_type(spec) == expected


@pytest.mark.parametrize(
    "fmt, good, bad",
    [
        ("uuid", "3fa85f64-5717-4562-b3fc-2c963f66afa6", "3fa85f6457174562b3fc2c963f66afa6"),
        ("date-time", "2026-01-01T09:00:00Z", "2026-01-01"),
        ("date", "2026-01-01", "2026-13-01"),
        ("time", "09:00:00Z", "25:00"),
        ("email", "a@b.co", "not an email"),
        ("uri", "https://example.com/x", "plain"),
        ("ipv4", "192.0.2.1", "300.1.1.1"),
        ("ipv6", "2001:db8::1", "2001:::1"),
    ],
)
def test_check_format(fmt, good, bad):
    assert check_format(fmt, good)
    assert not check_format(fmt, bad)


def test_check_format_unknown_and_lowercase_z():
    assert not check_format("color", "red")
    assert check_format("date-time", "2026-01-01t09:00:00z")
    assert not check_format("date-time", "not a date T")


def test_check_format_uri_rejects_text_with_spaces():
    assert not check_format("uri", "Note: hello world")


def test_describe():
    assert describe({"a": 1}) == "object"
    assert describe([1, 2]) == "array of 2 item(s)"
    assert describe("x") == '"x"'
    assert describe({"$equals": 5}) == "5"
    assert describe({"$oneOf": [{"$type": "string"}, 1]}) == "one of: string | 1"
    assert describe({"$like": {"a": 1}}) == 'like {"a": 1}'
    assert describe({"$type": "string", "$format": "email", "$regex": ".+", "$minLength": 1, "$maxLength": 9}) == (
        "string in email format matching /.+/ length >= 1 length <= 9"
    )
    assert describe({"$type": "integer", "$min": 0, "$max": 9, "$nullable": True}) == "integer >= 0 <= 9 or null"
    assert describe({"$enum": ["a"]}) == 'one of ["a"]'
    assert describe({"$eachLike": {"$type": "integer"}, "$minItems": 2, "$maxItems": 3}) == (
        "array each item integer at least 2 item(s) at most 3 item(s)"
    )
    assert describe({"$optional": True}) == "any value"


def test_child_path():
    assert child_path("$", 0) == "$[0]"
    assert child_path("$", "name") == "$.name"
    assert child_path("$", "x-y_z") == "$.x-y_z"
    assert child_path("$", "a b") == '$["a b"]'
    assert child_path("$", "1st") == '$["1st"]'


# ---------------------------------------------------------------------------
# Literal matching
# ---------------------------------------------------------------------------


def test_literals():
    assert match("lamp", "lamp") == [] and match(1, 1.0) == [] and match(None, None) == []
    assert rules(1, True) == [("$", "equals")]  # True is not 1
    assert rules("a", "b") == [("$", "equals")]
    assert rules("a", MISSING) == [("$", "required")]
    assert matches(True, True) and not matches(True, 1)


def test_literal_arrays():
    assert match([1, "a"], [1, "a"]) == []
    assert rules([1, 2], "x") == [("$", "type")]
    assert rules([1, 2], [1]) == [("$", "length")]
    assert rules([1, 2], [1, 3, 4]) == [("$", "length"), ("$[1]", "equals")]


def test_literal_objects_optional_and_strict():
    spec = {"id": {"$type": "integer"}, "nick": {"$type": "string", "$optional": True}}
    assert match(spec, {"id": 1}) == []
    assert match(spec, {"id": 1, "extra": True}) == []
    assert rules(spec, {"id": 1, "extra": True}, options=MatchOptions(strict=True)) == [("$.extra", "strict")]
    assert rules(spec, {}) == [("$.id", "required")]
    assert rules(spec, [1]) == [("$", "type")]
    assert rules(spec, {"id": 1, "nick": None}) == [("$.nick", "nullable")]


def test_nested_paths_are_precise():
    spec = {"items": {"$eachLike": {"price": {"$type": "number", "$min": 0}}}}
    found = match(spec, {"items": [{"price": 1}, {"price": -2}, {}]})
    assert [(m.path, m.rule) for m in found] == [("$.items[1].price", "min"), ("$.items[2].price", "required")]
    assert found[0].expected == ">= 0" and found[0].actual == -2


# ---------------------------------------------------------------------------
# Matchers
# ---------------------------------------------------------------------------


def test_type_matcher():
    assert match({"$type": "integer"}, 3) == []
    assert rules({"$type": "integer"}, "3") == [("$", "type")]
    assert match({"$type": "any"}, {"x": 1}) == []
    assert rules({"$type": "string"}, MISSING) == [("$", "required")]


def test_null_handling():
    assert match({"$type": "string", "$nullable": True}, None) == []
    assert match({"$type": "null"}, None) == []
    assert match({"$type": "any"}, None) == []
    assert match({"$equals": None}, None) == []
    assert match({"$like": None}, None) == [] and match({"$like": None}, {"a": 1}) == []
    assert match({"$example": None}, None) == []
    assert match({"$enum": ["a", None]}, None) == []
    assert match({"$oneOf": [{"$type": "string"}, {"$type": "null"}]}, None) == []
    found = match({"$type": "string"}, None)
    assert [(m.rule, m.message) for m in found] == [("nullable", "value is null")]


def test_equals_matcher():
    assert match({"$equals": {"$type": "literal"}}, {"$type": "literal"}) == []
    assert rules({"$equals": 1}, 2) == [("$", "equals")]


def test_one_of_matcher():
    spec = {"$oneOf": [{"$type": "integer"}, {"$regex": "^[a-z]+$", "$example": "abc"}]}
    assert match(spec, 4) == [] and match(spec, "abc") == []
    found = match(spec, "ABC")
    assert found[0].rule == "oneOf" and "matches none of the allowed shapes" in found[0].message
    assert "[1] wrong type" in found[0].message and "[2] string does not match" in found[0].message


def test_enum_regex_format_and_lengths():
    assert rules({"$enum": ["EUR", "USD"]}, "GBP") == [("$", "enum")]
    assert rules({"$regex": r"\d+"}, "12a") == [("$", "regex")]
    assert match({"$regex": r"\d+"}, "123") == []  # full match
    assert rules({"$format": "email"}, "nope") == [("$", "format")]
    assert rules({"$minLength": 3}, "ab") == [("$", "minLength")]
    assert rules({"$maxLength": 3}, "abcd") == [("$", "maxLength")]
    assert rules({"$regex": "a"}, 5) == [("$", "type")]


def test_numeric_bounds():
    assert match({"$min": 0, "$max": 10}, 10) == []
    assert rules({"$min": 0}, -1) == [("$", "min")]
    assert rules({"$max": 10}, 10.5) == [("$", "max")]
    assert rules({"$min": 0}, True) == [("$", "type")]


def test_arrays():
    assert match({"$eachLike": {"$type": "integer"}}, [1, 2]) == []
    assert rules({"$eachLike": {"$type": "integer"}}, []) == [("$", "minItems")]  # never passes unverified
    assert match({"$eachLike": {"$type": "integer"}, "$minItems": 0}, []) == []
    assert rules({"$eachLike": 1, "$maxItems": 1}, [1, 1]) == [("$", "maxItems")]
    assert rules({"$minItems": 2}, [1]) == [("$", "minItems")]
    assert rules({"$eachLike": {"$type": "integer"}}, [1, "2"]) == [("$[1]", "type")]


def test_fields_and_strict():
    spec = {"$fields": {"id": {"$type": "integer"}}, "$nullable": True, "$optional": True}
    assert match(spec, None) == [] and match(spec, {"id": 1, "x": 2}) == []
    assert rules({"$fields": {"id": 1}, "$strict": True}, {"id": 1, "x": 2}) == [("$.x", "strict")]
    assert match({"$fields": {"id": 1}, "$strict": False}, {"id": 1, "x": 2}, options=MatchOptions(strict=True)) == []
    assert rules({"$fields": {"id": 1}}, "x") == [("$", "type")]


def test_fields_keys_are_always_literal():
    spec = {"$fields": {"$schema": {"$type": "string"}, "$oid": {"$format": "uuid"}}}
    value = {"$schema": "https://x", "$oid": "3fa85f64-5717-4562-b3fc-2c963f66afa6"}
    assert match(spec, value) == []
    assert rules(spec, {"$schema": 1}) == [('$["$schema"]', "type"), ('$["$oid"]', "required")]
    assert example_of(spec) == {"$schema": "example", "$oid": "3fa85f64-5717-4562-b3fc-2c963f66afa6"}


def test_like_matches_by_type_recursively():
    spec = {"$like": {"id": 1, "name": "x", "tags": ["a"], "meta": {"ok": True}, "any": None}}
    assert match(spec, {"id": 99, "name": "y", "tags": ["b", "c"], "meta": {"ok": False}, "any": [1], "extra": 1}) == []
    found = rules(spec, {"id": "1", "name": 2, "tags": "a", "meta": [], "any": 1})
    assert found == [("$.id", "type"), ("$.name", "type"), ("$.tags", "type"), ("$.meta", "type")]
    assert rules({"$like": {"id": 1}}, {}) == [("$.id", "required")]
    assert rules({"$like": ["a"]}, []) == [("$", "minItems")]
    assert match({"$like": []}, []) == [] and rules({"$like": []}, {}) == [("$", "type")]
    assert rules({"$like": True}, 1) == [("$", "type")]
    assert match({"$like": 1}, 2.5) == []  # integer examples accept any number


def test_like_treats_unknown_dollar_keys_as_plain_json():
    spec = {"$like": {"doc": {"$schema": "x"}}}
    assert match(spec, {"doc": {"$schema": "y"}}) == []
    assert rules(spec, {"doc": {"$schema": 1}}) == [('$.doc["$schema"]', "type")]
    assert example_of({"$like": {"id": {"$type": "integer", "$min": 1}, "doc": {"$schema": "x"}}}) == {
        "id": 1,
        "doc": {"$schema": "x"},
    }


def test_like_with_nested_known_matchers():
    spec = {"$like": {"id": {"$type": "integer", "$min": 1}}}
    assert match(spec, {"id": 5}) == []
    assert rules(spec, {"id": 0}) == [("$.id", "min")]


def test_like_with_mixed_type_array_example():
    spec = {"$like": [1, "a", None]}
    assert match(spec, [5, "b", None, 7]) == []
    found = match(spec, [True])
    assert found[0].rule == "type" and "none of the example items" in found[0].message
    assert rules({"$like": [1]}, [None]) == [("$[0]", "type")]  # nulls only when the example has one
    assert match({"$like": [None]}, [1, "x"]) == []


def test_like_strict_key():
    assert rules({"$like": {"a": 1}, "$strict": True}, {"a": 2, "b": 3}) == [("$.b", "strict")]


def test_like_respects_optional_fields():
    assert match({"$like": {"a": {"$type": "string", "$optional": True}, "b": 1}}, {"b": 2}) == []


def test_strict_option_applies_inside_like():
    assert rules({"$like": {"a": 1}}, {"a": 1, "b": 2}, options=MatchOptions(strict=True)) == [("$.b", "strict")]


def test_max_mismatches():
    found = match({"$eachLike": {"$type": "integer"}}, ["x"] * 20, options=MatchOptions(max_mismatches=3))
    assert len(found) == 3


# ---------------------------------------------------------------------------
# Examples
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spec, expected",
    [
        ({"$type": "integer", "$example": 7}, 7),
        ({"$equals": "x"}, "x"),
        ({"$like": {"a": {"$type": "integer", "$example": 3}}}, {"a": 3}),
        ({"$oneOf": [{"$type": "boolean"}, 1]}, True),
        ({"$enum": ["b", "c"]}, "b"),
        ({"$eachLike": {"$type": "integer"}, "$minItems": 2}, [1, 1]),
        ({"$eachLike": 5, "$minItems": 0}, [5]),
        ({"$fields": {"a": 1}}, {"a": 1}),
        ({"$nullable": True}, None),
        ({"$format": "date"}, "2026-01-01"),
        ({"$format": "unknown"}, ""),
        ({"$type": "string", "$minLength": 10}, "examplexxx"),
        ({"$type": "string", "$maxLength": 3}, "exa"),
        ({"$type": "integer", "$min": 5}, 5),
        ({"$type": "number"}, 1.0),
        ({"$type": "boolean"}, True),
        ({"$type": "object"}, {}),
        ({"$type": "array"}, []),
        ({"$type": "null"}, None),
        ({"$type": "any"}, None),
        ([1, {"$type": "integer"}], [1, 1]),
        ("lit", "lit"),
    ],
)
def test_example_of(spec, expected):
    assert example_of(spec) == expected


def test_example_of_optional_fields():
    spec = {"a": 1, "b": {"$type": "string", "$optional": True}, "c": {"$type": "string", "$optional": True, "$example": "c"}}
    assert example_of(spec) == {"a": 1, "c": "c"}
    assert example_of(spec, include_optional=False) == {"a": 1}


def test_example_of_respects_max():
    spec = {"$type": "integer", "$max": 0}
    assert match(spec, example_of(spec)) == []


# ---------------------------------------------------------------------------
# Lint
# ---------------------------------------------------------------------------


def test_lint_clean_spec():
    spec = {"id": {"$type": "integer", "$example": 1}, "tags": {"$eachLike": {"$regex": "[a-z]+", "$example": "a"}}}
    assert lint(spec) == []


@pytest.mark.parametrize(
    "spec, fragment",
    [
        ({"$type": "string", "name": 1}, "mixes matcher keys with plain fields ['name']"),
        ({"$tpye": "string"}, "unknown matcher key(s) ['$tpye']"),
        ({"$type": "text"}, "unknown $type 'text'"),
        ({"$format": "colour"}, "unknown $format 'colour'"),
        ({"$regex": "("}, "invalid $regex"),
        ({"$enum": []}, "$enum must be a non-empty list"),
        ({"$oneOf": "x"}, "$oneOf must be a non-empty list"),
        ({"$oneOf": [{"$type": "nope"}]}, "$.$oneOf[0]: unknown $type"),
        ({"$eachLike": {"$type": "nope"}}, "$[*]: unknown $type"),
        ({"$fields": [1]}, "$fields must be an object"),
        ({"$fields": {"a": {"$type": "nope"}}}, "$.a: unknown $type"),
        ({"$type": "integer", "$example": "x"}, "$example breaks its own rules"),
        ({"$regex": "(a)\\1"}, "add an $example for this $regex"),
        ({"a": [{"$type": "nope"}]}, "$.a[0]: unknown $type"),
    ],
)
def test_lint_problems(spec, fragment):
    problems = lint(spec)
    assert any(fragment in p for p in problems), problems


def test_lint_invalid_regex_with_example_does_not_crash():
    assert any("invalid $regex" in p for p in lint({"$regex": "(", "$example": "("}))


def test_match_with_invalid_regex_does_not_crash():
    assert match({"$regex": "("}, "x")[0].rule == "regex"


def test_lint_example_rules_ignore_optional_and_description():
    assert lint({"$type": "integer", "$optional": True, "$example": 3}) == []
    assert lint({"$description": "free text", "$example": 3}) == []
    assert matchers.problems_with_example({"$example": 1}) == []


# ---------------------------------------------------------------------------
# Inference
# ---------------------------------------------------------------------------


def test_infer_scalars_and_formats():
    assert infer_spec([]) == {"$type": "any"}
    assert infer_spec([None, None]) == {"$type": "null"}
    assert infer_spec([1, 2]) == {"$type": "integer", "$example": 1}
    assert infer_spec([1, 2.5]) == {"$type": "number", "$example": 1}
    assert infer_spec([True]) == {"$type": "boolean", "$example": True}
    assert infer_spec(["a", None]) == {"$type": "string", "$example": "a", "$nullable": True}
    assert infer_spec(["3fa85f64-5717-4562-b3fc-2c963f66afa6"])["$format"] == "uuid"
    assert infer_spec(["2026-01-01T00:00:00Z"])["$format"] == "date-time"
    assert infer_spec(["2026-01-01"])["$format"] == "date"
    assert infer_spec(["a@b.co"])["$format"] == "email"
    assert infer_spec(["https://x.example"])["$format"] == "uri"


def test_infer_objects_optional_nullable_and_mixed():
    spec = infer_spec([{"id": 1, "nick": "a", "d": None}, {"id": 2, "d": 0.5}])
    assert spec["id"] == {"$type": "integer", "$example": 1}
    assert spec["nick"] == {"$type": "string", "$example": "a", "$optional": True}
    assert spec["d"] == {"$type": "number", "$example": 0.5, "$nullable": True}
    nested = infer_spec([{"o": {"a": 1}}, {}])
    assert nested["o"] == {"$fields": {"a": {"$type": "integer", "$example": 1}}, "$optional": True}
    assert infer_spec([{"a": 1}, None]) == {"$fields": {"a": {"$type": "integer", "$example": 1}}, "$nullable": True}
    mixed = infer_spec([1, "a", None])
    assert mixed["$nullable"] is True and len(mixed["$oneOf"]) == 2
    assert infer_spec([{"$schema": "x"}]) == {"$fields": {"$schema": {"$type": "string", "$example": "x"}}}


def test_infer_arrays():
    assert infer_spec([[1], []]) == {"$eachLike": {"$type": "integer", "$example": 1}, "$minItems": 0}
    assert infer_spec([[]]) == {"$eachLike": {"$type": "any"}, "$minItems": 0}


def test_inferred_spec_accepts_samples():
    samples = [{"id": 1, "tags": ["a"], "price": None}, {"id": 2, "tags": [], "price": 3.5, "x": {"y": True}}]
    spec = infer_spec(samples)
    for sample in samples:
        assert match(spec, sample) == []
    json.dumps(spec)


# ---------------------------------------------------------------------------
# walk_fields
# ---------------------------------------------------------------------------


def test_walk_fields():
    spec = {
        "id": {"$type": "integer"},
        "items": {"$eachLike": {"sku": "x"}},
        "meta": {"$fields": {"a": 1}},
        "like": {"$like": {"b": 1}},
        "either": {"$oneOf": [{"c": 1}, {"d": 2}]},
        "tags": ["a", "b"],
        "rows": [{"e": 1}],
    }
    paths = [p for p, _ in walk_fields(spec)]
    for expected in ["$", "$.id", "$.items", "$.items[*]", "$.items[*].sku", "$.meta.a", "$.like.b",
                     "$.either.c", "$.either.d", "$.tags", "$.rows[*].e"]:
        assert expected in paths
    assert "$.tags[*]" not in paths
