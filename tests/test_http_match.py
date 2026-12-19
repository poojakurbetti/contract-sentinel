"""Tests for request/response matching (contractsentinel.http_match)."""

from __future__ import annotations

import httpx
import pytest

from contractsentinel.contract import HttpRequest, HttpResponse
from contractsentinel.http_match import (
    is_json_content_type,
    match_body,
    match_headers,
    match_query,
    match_request,
    match_response,
    media_type,
    normalise_headers,
    parse_body,
)
from contractsentinel.matchers import MISSING


def req(**kwargs):
    defaults = {"method": "GET", "path": "/products"}
    defaults.update(kwargs)
    return HttpRequest(**defaults)


def match(expected, *, method="GET", path="/products", query=None, headers=None, body=MISSING):
    return match_request(expected, method=method, path=path, query=query or {}, headers=headers or {}, body=body)


def paths(mismatches):
    return [m.path for m in mismatches]


# -- parse_body / headers ------------------------------------------------------


@pytest.mark.parametrize(
    "raw, content_type, expected",
    [
        (b"", "application/json", MISSING),
        (b"", None, MISSING),
        (b'{"a": 1}', "application/json", {"a": 1}),
        (b'{"a": 1}', "application/problem+json; charset=utf-8", {"a": 1}),
        (b'{"a": 1}', None, {"a": 1}),
        (b"[1, 2]", "text/plain", [1, 2]),
        (b"hello", "text/plain", "hello"),
        (b"{not json", "application/json", "{not json"),
        (b"   ", None, "   "),
        ("caf\u00e9".encode(), "text/plain", "caf\u00e9"),
        (b"\xff\xfe broken", "text/plain", "\ufffd\ufffd broken"),
    ],
)
def test_parse_body(raw, content_type, expected):
    assert parse_body(raw, content_type) == expected or parse_body(raw, content_type) is expected


def test_media_type_and_json_detection():
    assert media_type("Application/JSON; charset=utf-8") == "application/json"
    assert media_type(None) == ""
    assert is_json_content_type("application/vnd.api+json")
    assert is_json_content_type("text/json")
    assert not is_json_content_type("text/html")
    assert not is_json_content_type(None)


def test_normalise_headers_lowercases_and_joins_repeats():
    assert normalise_headers({"Content-Type": "a", "X-Y": "b"}) == {"content-type": "a", "x-y": "b"}
    assert normalise_headers([("Set-Cookie", "a=1"), ("set-cookie", "b=2")]) == {"set-cookie": "a=1, b=2"}
    httpx_headers = httpx.Headers([("X-A", "1"), ("x-a", "2")])
    assert normalise_headers(httpx_headers) == {"x-a": "1, 2"}


# -- method and path -----------------------------------------------------------


def test_exact_request_matches():
    assert match(req()) == []


def test_method_is_case_insensitive_but_exact():
    assert match(req(method="get")) == []
    found = match(req(), method="POST")
    assert paths(found) == ["$.method"]
    assert found[0].expected == "GET" and found[0].actual == "POST"


def test_literal_path_must_be_equal():
    found = match(req(), path="/products/")
    assert paths(found) == ["$.path"]
    assert "path differs" in found[0].message


def test_matcher_path():
    expected = req(path={"$regex": r"^/products/\d+$", "$example": "/products/1"})
    assert match(expected, path="/products/42") == []
    found = match(expected, path="/products/abc")
    assert paths(found) == ["$.path"] and found[0].rule == "regex"


# -- query ---------------------------------------------------------------------


def test_query_literal_and_matchers():
    expected = req(query={"category": "lamps", "page": {"$type": "integer", "$min": 1, "$example": 1}})
    assert match(expected, query={"category": ["lamps"], "page": ["3"]}) == []
    found = match(expected, query={"category": ["desks"], "page": ["0"]})
    assert paths(found) == ["$.query.category", "$.query.page"]
    assert found[0].expected == '"lamps"' and found[0].actual == "desks"
    assert found[1].rule == "min"


