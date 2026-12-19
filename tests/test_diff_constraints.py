"""Diff: stricter or looser validation rules (lengths, ranges, item counts, patterns, formats)."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from contractsentinel.contract import Contract
from contractsentinel.diff import analyse, diff_specs

BASE: dict[str, Any] = {
    "openapi": "3.0.3",
    "info": {"title": "users", "version": "1"},
    "paths": {
        "/users": {
            "post": {
                "operationId": "createUser",
                "parameters": [{"name": "limit", "in": "query", "schema": {"type": "integer", "maximum": 100}}],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/NewUser"}}},
                },
                "responses": {
                    "201": {
                        "description": "created",
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/User"}}},
                    }
                },
            }
        }
    },
    "components": {
        "schemas": {
            "NewUser": {
                "type": "object",
                "required": ["name"],
                "properties": {
                    "name": {"type": "string", "maxLength": 50},
                    "age": {"type": "integer", "minimum": 0},
                    "code": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
                },
            },
            "User": {
                "type": "object",
                "required": ["id", "name"],
                "properties": {
                    "id": {"type": "integer"},
                    "name": {"type": "string", "maxLength": 50},
                    "score": {"type": "number", "minimum": 0, "maximum": 100},
                    "code": {"type": "string", "pattern": "^[A-Z]{3}$"},
                },
            },
        }
    },
}


def changed(**edits: Any) -> dict[str, Any]:
    spec = copy.deepcopy(BASE)
    for dotted, value in edits.items():
        node = spec["components"]["schemas"]
        *parents, last = dotted.split("__")
        for part in parents:
            node = node[part]
        if value is None:
            node.pop(last, None)
        else:
            node[last] = value
    return spec


def cats(changes, severity=None):
    return {(c.category, c.field) for c in changes if severity is None or c.severity == severity}


@pytest.mark.parametrize(
    "edits, expected",
    [
        ({"NewUser__properties__name__maxLength": 20}, ("request-constraint-tightened", "$.name")),
        ({"NewUser__properties__age__minimum": 18}, ("request-constraint-tightened", "$.age")),
        ({"NewUser__properties__code__pattern": "^[0-9]+$"}, ("request-constraint-tightened", "$.code")),
        ({"NewUser__properties__code__format": "uuid"}, ("request-constraint-tightened", "$.code")),
        ({"NewUser__properties__tags__maxItems": 3}, ("request-constraint-tightened", "$.tags")),
        ({"NewUser__properties__tags__uniqueItems": True}, ("request-constraint-tightened", "$.tags")),
        ({"User__properties__name__maxLength": 200}, ("response-constraint-loosened", "$.name")),
        ({"User__properties__name__maxLength": None}, ("response-constraint-loosened", "$.name")),
        ({"User__properties__score__minimum": -100}, ("response-constraint-loosened", "$.score")),
        ({"User__properties__code__pattern": None}, ("response-constraint-loosened", "$.code")),
    ],
)
def test_breaking_rule_changes(edits, expected):
    assert expected in cats(diff_specs(BASE, changed(**edits)), "breaking")


@pytest.mark.parametrize(
    "edits, expected",
    [
        ({"NewUser__properties__name__maxLength": 100}, ("request-constraint-loosened", "$.name")),
        ({"NewUser__properties__age__minimum": None}, ("request-constraint-loosened", "$.age")),
        ({"User__properties__name__maxLength": 20}, ("response-constraint-tightened", "$.name")),
        ({"User__properties__score__maximum": 10}, ("response-constraint-tightened", "$.score")),
    ],
)
def test_compatible_rule_changes(edits, expected):
    changes = diff_specs(BASE, changed(**edits))
    assert expected in cats(changes, "non-breaking")
    assert not cats(changes, "breaking")


def test_parameter_rule_changes():
    spec = copy.deepcopy(BASE)
    spec["paths"]["/users"]["post"]["parameters"][0]["schema"]["maximum"] = 20
    change = [c for c in diff_specs(BASE, spec) if c.category == "parameter-constraint-tightened"]
    assert change and "maximum changed from 100 to 20" in change[0].message


def contract(request_body: dict, response_body: dict, query: dict | None = None) -> Contract:
    request: dict[str, Any] = {"method": "POST", "path": "/users", "body": request_body}
    if query:
        request["query"] = query
    return Contract.from_dict(
        {
            "consumer": "admin-ui",
            "provider": "users",
            "interactions": [
                {"id": "create", "request": request, "response": {"status": 201, "body": response_body}}
            ],
        }
    )


@pytest.mark.parametrize(
    "consumer_name_spec, affected",
    [
        ({"$type": "string", "$example": "Ann"}, True),  # the consumer may send any length
        ({"$type": "string", "$maxLength": 20, "$example": "Ann"}, False),  # its own rule already fits
        ("Ann", False),  # a fixed short value passes the new rule
        ("A" * 30, True),  # a fixed long value does not
    ],
)
def test_request_tightening_impact_uses_the_consumers_own_rules(consumer_name_spec, affected):
    new = changed(NewUser__properties__name__maxLength=20)
    report = analyse(BASE, new, [contract({"name": consumer_name_spec}, {"id": {"$type": "integer"}})])
    blocking = [i for i in report.blocking if i.change.category == "request-constraint-tightened"]
    assert bool(blocking) is affected


@pytest.mark.parametrize(
    "consumer_spec, affected",
    [
        ({"$type": "string", "$maxLength": 50}, True),  # the consumer stores names in 50 characters
        ({"$type": "string"}, False),  # the consumer accepts any length
        ({"$type": "string", "$maxLength": 500}, False),  # already room for the new limit
    ],
)
def test_response_loosening_impact_uses_the_consumers_own_rules(consumer_spec, affected):
    new = changed(User__properties__name__maxLength=200)
    report = analyse(BASE, new, [contract({"name": "Ann"}, {"id": {"$type": "integer"}, "name": consumer_spec})])
    blocking = [i for i in report.blocking if i.change.category == "response-constraint-loosened"]
    assert bool(blocking) is affected


def test_parameter_tightening_impact():
    spec = copy.deepcopy(BASE)
    spec["paths"]["/users"]["post"]["parameters"][0]["schema"]["maximum"] = 20
    small = analyse(BASE, spec, [contract({"name": "Ann"}, {}, query={"limit": "10"})])
    large = analyse(BASE, spec, [contract({"name": "Ann"}, {}, query={"limit": "50"})])
    unknown = analyse(BASE, spec, [contract({"name": "Ann"}, {}, query={"limit": {"$regex": "^[0-9]+$", "$example": "5"}})])
    assert not [i for i in small.blocking if i.change.category == "parameter-constraint-tightened"]
    assert [i for i in large.blocking if i.change.category == "parameter-constraint-tightened"]
    assert [i for i in unknown.blocking if i.change.category == "parameter-constraint-tightened"]


def test_malformed_rule_values_count_as_removed_and_never_crash():
    # the OpenAPI loader drops malformed values, so a broken rule reads as "no rule"
    new = changed(NewUser__properties__name__maxLength="twenty", User__properties__code__pattern=5)
    constraint_changes = [c for c in diff_specs(BASE, new) if "constraint" in c.category]
    assert constraint_changes and all("removed" in c.message for c in constraint_changes)