def test_query_missing_and_unexpected():
    expected = req(query={"category": "lamps"})
    found = match(expected, query={"other": ["1"]})
    assert [(m.path, m.rule) for m in found] == [("$.query.category", "required"), ("$.query.other", "unexpected")]
    assert "required query parameter is missing" in found[0].message
    assert "does not list" in found[1].message


def test_query_optional_parameter_may_be_absent():
    expected = req(query={"page": {"$regex": r"\d+", "$example": "1", "$optional": True}})
    assert match(expected) == []
    assert match(expected, query={"page": ["2"]}) == []
    assert paths(match(expected, query={"page": ["x"]})) == ["$.query.page"]


def test_query_values_compared_as_strings():
    expected = req(query={"page": 2, "active": True, "empty": None})
    assert match(expected, query={"page": ["2"], "active": ["true"], "empty": [""]}) == []
    assert paths(match(expected, query={"page": ["2.0"], "active": ["True"], "empty": [""]})) == [
        "$.query.page",
        "$.query.active",
    ]


def test_query_accepts_plain_string_values():
    assert match_query({"a": "1"}, {"a": "1"}) == []


def test_query_repeated_parameter_literal_list():
    expected = req(query={"tag": ["a", "b"]})
    assert match(expected, query={"tag": ["a", "b"]}) == []
    found = match(expected, query={"tag": ["a"]})
    assert [m.rule for m in found] == ["length"]
    assert "appears 1 time(s), expected 2" in found[0].message
    found = match(expected, query={"tag": ["a", "c"]})
    assert paths(found) == ["$.query.tag[1]"]


def test_query_repeated_parameter_with_eachlike_matcher():
    expected = req(query={"id": {"$eachLike": {"$type": "integer"}, "$minItems": 2}})
    assert match(expected, query={"id": ["1", "2"]}) == []
    found = match(expected, query={"id": ["1", "x"]})
    assert paths(found) == ["$.query.id[1]"]
    assert [m.rule for m in match(expected, query={"id": ["1"]})] == ["minItems"]


def test_query_unexpected_repeat_of_single_parameter():
    found = match(req(query={"page": "1"}), query={"page": ["1", "2"]})
    assert [m.rule for m in found] == ["single"] and found[0].actual == ["1", "2"]


def test_query_coercion_for_number_boolean_enum_and_oneof():
    expected = req(
        query={
            "price": {"$type": "number", "$max": 10},
            "flag": {"$type": "boolean"},
            "size": {"$enum": [1, 2, 3]},
            "mixed": {"$oneOf": [{"$type": "integer"}, {"$type": "null"}]},
            "word": {"$enum": ["a", 1]},
            "other": {"$type": "any"},
        }
    )
    good = {"price": ["9.5"], "flag": ["false"], "size": ["2"], "mixed": ["7"], "word": ["a"], "other": ["x"]}
    assert match(expected, query=good) == []
    bad = {"price": ["99"], "flag": ["maybe"], "size": ["9"], "mixed": ["x"], "word": ["b"], "other": ["x"]}
    assert paths(match(expected, query=bad)) == [
        "$.query.price",
        "$.query.flag",
        "$.query.size",
        "$.query.mixed",
        "$.query.word",
    ]
    assert match(req(query={"n": {"$type": "integer"}}), query={"n": ["abc"]})[0].rule == "type"
    assert match(req(query={"n": {"$type": "number"}}), query={"n": ["1e2"]}) == []


def test_query_object_literal_is_a_contract_error():
    found = match(req(query={"bad": {"a": 1}}), query={"bad": ["x"]})
    assert found[0].rule == "contract"


# -- headers -------------------------------------------------------------------


def test_header_names_case_insensitive_and_only_listed_checked():
    expected = req(headers={"X-Api-Version": "2"})
    assert match(expected, headers={"x-api-version": "2", "x-extra": "ignored"}) == []
    found = match(expected, headers={"X-API-VERSION": "3"})
    assert paths(found) == ["$.headers.X-Api-Version"]


def test_header_missing_and_optional():
    found = match(req(headers={"Authorization": {"$regex": "Bearer .+", "$example": "Bearer t"}}))
    assert [(m.path, m.rule) for m in found] == [("$.headers.Authorization", "required")]
    assert "required header is missing" in found[0].message
    assert match(req(headers={"X-Trace": {"$type": "string", "$optional": True}})) == []


def test_content_type_and_accept_compare_media_types_only():
    expected = req(headers={"Content-Type": "application/json", "Accept": "application/json"})
    ok = {"content-type": "application/json; charset=utf-8", "accept": "Application/JSON"}
    assert match(expected, headers=ok) == []
    found = match(expected, headers={"content-type": "text/plain", "accept": "application/json"})
    assert [(m.path, m.rule) for m in found] == [("$.headers.Content-Type", "mediaType")]


def test_header_matcher_applies_to_content_type_too():
    expected = req(headers={"Content-Type": {"$regex": "application/.*json.*", "$example": "application/json"}})
    assert match(expected, headers={"content-type": "application/hal+json"}) == []


def test_match_headers_standalone_with_custom_path():
    assert paths(match_headers({"A": "1"}, {}, path="$.metadata")) == ["$.metadata.A"]


# -- body ----------------------------------------------------------------------


def test_body_skipped_when_contract_has_none():
    assert match(req(), body={"anything": True}) == []


def test_body_matched_with_matchers():
    expected = req(method="POST", body={"name": {"$type": "string"}, "price": {"$type": "number", "$min": 0}})
    assert match(expected, method="POST", body={"name": "Lamp", "price": 3, "extra": 1}) == []
    found = match(expected, method="POST", body={"name": 1, "price": -1})
    assert paths(found) == ["$.body.name", "$.body.price"]


def test_empty_and_non_json_bodies_have_clear_messages():
    expected = req(method="POST", body={"name": {"$type": "string"}})
    found = match(expected, method="POST")
    assert found[0].path == "$.body" and found[0].message == "body is empty"
    found = match(expected, method="POST", body="<html>oops</html>")
    assert found[0].rule == "json" and "not JSON" in found[0].message
    assert match_body({"$eachLike": {"$type": "integer"}}, "text")[0].rule == "json"


def test_optional_body_may_be_absent_and_text_body_matches():
    assert match_body({"$type": "object", "$optional": True}, MISSING) == []
    assert match_body("plain text", "plain text") == []
    assert match_body(MISSING, "whatever") == []


# -- responses -----------------------------------------------------------------


def test_match_response_happy_path():
    expected = HttpResponse(status=200, headers={"Content-Type": "application/json"}, body={"id": {"$type": "integer"}})
    assert match_response(expected, status=200, headers={"content-type": "application/json"}, body={"id": 1}) == []


def test_match_response_reports_status_headers_body():
    expected = HttpResponse(status=200, headers={"Content-Type": "application/json"}, body={"id": {"$type": "integer"}})
    found = match_response(expected, status=500, headers={"content-type": "text/html"}, body={"id": "1"})
    assert paths(found) == ["$.status", "$.headers.Content-Type", "$.body.id"]
    assert found[0].expected == "200" and found[0].actual == 500 and found[0].rule == "status"


def test_match_response_strict_rejects_unlisted_fields():
    expected = HttpResponse(status=200, body={"id": 1})
    assert match_response(expected, status=200, headers={}, body={"id": 1, "extra": 2}) == []
    found = match_response(expected, status=200, headers={}, body={"id": 1, "extra": 2}, strict=True)
    assert [(m.path, m.rule) for m in found] == [("$.body.extra", "strict")]


def test_match_response_without_body_expectation():
    assert match_response(HttpResponse(status=204), status=204, headers={}, body=MISSING) == []
